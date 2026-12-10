"""Ops-Center app provisioning (contract D): the control plane's receiver.

Ops-Center creates an organization's tenant and removes its members through
``/api/v1/provisioning/workspaces...``. Every call carries an HS256 service
token Ops-Center signs with the per-app secret (Ops-Center's
``PROVISIONING_CONTACT_OPS_JWT_SECRET``, held here as
``PROVISIONING_JWT_SECRET``): ``iss`` "ops-center", ``aud`` "contact-ops",
``iat``, ``exp`` 60 seconds later and a unique ``jti``.

One guard, :func:`require_control_plane`, runs before anything else on every
route here, in this order:

  * ``PROVISIONING_ENABLED`` off: 404, the answer an unknown path gets, so the
    surface does not exist while dormant;
  * secret unset or under 32 bytes: 503 (misconfigured, retryable);
  * the bearer must verify as HS256 with that secret, that issuer and that
    audience, unexpired, with ``iat`` and a ``jti``, and a lifetime no longer
    than :data:`MAX_TOKEN_LIFETIME_SECONDS`: else 401;
  * the ``jti`` is stored until the token stops being accepted
    (``provisioning_jti``, migration 0058) and a second use is 401. A store
    failure is 503, never a pass.

Only this token is accepted here: the JWT middleware skips the prefix
(``SKIP_PREFIXES``), so no person token, PAT or Brigade token reaches these
routes, and an RS256 Keycloak token fails the HS256-only check. The general
middleware accepts only the realm's algorithms, so the service token is never a
person credential anywhere else. Routes parse their bodies only after the
guard passed, so an unauthenticated caller learns nothing from validation.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import text

from contact_ops.billing.plan_admin import OPS_CENTER_SOURCE, OpsCenterWrite, set_tenant_plan_tier
from contact_ops.core.config import get_settings
from contact_ops.core.database import async_session_maker, bind_session_context
from contact_ops.services.org_membership import (
    OPS_CENTER_ACTOR,
    admit_member,
    insert_membership_event,
)

logger = structlog.get_logger(__name__)

PREFIX = "/api/v1/provisioning"
# Ops-Center's key for this app: the token audience and the Idempotency-Key suffix.
APP_KEY = "contact-ops"
ISSUER = "ops-center"
AUDIENCE = APP_KEY
MIN_SECRET_BYTES = 32
# Ops-Center mints 60-second tokens; anything much longer is not one of them.
MAX_TOKEN_LIFETIME_SECONDS = 300
# Clock skew allowed between Ops-Center and this host, both ways.
LEEWAY_SECONDS = 30

router = APIRouter(prefix=PREFIX, tags=["Provisioning"])


@dataclass(frozen=True)
class ControlPlaneCaller:
    """The verified provisioning token: its ``jti`` and when it was issued."""

    jti: str
    issued_at: datetime


_short_secret_logged = False
_log_lock = threading.Lock()


def _warn_short_secret() -> None:
    """Log the misconfiguration once per process; never the secret or its length."""
    global _short_secret_logged
    with _log_lock:
        if _short_secret_logged:
            return
        _short_secret_logged = True
    logger.error(
        "provisioning_secret_unusable",
        note="PROVISIONING_JWT_SECRET is unset or shorter than 32 bytes; "
        "every provisioning call answers 503 until it is set.",
    )


def _unauthorized(reason: str) -> HTTPException:
    logger.warning("provisioning_token_refused", reason=reason)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid service token",
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


def _int_claim(claims: dict[str, object], name: str) -> int | None:
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


async def _remember_jti(jti: str, expires_at: datetime) -> bool:
    """Store ``jti`` until ``expires_at``; False when it was already stored.

    Prunes rows past their expiry in the same transaction: such a token is
    refused by its ``exp`` anyway, so its nonce no longer needs keeping.
    """
    async with async_session_maker() as session:
        try:
            await session.execute(text("DELETE FROM provisioning_jti WHERE expires_at < now()"))
            stored = (
                await session.execute(
                    text(
                        "INSERT INTO provisioning_jti (jti, expires_at) "
                        "VALUES (:jti, :exp) ON CONFLICT (jti) DO NOTHING RETURNING jti"
                    ),
                    {"jti": jti, "exp": expires_at},
                )
            ).first()
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    return stored is not None


async def require_control_plane(request: Request) -> ControlPlaneCaller:
    """The guard for every provisioning route (see the module docstring)."""
    settings = get_settings()
    if not settings.PROVISIONING_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    secret = settings.PROVISIONING_JWT_SECRET
    if len(secret.encode("utf-8")) < MIN_SECRET_BYTES:
        _warn_short_secret()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="provisioning not configured",
        )

    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token:
        raise _unauthorized("missing bearer token")

    from jose import jwt
    from jose.exceptions import JWTError

    try:
        if jwt.get_unverified_header(token).get("alg") != "HS256":
            raise _unauthorized("algorithm not allowed")
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={
                "verify_signature": True,
                "verify_aud": True,
                "verify_iss": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "require_aud": True,
                "require_iss": True,
                "require_exp": True,
                "require_iat": True,
                "require_jti": True,
                "leeway": LEEWAY_SECONDS,
            },
        )
    except JWTError as exc:
        raise _unauthorized("verification failed") from exc

    iat = _int_claim(claims, "iat")
    exp = _int_claim(claims, "exp")
    jti = claims.get("jti")
    if iat is None or exp is None:
        raise _unauthorized("iat or exp not a number")
    if not isinstance(jti, str) or not 0 < len(jti) <= 255:
        raise _unauthorized("jti missing")
    if exp - iat > MAX_TOKEN_LIFETIME_SECONDS:
        raise _unauthorized("lifetime too long")

    issued_at = datetime.fromtimestamp(iat, tz=UTC)
    # Held for as long as the token could still pass the exp check above.
    held_until = datetime.fromtimestamp(exp + LEEWAY_SECONDS, tz=UTC)
    try:
        fresh = await _remember_jti(jti, held_until)
    except Exception as exc:  # noqa: BLE001 (a store failure never passes)
        logger.warning("provisioning_jti_store_failed", error_type=type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="provisioning temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from exc
    if not fresh:
        raise _unauthorized("jti replayed")
    return ControlPlaneCaller(jti=jti, issued_at=issued_at)


Caller = Annotated[ControlPlaneCaller, Depends(require_control_plane)]

# Recorded on every membership event these routes write.
_SOURCE = "ops-center-provisioning"
_ADDED_BY = "provisioning:ops-center"
# How long Ops-Center should wait before retrying an unfinished org setup.
_SETUP_RETRY_AFTER_SECONDS = 30


class _Owner(BaseModel):
    model_config = ConfigDict(extra="ignore")
    subject: str = Field(min_length=1, max_length=255)
    # Accepted and dropped: never stored, never logged.
    email: str | None = Field(default=None, repr=False, exclude=True)

    @field_validator("subject")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("subject is empty")
        return value


class WorkspaceCreate(BaseModel):
    """Ops-Center's upsert body; unknown fields are ignored."""

    model_config = ConfigDict(extra="ignore")
    org_id: uuid.UUID
    display_name: str | None = Field(default=None, max_length=255)
    name: str | None = Field(default=None, max_length=255)
    slug: str | None = Field(default=None, max_length=255)
    plan_tier: str | None = Field(default=None, max_length=64)
    # Any: a malformed list must read as "no entitlement" (free), never a 422
    # that would also block the workspace admission. See normalised_entitlements.
    entitlements: Any = None
    # CO-PERSONAL-PRO-1: Ops-Center marks a one-person plan (a personal
    # org-of-one). True sets the tier on the OWNER's personal tenant and makes
    # no org workspace. The owner subject alone picks the tenant.
    personal: bool = False
    owner: _Owner

    def normalised_entitlements(self) -> list[str]:
        """The entitlement list, or ``[]`` (free) for null, a string or a non-string item."""
        raw = self.entitlements
        if raw is None:
            return []
        if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            return list(raw)
        logger.warning(
            "provisioning_entitlements_malformed",
            ops_center_org_id=str(self.org_id),
            shape=type(raw).__name__,
        )
        return []

    @property
    def tenant_name(self) -> str:
        return (self.display_name or self.name or "").strip()


