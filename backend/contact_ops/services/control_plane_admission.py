"""Member admission at sign-in from Ops-Center's answer (contract D P5).

Ops-Center pushes no member-add: a person joins an org tenant when they sign
in. While ``PROVISIONING_ENABLED`` is on and ``OPS_CENTER_ENTITLEMENTS_URL`` is
set, :func:`admit_from_control_plane` runs on the first request of each NEW
person token (its ``iat`` later than the newest one handled for that person,
``provisioning_admission``, migration 0060; GATE-327 B), before the request is
authorized:

  1. it lists the org tenants here (``ops_center_org_tenants()``: org-owned,
     not deprecated, not suspended or archived);
  2. it reads Ops-Center's entitlements answer for each of those orgs
     (``GET <url>?org_id=<org>``) WITH THE PERSON'S OWN BEARER, concurrently,
     with a short timeout;
  3. for every answer that names that org, carries a non-empty role and lists
     ``contact_ops_access``, it creates or refreshes the person's ACTIVE
     membership of that org's tenant with the mapped role (owner/admin ->
     admin, else member) through
     :func:`contact_ops.services.org_membership.admit_member`, dated by the
     time the read was SENT (``authority_at``): an answer can only reflect
     Ops-Center's state at or after that time, so it never undoes a removal
     whose token was minted later (GATE-327 A).

A negative or missing answer removes nothing (removal comes only through the
provisioning DELETE). A failed read admits nothing for that org and keeps its
current role. A ``suspended`` / ``revoked`` row is never lifted. This never
raises and never logs a token or an answer body. Requests are then authorized
by the ACTIVE membership row, exactly as before.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from sqlalchemy import text

from contact_ops.core.config import Settings
from contact_ops.core.database import async_session_maker, bind_session_context
from contact_ops.core.ops_center import map_ops_center_role, token_issued_at
from contact_ops.services.org_membership import admit_member

logger = structlog.get_logger(__name__)

# The Ops-Center entitlement that admits a person to Contact-Ops.
FEATURE_KEY = "contact_ops_access"
_USER_AGENT = "Contact-Ops-Provisioning/1.0"
# Tests replace this with an in-process transport; None is the real network.
_TRANSPORT: httpx.AsyncBaseTransport | None = None


@dataclass(frozen=True)
class _Admission:
    tenant_id: str
    org_id: str
    role: str


def _answer_role(answer: Any, org_id: str) -> str | None:
    """The mapped role when ``answer`` admits the person to ``org_id``, else None."""
    if not isinstance(answer, dict):
        return None
    try:
        if uuid.UUID(str(answer.get("org_id"))) != uuid.UUID(org_id):
            return None
    except ValueError:
        return None
    entitlements = answer.get("entitlements")
    if not isinstance(entitlements, list) or FEATURE_KEY not in entitlements:
        return None
    return map_ops_center_role(answer.get("role"))


async def _read(client: httpx.AsyncClient, url: str, token: str, org_id: str) -> Any:
    """One answer, or None for any failure (logged without token or body)."""
    try:
        response = await client.get(
            url, params={"org_id": org_id}, headers={"Authorization": f"Bearer {token}"}
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "control_plane_read_failed", ops_center_org_id=org_id, error_type=type(exc).__name__
        )
        return None
    if response.status_code != 200:
        logger.warning(
            "control_plane_read_failed", ops_center_org_id=org_id, status=response.status_code
        )
        return None
    try:
        return response.json()
    except ValueError:
        logger.warning("control_plane_read_failed", ops_center_org_id=org_id, error_type="json")
        return None


async def _claim_token(uc_uid: str, issued_at: datetime, settings: Settings) -> bool:
    """True when this token is newer than every one handled for ``uc_uid``."""
    async with async_session_maker() as session:
        try:
            await bind_session_context(session, "", uc_uid, settings)
            claimed = (
                await session.execute(
                    text(
                        """
                        INSERT INTO provisioning_admission (user_uc_uid, token_iat)
                        VALUES (:u, :iat)
                        ON CONFLICT (user_uc_uid) DO UPDATE
                        SET token_iat = EXCLUDED.token_iat, updated_at = now()
                        WHERE provisioning_admission.token_iat < EXCLUDED.token_iat
                        RETURNING 1
                        """
                    ),
                    {"u": uc_uid, "iat": issued_at},
                )
            ).first()
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    return claimed is not None


async def _org_tenants(uc_uid: str, settings: Settings) -> list[tuple[str, str]]:
    async with async_session_maker() as session:
        try:
            await bind_session_context(session, "", uc_uid, settings)
            rows = (
                await session.execute(
                    text(
                        "SELECT tenant_id::text, ops_center_org_id::text "
                        "FROM ops_center_org_tenants() LIMIT :n"
                    ),
                    {"n": max(settings.PROVISIONING_ADMISSION_MAX_ORGS, 0) + 1},
                )
            ).all()
        finally:
            await session.rollback()
    found = [(str(r[0]), str(r[1])) for r in rows]
    if len(found) > settings.PROVISIONING_ADMISSION_MAX_ORGS:
        logger.warning(
            "control_plane_admission_capped", max_orgs=settings.PROVISIONING_ADMISSION_MAX_ORGS
        )
        found = found[: settings.PROVISIONING_ADMISSION_MAX_ORGS]
    return found


async def _admit(
    admission: _Admission, uc_uid: str, read_at: datetime, settings: Settings
) -> None:
    async with async_session_maker() as session:
        try:
            # Bound to THIS tenant: RLS refuses a write to any other one.
            await bind_session_context(session, admission.tenant_id, uc_uid, settings)
            change = await admit_member(
                session,
                tenant_id=admission.tenant_id,
                uc_uid=uc_uid,
                role=admission.role,
                at=read_at,
                added_by="provisioning:sign-in",
                actor={"sub": "ops-center"},
                actor_type="external_system",
                source="ops-center-entitlements",
                evidence={"ops_center_org_id": admission.org_id, "read_at": read_at.isoformat()},
            )
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    if change is not None:
        logger.info(
            "control_plane_admitted",
            uc_uid=uc_uid,
            tenant_id=admission.tenant_id,
            change=change,
            role=admission.role,
        )


async def admit_from_control_plane(token: str, claims: dict[str, Any], settings: Settings) -> None:
    """Admit the person behind ``token`` to the org tenants Ops-Center names.

    Never raises; see the module docstring for the rules.
    """
    url = settings.OPS_CENTER_ENTITLEMENTS_URL
    if not (settings.PROVISIONING_ENABLED and url):
        return
    uc_uid = str(claims.get("uc_uid") or "")
    issued_at = token_issued_at(claims)
    if not uc_uid or issued_at is None:
        return
    try:
        if not await _claim_token(uc_uid, issued_at, settings):
            return
        orgs = await _org_tenants(uc_uid, settings)
        if not orgs:
            return
        read_at = datetime.now(UTC)
        async with httpx.AsyncClient(
            timeout=settings.OPS_CENTER_ENTITLEMENTS_TIMEOUT_SECONDS,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
            transport=_TRANSPORT,
        ) as client:
            answers = await asyncio.gather(
                *(_read(client, url, token, org_id) for _tenant, org_id in orgs)
            )
        admissions = [
            _Admission(tenant_id=tenant_id, org_id=org_id, role=role)
            for (tenant_id, org_id), answer in zip(orgs, answers, strict=True)
            if (role := _answer_role(answer, org_id)) is not None
        ]
        for admission in admissions:
            try:
                await _admit(admission, uc_uid, read_at, settings)
            except Exception as exc:  # noqa: BLE001 (one org's failure is not another's)
                logger.warning(
                    "control_plane_admission_failed",
                    uc_uid=uc_uid,
                    tenant_id=admission.tenant_id,
                    error_type=type(exc).__name__,
                )
        logger.info(
            "control_plane_admission_read",
            uc_uid=uc_uid,
            orgs_asked=len(orgs),
            orgs_admitting=len(admissions),
        )
    except Exception as exc:  # noqa: BLE001 (admission never fails a request)
        logger.warning(
            "control_plane_admission_failed", uc_uid=uc_uid, error_type=type(exc).__name__
        )
