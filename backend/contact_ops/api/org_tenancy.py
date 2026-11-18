"""Service read: which Contact-Ops tenant does an Ops-Center organization own.

``GET /api/service/ops-center-orgs/{org_id}/tenant`` lets another suite app map
an Ops-Center org to its Contact-Ops tenant by the org id ONLY (never by name,
email or first match). The answer comes from ``tenant_for_ops_center_org``
(migration 0054, SECURITY DEFINER), which matches ``tenants.ops_center_org_id``
exactly, skips deprecated tenants and never returns a personal tenant.

Callers are services, not users, so the route sits outside the JWT middleware
(``SKIP_PREFIXES``) and authenticates a shared bearer token
(``ORG_TENANT_LOOKUP_TOKEN``) in constant time. Inert (503) until that token is
configured. No lookup runs before the caller is authenticated, and the response
carries only the tenant id and slug.
"""

from __future__ import annotations

import hmac
import uuid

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


def _authenticate(request: Request) -> None:
    configured = get_settings().ORG_TENANT_LOOKUP_TOKEN
    if not configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="org tenant lookup not configured",
        )
    header = request.headers.get("authorization", "")
    provided = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), configured.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid service token",
            headers={"WWW-Authenticate": "Bearer"},
        )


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
    _authenticate(request)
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