# CO-PAID-TIER-1 r2: the workspace is the paid tier (``pro``, what the pro
# agent/GPU tools in mcp/entitlement.py require) exactly when Ops-Center's
# ``entitlements`` list on the upsert contains ``contact_ops_access``. The tier
# NAME (byok, founder_workspace, founder_friend, ...) never decides; it is only
# logged. A missing, empty, malformed or unrelated list is ``free``. The tier
# follows the list whatever the provisioning_state (suspended and archived
# tenants are already refused at the member level). Never maps up by default
# and never grants ``enterprise``.
PAID_ENTITLEMENT = "contact_ops_access"
_PAID_TIER = "pro"
_FREE_TIER = "free"


def contact_ops_tier_for_entitlements(entitlements: list[str] | None) -> str:
    """Contact-Ops tier for an Ops-Center entitlement list."""
    if entitlements and PAID_ENTITLEMENT in entitlements:
        return _PAID_TIER
    return _FREE_TIER


_Model = TypeVar("_Model", bound=BaseModel)


async def _parse_body(request: Request, model: type[_Model]) -> _Model:
    """Read and validate a JSON body, only after the guard passed."""
    try:
        raw = await request.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="body must be JSON"
        ) from exc
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[
                {"loc": list(err["loc"]), "msg": err["msg"]}
                for err in exc.errors(include_url=False, include_input=False)
            ],
        ) from exc


