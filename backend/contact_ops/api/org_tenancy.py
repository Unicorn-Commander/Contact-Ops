"""Service read: which Contact-Ops tenant does an Ops-Center organization own.

``GET /api/service/ops-center-orgs/{org_id}/tenant`` lets another suite app map
an Ops-Center org to its Contact-Ops tenant by the org id ONLY (never by name,
email or first match). The answer comes from ``tenant_for_ops_center_org``
(migration 0054, SECURITY DEFINER), which matches ``tenants.ops_center_org_id``
exactly, skips deprecated tenants and never returns a personal tenant.

Callers are services, not users, so the route sits outside the JWT middleware
(``SKIP_PREFIXES``) and verifies its own bearer (GATE-201): a Keycloak access
token (``typ`` "Bearer") signed by a realm key, from ``KEYCLOAK_ISSUER``, not
expired, whose ``aud`` contains ``ORG_LOOKUP_AUDIENCE`` and whose ``azp`` is
one of the ids in ``ORG_LOOKUP_CLIENT_ID`` (one id, or a comma-separated list,
one per calling app; matched exactly). Nothing else passes; the general
middleware refuses that audience and EVERY listed client on every other route. Inert (503) until the client id
is configured. No lookup runs before the caller is authenticated, and the
response carries only the tenant id and slug.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import text

from contact_ops.core.config import get_settings
from contact_ops.core.database import async_session_maker

logger = structlog.get_logger(__name__)

PREFIX = "/api/service/ops-center-orgs"

router = APIRouter(prefix=PREFIX, tags=["Service"])


class OrgTenantResponse(BaseModel):
    ops_center_org_id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_slug: str


_JWKS_CACHE: dict[str, Any] = {"keys": None, "expires": 0.0}


async def _fetch_jwks() -> dict[str, Any] | None:
    """The realm's signing keys, cached like the middleware's (JWKS_CACHE_TTL_SECONDS)."""
    settings = get_settings()
    now = time.time()
    if _JWKS_CACHE["keys"] is not None and now < _JWKS_CACHE["expires"]:
        return dict(_JWKS_CACHE["keys"])
    url = settings.KEYCLOAK_JWKS_URL
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            keys = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("org_lookup_jwks_fetch_failed", error_type=type(exc).__name__)
        return None
    _JWKS_CACHE["keys"] = keys
    _JWKS_CACHE["expires"] = now + settings.JWKS_CACHE_TTL_SECONDS
    return dict(keys)


def _unauthorized(reason: str) -> HTTPException:
    logger.warning("org_lookup_token_refused", reason=reason)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid service token",
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


async def _authenticate(request: Request) -> None:
    """Verify the lookup client's access token in full, or raise 401 / 503."""
    settings = get_settings()
    audience = settings.ORG_LOOKUP_AUDIENCE
    client_ids = settings.org_lookup_client_ids()
    if not (audience and client_ids and settings.KEYCLOAK_ISSUER):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="org tenant lookup not configured",
        )
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token:
        raise _unauthorized("missing bearer token")

    from jose import jwt
    from jose.exceptions import JWTError

    try:
        unverified = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise _unauthorized("unparseable header") from exc
    if unverified.get("alg") not in settings.JWT_ALLOWED_ALGORITHMS:
        raise _unauthorized("algorithm not allowed")
    jwks = await _fetch_jwks()
    key = next(
        (k for k in (jwks or {}).get("keys", []) if k.get("kid") == unverified.get("kid")),
        None,
    )
    if key is None:
        raise _unauthorized("unknown signing key")
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=settings.JWT_ALLOWED_ALGORITHMS,
            audience=audience,
            issuer=settings.KEYCLOAK_ISSUER,
            options={
                "verify_signature": True,
                "verify_aud": True,
                "verify_iss": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_at_hash": False,
                "require_aud": True,
                "require_iss": True,
                "require_exp": True,
            },
        )
    except JWTError as exc:
        raise _unauthorized("verification failed") from exc
    if claims.get("typ") != "Bearer":
        raise _unauthorized("not an access token")
    azp = claims.get("azp")
    if not isinstance(azp, str) or azp not in client_ids:
        raise _unauthorized("wrong client")


async def _tenant_for_org(org_id: uuid.UUID) -> tuple[uuid.UUID, str] | None:
    async with async_session_maker() as session:
        try:
            row = (
                await session.execute(
                    text(
                        "SELECT tenant_id, tenant_slug "
                        "FROM tenant_for_ops_center_org(CAST(:org AS uuid))"
                    ),
                    {"org": str(org_id)},
                )
            ).first()
        finally:
            await session.rollback()
    if row is None:
        return None
    return uuid.UUID(str(row[0])), str(row[1])


@router.get("/{org_id}/tenant", response_model=OrgTenantResponse)
async def tenant_for_org(org_id: str, request: Request) -> OrgTenantResponse:
    """Return the tenant owned by ``org_id``; 404 when the org owns none."""
    await _authenticate(request)
    try:
        parsed = uuid.UUID(org_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="org_id must be a UUID",
        ) from exc

    found = await _tenant_for_org(parsed)
    if found is None:
        logger.info("org_tenant_lookup_miss", ops_center_org_id=str(parsed))
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no tenant for this organization",
        )
    tenant_id, slug = found
    logger.info(
        "org_tenant_lookup_hit", ops_center_org_id=str(parsed), tenant_id=str(tenant_id)
    )
    return OrgTenantResponse(ops_center_org_id=parsed, tenant_id=tenant_id, tenant_slug=slug)