def _workspace_body(
    tenant_id: str, *, state: str = "active", created: bool | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"workspace_id": tenant_id, "status": state}
    if created is not None:
        body["created"] = created
    return body


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")


_WORKSPACE_SQL = (
    "SELECT deprecated_at IS NOT NULL, provisioning_state FROM tenants "
    "WHERE id = CAST(:t AS uuid) AND ops_center_org_id IS NOT NULL AND kind <> 'personal'"
)
_WORKSPACE_FOR_UPDATE_SQL = _WORKSPACE_SQL + " FOR UPDATE"


async def _load_workspace(
    session: Any, workspace_id: str, *, for_update: bool = False
) -> tuple[str, str]:
    """``(tenant_id, state)`` of an ORG tenant, or 404.

    Binds the session to that tenant (RLS then admits exactly this row). A
    personal tenant, a tenant no org owns, or an id that is not a UUID is not
    a workspace. The state is Ops-Center's (``provisioning_state``, NULL reads
    as active); a retired (deprecated) org tenant reads as ``archived``.
    """
    try:
        tenant_id = str(uuid.UUID(workspace_id))
    except ValueError:
        raise _not_found() from None
    await bind_session_context(session, tenant_id, "service:ops-center-provisioning")
    query = _WORKSPACE_FOR_UPDATE_SQL if for_update else _WORKSPACE_SQL
    row = (await session.execute(text(query), {"t": tenant_id})).first()
    if row is None:
        raise _not_found()
    if row[0]:
        return tenant_id, "archived"
    return tenant_id, str(row[1] or "active")


async def _set_personal_tier(
    payload: WorkspaceCreate, caller: ControlPlaneCaller
) -> dict[str, Any]:
    """CO-PERSONAL-PRO-1: set the tier on ``owner.subject``'s PERSONAL tenant.

    The tenant is found only through the owner's own active admin membership of
    a ``kind='personal'`` tenant that the owner's uuid owns (RLS, bound to that
    subject, shows nothing else), so a payload naming user Y can never touch
    user X's tenant, and no org workspace is created. A person with no personal
    tenant yet gets a retryable 404 (they have not signed in); the replay after
    their first sign-in applies the tier. The same ``contact_ops_access`` rule,
    ``enterprise`` guard and ``iat`` ordering as the org path apply.
    """
    owner = payload.owner.subject
    try:
        owner_uuid = str(uuid.UUID(owner))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="owner.subject must be the owner's sign-in subject",
        ) from None
    settings = get_settings()
    entitlements = payload.normalised_entitlements()
    async with async_session_maker() as session:
        try:
            await bind_session_context(session, "", owner, settings)
            tenant_id = (
                await session.execute(
                    text(
                        "SELECT t.id::text FROM tenants t "
                        "JOIN user_tenant_membership m ON m.tenant_id = t.id "
                        "WHERE t.kind = 'personal' AND t.owner_user_id = CAST(:o AS uuid) "
                        "AND m.user_uc_uid = :u AND m.role = 'admin' AND m.status = 'active' "
                        "ORDER BY t.created_at LIMIT 1"
                    ),
                    {"o": owner_uuid, "u": owner},
                )
            ).scalar()
            if tenant_id is None:
                await session.rollback()
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={
                        "code": "PERSONAL_TENANT_NOT_FOUND",
                        "message": "the owner has no personal tenant yet; retry after sign-in",
                        "retryable": True,
                    },
                )
            await bind_session_context(session, str(tenant_id), owner, settings)
            change = await set_tenant_plan_tier(
                tenant_id=uuid.UUID(str(tenant_id)),
                new_tier=contact_ops_tier_for_entitlements(entitlements),
                settings=settings,
                actor="ops-center",
                reason=(
                    f"ops-center personal plan, entitlement {PAID_ENTITLEMENT} "
                    f"{'present' if PAID_ENTITLEMENT in entitlements else 'absent'}; "
                    f"tier_code {(payload.plan_tier or 'none')[:64]!r}"
                ),
                source=OPS_CENTER_SOURCE,
                session=session,
                ops_center=OpsCenterWrite(
                    issued_at=caller.issued_at,
                    org_id=str(payload.org_id),
                    jti=caller.jti,
                    personal=True,
                ),
            )
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    if change.skipped == "org_mismatch":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "PERSONAL_TIER_BOUND_TO_OTHER_ORG",
                "message": "this personal tier is held by a different Ops-Center org",
                "retryable": False,
            },
        )
    logger.info(
        "provisioning_personal_tier_set",
        tenant_id=str(tenant_id),
        tier=change.after,
        skipped=change.skipped,
    )
    body = _workspace_body(str(tenant_id), created=False)
    body["plan_tier"] = change.after
    if change.skipped is not None:
        body["skipped"] = change.skipped
    return body


async def _personal_state(
    workspace_id: str, wanted: str | None, caller: ControlPlaneCaller
) -> dict[str, Any] | None:
    """CO-PERSONAL-PRO-1 F2: a PATCH naming a PERSONAL tenant Ops-Center set a tier on.

    Any other id (an org tenant, a personal tenant with no Ops-Center tier,
    unknown) returns None and takes the org path (404 for the personal ones).

    ``suspended`` and ``archived`` drop the personal tier to ``free`` (only a
    tier Ops-Center set, in the org that set it) and NEVER change the tenant's
    ``provisioning_state``: the person's own book is not Ops-Center's to
    suspend or archive. ``active`` changes nothing; the next plan POST restores
    the tier. The answer echoes the state Ops-Center asked for.
    """
    try:
        tenant_id = str(uuid.UUID(workspace_id))
    except ValueError:
        return None
    async with async_session_maker() as session:
        try:
            await bind_session_context(session, tenant_id, "service:ops-center-provisioning")
            found = (
                await session.execute(
                    text("SELECT 1 FROM tenants WHERE id = CAST(:t AS uuid) AND kind = 'personal'"),
                    {"t": tenant_id},
                )
            ).first()
            org = None
            if found is not None:
                org = await session.scalar(
                    text(
                        "SELECT evidence->>'ops_center_org_id' FROM action_event "
                        "WHERE tenant_id = CAST(:t AS uuid) AND event_type = :e "
                        "AND evidence->>'ops_center_org_id' IS NOT NULL "
                        "ORDER BY proposed_at DESC, event_id DESC LIMIT 1"
                    ),
                    {"t": tenant_id, "e": "tenant.plan_tier_change"},
                )
            if org is None:
                # Not a personal tenant, or one Ops-Center never set a tier on:
                # not a workspace of Ops-Center's (the caller answers 404).
                await session.rollback()
                return None
            if wanted in ("suspended", "archived"):
                await set_tenant_plan_tier(
                    tenant_id=uuid.UUID(tenant_id),
                    new_tier="free",
                    settings=get_settings(),
                    actor="ops-center",
                    reason=f"ops-center personal plan {wanted}",
                    source=OPS_CENTER_SOURCE,
                    session=session,
                    ops_center=OpsCenterWrite(
                        issued_at=caller.issued_at,
                        org_id=str(org),
                        jti=caller.jti,
                        personal=True,
                    ),
                )
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    return _workspace_body(tenant_id, state=wanted or "active")


@router.post("/workspaces")
async def create_workspace(request: Request, caller: Caller) -> dict[str, Any]:
    """Create or adopt the tenant owned by ``org_id``; the owner is an active admin.

    The org id is the only key (``tenants.ops_center_org_id``): an existing
    tenant that carries it, created by sign-in onboarding or stamped by hand,
    is ADOPTED with its people and roles. The whole decision runs under the
    same per-org advisory lock ``provision_org_workspace`` takes, so concurrent
    POSTs for one org see one tenant. On the CREATE branch the owner is made an
    ACTIVE ADMIN dated by the token's ``iat``. On the EXISTING-tenant branch
    the owner's membership is CREATE-ONLY (CO-OWNER-REPLAY-1): a row for the
    owner in ANY status is left exactly as it is (a later re-send with a fresh
    token must not undo a removal or a demotion), and only a person with no
    row at all is admitted, via
    :func:`contact_ops.services.org_membership.admit_member`, dated by the
    token's ``iat``. The storage and billing setup then runs exactly as org
    onboarding runs it, stamped only once each step succeeded; an unfinished
    step answers 503 SETUP_PENDING (retryable) and a replay finishes it.
    """
    payload = await _parse_body(request, WorkspaceCreate)
    org_id = str(payload.org_id)
    idempotency_key = request.headers.get("idempotency-key")
    if idempotency_key is not None and idempotency_key != f"{org_id}:{APP_KEY}":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key does not match org_id",
        )
    if payload.personal:
        return await _set_personal_tier(payload, caller)
    owner = payload.owner.subject
    settings = get_settings()
    evidence = {"ops_center_org_id": org_id, "token_issued_at": caller.issued_at.isoformat()}

    async with async_session_maker() as session:
        try:
            await bind_session_context(session, "", owner, settings)
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('contactops:provision-org:' || :o))"),
                {"o": org_id},
            )
            existing = (
                await session.execute(
                    text("SELECT tenant_id FROM tenant_for_ops_center_org(CAST(:o AS uuid))"),
                    {"o": org_id},
                )
            ).scalar()
            created = existing is None
            if created:
                row = (
                    await session.execute(
                        text(
                            "SELECT tenant_id FROM provision_org_workspace("
                            ":u, CAST(:o AS uuid), :n, 'admin', CAST(:iat AS timestamptz))"
                        ),
                        {
                            "u": owner,
                            "o": org_id,
                            "n": payload.tenant_name,
                            "iat": caller.issued_at,
                        },
                    )
                ).first()
                if row is None:
                    await session.rollback()
                    try:
                        uuid.UUID(owner)
                    except ValueError:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="owner.subject must be the owner's sign-in subject",
                        ) from None
                    logger.warning("provisioning_org_tenant_retired", ops_center_org_id=org_id)
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="the organization's tenant is retired",
                    )
                tenant_id = str(row[0])
                await bind_session_context(session, tenant_id, owner, settings)
                await insert_membership_event(
                    session,
                    tenant_id=tenant_id,
                    uc_uid=owner,
                    event_type="tenant.membership_added",
                    payload={
                        "user_uc_uid": owner,
                        "status": "active",
                        "role": "admin",
                        "authority_at": caller.issued_at.isoformat(),
                        "tenant_created": True,
                        **evidence,
                    },
                    actor=OPS_CENTER_ACTOR,
                    actor_type="external_system",
                    source=_SOURCE,
                )
            else:
                tenant_id = str(existing)
                await bind_session_context(session, tenant_id, owner, settings)
                # CO-OWNER-REPLAY-1: on the existing-tenant path this POST is
                # CREATE-ONLY for the owner's membership. Ops-Center re-sends
                # it on every plan change with a fresh token, and a fresh
                # ``iat`` is later than any removal or demotion since; running
                # admit_member here would resurrect a removed owner or
                # re-promote a demoted one. A row in ANY status stands; only
                # a person with no row at all (an adopted tenant) is admitted.
                owner_row = (
                    await session.execute(
                        text(
                            "SELECT 1 FROM user_tenant_membership "
                            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid) "
                            "FOR UPDATE"
                        ),
                        {"u": owner, "t": tenant_id},
                    )
                ).first()
                if owner_row is None:
                    change = await admit_member(
                        session,
                        tenant_id=tenant_id,
                        uc_uid=owner,
                        role="admin",
                        at=caller.issued_at,
                        added_by=_ADDED_BY,
                        actor=OPS_CENTER_ACTOR,
                        actor_type="external_system",
                        source=_SOURCE,
                        evidence=evidence,
                    )
                    unchanged = change is None
                else:
                    unchanged = True
                if unchanged:
                    logger.info(
                        "provisioning_owner_unchanged",
                        tenant_id=tenant_id,
                        ops_center_org_id=org_id,
                    )
            # CO-PAID-TIER-1: the entitlements Ops-Center sent set THIS tenant's
            # plan_tier (and only this one), in the same transaction. Reached
            # only past require_control_plane; a re-send without
            # contact_ops_access takes the paid tier back. An `enterprise`
            # tenant is never lowered and an older token never overwrites a
            # newer one (plan_admin, tenants.plan_tier_at).
            entitlements = payload.normalised_entitlements()
            entitled = PAID_ENTITLEMENT in entitlements
            await set_tenant_plan_tier(
                tenant_id=uuid.UUID(tenant_id),
                new_tier=contact_ops_tier_for_entitlements(entitlements),
                settings=settings,
                actor="ops-center",
                reason=(
                    f"ops-center entitlement {PAID_ENTITLEMENT} "
                    f"{'present' if entitled else 'absent'}; "
                    f"tier_code {(payload.plan_tier or 'none')[:64]!r}"
                ),
                source=OPS_CENTER_SOURCE,
                session=session,
                ops_center=OpsCenterWrite(
                    issued_at=caller.issued_at, org_id=str(org_id), jti=caller.jti
                ),
            )
            setup = (
                await session.execute(
                    text(
                        "SELECT slug, owner_user_id::text, "
                        "org_storage_ready_at IS NOT NULL, org_billing_ready_at IS NOT NULL "
                        "FROM tenants WHERE id = CAST(:t AS uuid)"
                    ),
                    {"t": tenant_id},
                )
            ).one()
            await session.commit()
        except BaseException:
            await session.rollback()
            raise

    from contact_ops.api.auth import _org_setup_billing, _org_setup_storage

    slug, creator, storage_ready, billing_ready = (
        str(setup[0]), str(setup[1]), bool(setup[2]), bool(setup[3])
    )
    pending: list[str] = []
    if not storage_ready and not await _org_setup_storage(
        settings, uc_uid=owner, tenant_id=tenant_id, tenant_slug=slug, creator=creator
    ):
        pending.append("storage")
    if not billing_ready and not await _org_setup_billing(
        settings, uc_uid=owner, tenant_id=tenant_id, creator=creator
    ):
        pending.append("billing")
    if pending:
        logger.warning(
            "provisioning_setup_pending", tenant_id=tenant_id, pending_steps=pending
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "SETUP_PENDING",
                "message": "workspace setup is not finished yet",
                "retryable": True,
                "workspace_id": tenant_id,
                "pending_steps": pending,
                "retry_after_ms": _SETUP_RETRY_AFTER_SECONDS * 1000,
            },
            headers={"Retry-After": str(_SETUP_RETRY_AFTER_SECONDS)},
        )
    logger.info(
        "provisioning_workspace_ready",
        tenant_id=tenant_id,
        ops_center_org_id=org_id,
        created=created,
    )
    return _workspace_body(tenant_id, created=created)


@router.get("/workspaces")
async def find_workspace(request: Request, caller: Caller) -> dict[str, Any]:
    """Find the workspace (org tenant) Ops-Center's ``org_id`` owns; 404 when none.

    The answer comes from ``tenant_for_ops_center_org`` (migration 0054): the
    org id only, never a deprecated or personal tenant.
    """
    raw = request.query_params.get("org_id", "")
    try:
        org_id = str(uuid.UUID(raw))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="org_id must be a UUID"
        ) from None
    async with async_session_maker() as session:
        try:
            tenant = (
                await session.execute(
                    text("SELECT tenant_id FROM tenant_for_ops_center_org(CAST(:o AS uuid))"),
                    {"o": org_id},
                )
            ).scalar()
            if tenant is None:
                raise _not_found()
            _, state = await _load_workspace(session, str(tenant))
        finally:
            await session.rollback()
    return _workspace_body(str(tenant), state=state)


@router.get("/workspaces/{workspace_id}")
async def check_workspace(workspace_id: str, caller: Caller) -> dict[str, Any]:
    """Whether the workspace exists and its state; 404 when it is not an org tenant."""
    async with async_session_maker() as session:
        try:
            tenant_id, state = await _load_workspace(session, workspace_id)
        finally:
            await session.rollback()
    return _workspace_body(tenant_id, state=state)


class WorkspaceState(BaseModel):
    """Ops-Center's PATCH body. Plan fields are accepted and not applied here."""

    model_config = ConfigDict(extra="ignore")
    state: Literal["active", "suspended", "archived"] | None = None


@router.patch("/workspaces/{workspace_id}")
async def patch_workspace(
    workspace_id: str, request: Request, caller: Caller
) -> dict[str, Any]:
    """Record Ops-Center's state on the org tenant; answer the current state.

    ``suspended`` refuses every member request to the tenant and ``archived``
    every request (the JWT middleware and ``user_is_active_member``, 0059);
    ``active`` restores. The change is dated by the token's ``iat``
    (``provisioning_state_at``): an older PATCH arriving late changes nothing
    and is answered with the current state. A retired tenant is not reopened
    (409). The change and its event commit together.
    """
    payload = await _parse_body(request, WorkspaceState)
    personal = await _personal_state(workspace_id, payload.state, caller)
    if personal is not None:
        return personal
    async with async_session_maker() as session:
        try:
            tenant_id, current = await _load_workspace(session, workspace_id, for_update=True)
            wanted = payload.state
            if wanted is None or wanted == current:
                await session.rollback()
                return _workspace_body(tenant_id, state=current)
            if current == "archived" and wanted != "archived":
                retired = (
                    await session.execute(
                        text(
                            "SELECT deprecated_at IS NOT NULL FROM tenants "
                            "WHERE id = CAST(:t AS uuid)"
                        ),
                        {"t": tenant_id},
                    )
                ).scalar()
                if retired:
                    await session.rollback()
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="the organization's tenant is retired",
                    )
            changed = (
                await session.execute(
                    text(
                        """
                        UPDATE tenants
                        SET provisioning_state = :s, provisioning_state_at = :iat
                        WHERE id = CAST(:t AS uuid)
                          AND (provisioning_state_at IS NULL OR provisioning_state_at < :iat)
                        RETURNING 1
                        """
                    ),
                    {"s": wanted, "iat": caller.issued_at, "t": tenant_id},
                )
            ).first()
            if changed is None:
                await session.rollback()
                logger.info(
                    "provisioning_state_superseded", tenant_id=tenant_id, state=current
                )
                return _workspace_body(tenant_id, state=current)
            await insert_membership_event(
                session,
                tenant_id=tenant_id,
                uc_uid="",
                event_type="tenant.provisioning_state_changed",
                payload={
                    "state": wanted,
                    "previous_state": current,
                    "token_issued_at": caller.issued_at.isoformat(),
                },
                actor=OPS_CENTER_ACTOR,
                actor_type="external_system",
                source=_SOURCE,
            )
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    logger.info("provisioning_state_changed", tenant_id=tenant_id, state=wanted, previous=current)
    return _workspace_body(tenant_id, state=wanted)


def _member_body(
    tenant_id: str, subject: str, member_status: str | None, *, changed: bool
) -> dict[str, Any]:
    return {
        "workspace_id": tenant_id,
        "subject": subject,
        "status": member_status,
        "changed": changed,
    }


@router.delete("/workspaces/{workspace_id}/members/{subject}")
async def remove_member(workspace_id: str, subject: str, caller: Caller) -> dict[str, Any]:
    """End ``subject``'s membership of THIS org tenant (Ops-Center removed them).

    One transaction (GATE-327 C): the row is locked, set to ``removed`` with
    ``authority_at`` = the token's ``iat``, and its ``action_event`` written;
    if the event cannot be written nothing is (503, retryable). The session is
    bound to the path's tenant, so RLS refuses any other tenant's row.

      * an ACTIVE row: removed, unless it is the tenant's last active admin
        (409 LAST_ADMIN: Ops-Center names a replacement first), or a newer
        authority already acted on it (``authority_at >= iat``: unchanged);
      * an ``ended_claim`` row: becomes ``removed`` and dated the same way;
      * a ``removed`` row: unchanged; a later retry moves the watermark up;
      * ``suspended`` / ``revoked`` (a Contact-Ops admin's decision) and no
        row at all: unchanged.

    Every outcome is 200 with the row's status, so a retry is harmless.
    """
    subject = subject.strip()
    if not subject or len(subject) > 255:
        raise _not_found()
    iat = caller.issued_at
    async with async_session_maker() as session:
        try:
            tenant_id, _state = await _load_workspace(session, workspace_id)
            await bind_session_context(session, tenant_id, subject)
            row = (
                await session.execute(
                    text(
                        """
                        SELECT status, role, authority_at, claim_ended_at
                        FROM user_tenant_membership
                        WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)
                        FOR UPDATE
                        """
                    ),
                    {"u": subject, "t": tenant_id},
                )
            ).first()
            if row is None:
                await session.rollback()
                return _member_body(tenant_id, subject, None, changed=False)
            member_status, role, authority_at, ended_at = row[0], row[1], row[2], row[3]
            watermark = authority_at if authority_at is not None else ended_at
            newer = watermark is None or iat > watermark
            if member_status == "removed":
                if newer:
                    await session.execute(
                        text(
                            "UPDATE user_tenant_membership SET authority_at = :iat "
                            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
                        ),
                        {"iat": iat, "u": subject, "t": tenant_id},
                    )
                    await session.commit()
                else:
                    await session.rollback()
                return _member_body(tenant_id, subject, "removed", changed=False)
            if member_status not in ("active", "ended_claim") or not newer:
                await session.rollback()
                if not newer:
                    logger.info(
                        "provisioning_member_removal_superseded",
                        tenant_id=tenant_id,
                        membership_status=member_status,
                    )
                return _member_body(tenant_id, subject, member_status, changed=False)
            if member_status == "active" and role == "admin":
                others = (
                    await session.execute(
                        text(
                            """
                            SELECT count(*) FROM (
                                SELECT 1 FROM user_tenant_membership
                                WHERE tenant_id = CAST(:t AS uuid) AND role = 'admin'
                                  AND status = 'active' AND user_uc_uid <> :u
                                FOR UPDATE
                            ) admins
                            """
                        ),
                        {"t": tenant_id, "u": subject},
                    )
                ).scalar_one()
                if int(others) == 0:
                    await session.rollback()
                    logger.warning("provisioning_last_admin_kept", tenant_id=tenant_id)
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "LAST_ADMIN",
                            "message": "this person is the tenant's last admin and is not "
                            "removed without a replacement: make another member an admin "
                            "in Ops-Center first",
                            "retryable": False,
                        },
                    )
            await session.execute(
                text(
                    """
                    UPDATE user_tenant_membership
                    SET status = 'removed', authority_at = :iat, updated_at = now()
                    WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)
                    """
                ),
                {"iat": iat, "u": subject, "t": tenant_id},
            )
            await insert_membership_event(
                session,
                tenant_id=tenant_id,
                uc_uid=subject,
                event_type="tenant.membership_ended",
                payload={
                    "user_uc_uid": subject,
                    "status": "removed",
                    "previous_status": member_status,
                    "role": role,
                    "reason": "ops_center_member_removed",
                    "token_issued_at": iat.isoformat(),
                },
                actor=OPS_CENTER_ACTOR,
                actor_type="external_system",
                source=_SOURCE,
            )
            await session.commit()
        except HTTPException:
            raise
        except Exception as exc:
            await session.rollback()
            logger.warning(
                "provisioning_member_removal_failed", error_type=type(exc).__name__
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="member removal temporarily unavailable",
                headers={"Retry-After": "5"},
            ) from exc
    logger.info("provisioning_member_removed", tenant_id=tenant_id)
    return _member_body(tenant_id, subject, "removed", changed=True)
