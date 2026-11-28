"""Keycloak JWT validation middleware.

Validates RS256 JWTs against Keycloak JWKS. Fails closed: when Keycloak is
unconfigured and STANDALONE_MODE is not explicitly enabled in a non-prod ENV,
every request is rejected. Captures the full `act`-claim chain for downstream
OBO propagation per design doc §3 (System Topology) and §6 (Agent Topology).

Validated claims are placed on `request.state.jwt_claims`. Downstream code
reads identity from there; NEVER from request headers (which can be spoofed
upstream of the in-app validation step).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from fastapi import Request, Response, status
from sqlalchemy import text
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from structlog.contextvars import bind_contextvars, clear_contextvars

from contact_ops.core.config import Settings
from contact_ops.core.database import (
    _user_is_active_member,
    async_session_maker,
    bind_session_context,
)
from contact_ops.core.ops_center import ops_center_membership_role, token_issued_at
from contact_ops.oauth_discovery import mcp_unauthorized_response
from contact_ops.services.brigade_jwt_verifier import verify_brigade_jwt
from contact_ops.services.control_plane_admission import admit_from_control_plane

logger = structlog.get_logger(__name__)

# The ONE tenant-less-reachable route (Phase 4.4 self-serve onboarding). A valid
# Keycloak token that has passed full signature/issuer/audience verification but
# carries NO tenant_id yet (a brand-new user before provision_personal_workspace
# has run) must be able to reach EXACTLY this route — and only with POST — so it
# can mint its first workspace. Every other path still fails closed on a missing
# tenant_id. Kept as a module constant so the route and the allowance can never
# drift; the endpoint in api/auth.py is mounted at this exact path.
ONBOARD_PATH = "/api/auth/onboard"

# Switch-workspace authorizes from the TARGET workspace's membership itself
# (api/auth.py), so a member removed from the workspace their token still
# names can move to one they belong to. Only POST, only this exact path.
SWITCH_WORKSPACE_PATH = "/api/auth/switch-workspace"

# GATE-198 (b): the org-claim check refuses with the onboarding wording.
NOT_A_MEMBER = "NOT_A_MEMBER"
# Recorded on user_tenant_membership.claim_ended_reason (migration 0056).
ORG_CLAIM_MISMATCH_REASON = "ops_center_org_claim_mismatch"
# Contract D P4: refusals for a tenant Ops-Center suspended or archived.
WORKSPACE_SUSPENDED = "WORKSPACE_SUSPENDED"
WORKSPACE_ARCHIVED = "WORKSPACE_ARCHIVED"
# An absent org claim is logged once per user per hour: loud, never a flood.
_ORG_CLAIM_ABSENT_LOG_INTERVAL = 3600.0
_ORG_CLAIM_ABSENT_LOG_MAX_USERS = 10_000
_ORG_CLAIM_ABSENT_LOGGED: dict[str, float] = {}


class _RequestRefusedError(Exception):
    """Raised inside token validation to answer with ``response`` instead of 401."""

    def __init__(self, response: Response) -> None:
        super().__init__("request refused")
        self.response = response


class _UserinfoUnavailableError(Exception):
    """The OIDC userinfo lookup could not be completed (transport / HTTP / JSON).

    A verified human whose token carries no email must be resolved through the
    issuer's userinfo endpoint. When that endpoint is unreachable, errors, or
    returns invalid JSON, the lookup FAILED -- it is not the same as "the user
    has no account". Refusing with ``no_account`` (403) on a transient userinfo
    outage would send a valid member to onboarding; the answer must be retryable
    503. Only a SUCCESSFUL userinfo read that yields no email may refuse with
    ``no_account`` (F2).
    """

_HUMAN_ROLE_LADDER = {"CLIENT": 0, "STAFF": 1, "MANAGER": 2, "ADMIN": 3}
_MEMBERSHIP_ROLE_TO_REALM_ROLE = {
    "admin": "ADMIN",
    "manager": "MANAGER",
    "member": "STAFF",
    "viewer": "CLIENT",
}


def _append_effective_human_role(
    claims: dict[str, Any], membership_role: str
) -> str | None:
    """Append the higher human realm/membership role without lowering claims."""
    membership_realm_role = _MEMBERSHIP_ROLE_TO_REALM_ROLE.get(
        str(membership_role).lower()
    )
    if membership_realm_role is None:
        return None

    realm_access = claims.get("realm_access")
    if not isinstance(realm_access, dict):
        realm_access = {}
    raw_roles = realm_access.get("roles", [])
    if isinstance(raw_roles, str):
        roles: list[Any] = [raw_roles]
    elif isinstance(raw_roles, list | tuple | set):
        roles = list(raw_roles)
    else:
        roles = []

    known_realm_roles = {str(role).upper() for role in roles}
    realm_role = next(
        (
            role
            for role in ("ADMIN", "MANAGER", "STAFF", "CLIENT")
            if role in known_realm_roles
        ),
        "CLIENT",
    )
    effective_role = max(
        (realm_role, membership_realm_role),
        key=_HUMAN_ROLE_LADDER.__getitem__,
    )
    if effective_role not in known_realm_roles:
        roles.append(effective_role)
    realm_access["roles"] = roles
    claims["realm_access"] = realm_access
    return effective_role


def _set_membership_role_only(claims: dict[str, Any], membership_role: str | None) -> None:
    """Make the membership role the token's ONLY tenant role (R2-4, org tenants).

    Every ladder role (ADMIN/MANAGER/STAFF/CLIENT) the realm put in
    ``realm_access.roles`` is dropped and the membership's mapped role is the
    one left; other realm roles (offline_access, default-roles-*) stay. With
    no active membership no ladder role is left, which reads as CLIENT.
    """
    realm_access = claims.get("realm_access")
    if not isinstance(realm_access, dict):
        realm_access = {}
    raw_roles = realm_access.get("roles", [])
    if isinstance(raw_roles, str):
        roles: list[Any] = [raw_roles]
    elif isinstance(raw_roles, list | tuple | set):
        roles = list(raw_roles)
    else:
        roles = []
    roles = [role for role in roles if str(role).upper() not in _HUMAN_ROLE_LADDER]
    mapped = _MEMBERSHIP_ROLE_TO_REALM_ROLE.get(str(membership_role or "").lower())
    if mapped is not None:
        roles.append(mapped)
    realm_access["roles"] = roles
    claims["realm_access"] = realm_access


class JWTValidationMiddleware(BaseHTTPMiddleware):
    """Validate a bearer JWT on every request and stash claims on request.state.

    Paths bypassed (no auth required):
      - `/health`, `/health/live`, `/health/ready` — liveness/readiness probes
      - `/docs`, `/redoc`, `/openapi.json` — OpenAPI surfaces
      - `/` — root info endpoint
      - OPTIONS preflight (CORS)

    The MCP endpoint at `/mcp` is NOT bypassed (Phase 0 reviews flagged the
    prior implementation's bypass as a security gap; tenant must come from the
    JWT claim, never from an X-Tenant-Id header).
    """

    SKIP_PATHS = frozenset({
        "/health",
        "/health/live",
        "/health/ready",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/",
        # Prometheus scrape of the agent-fleet metrics registry. The endpoint
        # is read-only and exposes only ``contactops_agent_*`` series. Network
        # ACLs on the scrape source remain the enforcement boundary.
        "/metrics",
        "/.well-known/mcps.json",
        # Public signup-config probe: the login screen (pre-auth) fetches it to
        # decide whether to surface a signup CTA. Returns only feature flags +
        # the suite signup URL — no tenant data, no secrets.
        "/api/auth/signup-config",
    })

    # Prefix-based bypass. CardDAV runs HTTP Basic auth against per-device
    # app passwords rather than bearer JWTs (iOS Contacts.app cannot send
    # bearer tokens). Every request under ``/carddav`` and the discovery
    # endpoint at ``/.well-known/carddav`` therefore bypasses JWT and is
    # authenticated inline by :mod:`contact_ops.carddav.auth`.
    #
    # OAuth callbacks for the M365/Gmail connectors are top-level browser
    # navigations from the provider (no bearer header possible). The
    # endpoint authenticates the originating user by validating the signed
    # ``state`` parameter that was issued at oauth-start time and stored
    # in ``oauth_pending`` (or short-TTL Redis); see
    # :mod:`contact_ops.connectors.oauth_state`.
    # Inbound billing webhooks (Lago) cannot send a bearer Keycloak JWT; they are
    # authenticated inline in :mod:`contact_ops.api.webhooks` by verifying Lago's
    # per-payload RS256 signature JWT against its public key (or an opt-in
    # LAGO_WEBHOOK_STATIC_SECRET), which FAILS CLOSED when no signature can be
    # verified. Bypassing the Keycloak JWT here does NOT make the route open — the
    # signature check is mandatory.
    SKIP_PREFIXES: tuple[str, ...] = (
        "/carddav",
        "/.well-known/carddav",
        "/.well-known/oauth-protected-resource",
        "/api/connectors/m365/oauth/callback",
        "/api/connectors/gmail/oauth/callback",
        "/api/webhooks/lago",
        # Service-token route; authenticates its own bearer (api/org_tenancy.py).
        "/api/service/ops-center-orgs",
        # Ops-Center provisioning; verifies its own service token (api/provisioning.py).
        "/api/v1/provisioning",
    )

    def __init__(self, app: Any, settings: Settings) -> None:
        super().__init__(app)
        self.settings = settings
        self._jwks: dict[str, Any] | None = None
        self._jwks_expires: float = 0.0
        self._jwks_lock = asyncio.Lock()
        # F7: short-TTL cache of a verified human's tenant resolution, keyed by
        # sub. A resolved tenant is a stable fact until it changes, and every
        # request in a session re-derives it; caching keeps the resolver off
        # the hot path (two indexed membership reads + a role read per request).
        # Only SUCCESSFUL resolutions are cached -- refusals (no_account, 503,
        # ambiguous) are transient and must never be memoized, so they are
        # raised before the cache write.
        self._resolution_cache: dict[str, tuple[float, str, str, str]] = {}
        self._resolution_cache_ttl: float = float(
            getattr(settings, "RESOLUTION_CACHE_TTL_SECONDS", 30.0)
        )

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        path = request.url.path
        if (
            path in self.SKIP_PATHS
            or request.method == "OPTIONS"
            or any(path == p or path.startswith(p + "/") for p in self.SKIP_PREFIXES)
        ):
            return await call_next(request)

        # Standalone mode bypass — only honored when explicitly enabled AND not
        # in prod (enforced by Settings validator). Synthesizes a fake claim
        # set so downstream code can run end-to-end against a dev DB without a
        # Keycloak.
        if self.settings.STANDALONE_MODE:
            request.state.jwt_claims = self._standalone_claims()
            request.state.actor_chain = request.state.jwt_claims
            request.state.human_authority = self.settings.STANDALONE_USER_ID
            return await self._call_with_log_context(
                request, call_next, request.state.jwt_claims
            )

        token = self._extract_bearer(request)
        if not token:
            return _unauthorized(
                "missing bearer token",
                request=request,
                token_present=False,
            )

        # Narrow tenant-less allowance (Phase 4.4 onboarding): a brand-new user's
        # token carries no tenant_id yet. Decided HERE and ONLY for POST
        # /api/auth/onboard; every other path still fails closed on a missing
        # tenant_id. PAT/Brigade paths pass no flag, so they are unaffected.
        allow_missing_tenant = (
            request.url.path == ONBOARD_PATH and request.method == "POST"
        )

        # Onboarding and switch-workspace authorize from membership themselves,
        # so the page-member and org-claim checks leave them alone.
        authorizes_itself = allow_missing_tenant or (
            request.method == "POST" and request.url.path == SWITCH_WORKSPACE_PATH
        )

        pat_error: str | None = None
        if token.startswith("co_pat_"):
            claims, pat_error, pat_id = await self._validate_pat(token)
            if claims is None:
                return _unauthorized(
                    pat_error or "invalid personal access token",
                    request=request,
                    token_present=True,
                )
            if pat_id is not None:
                asyncio.create_task(self._mark_pat_used(pat_id))
        else:
            try:
                claims = await self._validate(
                    token,
                    allow_missing_tenant=allow_missing_tenant,
                    org_claim_check=not authorizes_itself,
                )
            except _RequestRefusedError as refused:
                return refused.response
            if claims is None:
                claims = await self._validate_brigade(token)
        if claims is None:
            return _unauthorized(
                "invalid token",
                request=request,
                token_present=True,
            )

        # Contract D P4: Ops-Center's workspace state (tenants.provisioning_state,
        # 0059) reaches every credential bound to the tenant. Suspended refuses
        # every member request (Keycloak service accounts still run); archived
        # refuses everything. Onboarding and switch-workspace authorize
        # themselves, so a member can still move to another workspace. Read
        # only while PROVISIONING_ENABLED is on; a failed read is 503.
        if (
            self.settings.PROVISIONING_ENABLED
            and claims.get("tenant_id")
            and not authorizes_itself
        ):
            refusal = await self._provisioning_state_refusal(claims)
            if refusal is not None:
                return refusal

        # A page-client token (F15) binds a workspace only through an ACTIVE
        # membership, regardless of MEMBERSHIP_GATE_ENFORCED: the page reaches
        # its own tenant and nothing else. Onboarding and switch-workspace
        # authorize from membership themselves, so they are exempt here.
        if (
            self._is_page_client_token(claims)
            and claims.get("tenant_id")
            and not authorizes_itself
        ):
            member = await self._page_member(claims)
            if member is None:
                return _membership_unavailable()
            if not member:
                return _forbidden("not a member of this workspace")

        request.state.jwt_claims = claims
        request.state.actor_chain = _build_actor_chain(claims)
        request.state.human_authority = _root_subject(claims)
        return await self._call_with_log_context(request, call_next, claims)

    async def _call_with_log_context(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
        claims: dict[str, Any],
    ) -> Response:
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id
        bind_contextvars(
            request_id=request_id,
            tenant_id=str(claims.get("tenant_id") or ""),
            uc_uid=str(claims.get("uc_uid") or claims.get("sub") or ""),
        )
        try:
            return await call_next(request)
        finally:
            clear_contextvars()

    # ---------- token extraction + validation ----------

    @staticmethod
    def _extract_bearer(request: Request) -> str | None:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        token = auth[7:].strip()
        return token or None

    async def _validate(
        self,
        token: str,
        *,
        allow_missing_tenant: bool = False,
        org_claim_check: bool = True,
    ) -> dict[str, Any] | None:
        """Validate a Keycloak JWT.

        ``allow_missing_tenant`` (set ONLY by dispatch() for POST
        /api/auth/onboard) skips the step-4 tenant_id PRESENCE check so a
        brand-new, not-yet-provisioned user can reach onboarding. EVERYTHING
        ELSE still runs and still fails closed: signature, issuer, audience,
        exp/nbf/iat, the alg-confusion guard, JWKS kid, the azp allow-list, and
        the uc_uid=sub pin. A non-Keycloak token can never provision a workspace.

        ``org_claim_check`` (False only for the onboard and switch paths) runs
        the Ops-Center org-claim check (GATE-198 b); a refusal there raises
        ``_RequestRefusedError`` carrying the 403 / 503 answer.
        """
        try:
            from jose import jwt
            from jose.exceptions import ExpiredSignatureError, JWTError
        except ImportError:
            logger.error("python-jose not installed; cannot validate JWT")
            return None

        # 1. Unverified header — but check alg first, before doing anything
        # with the kid (defense against alg-confusion attacks).
        try:
            header = jwt.get_unverified_header(token)
        except JWTError as exc:
            logger.warning("jwt_header_unparseable", error=str(exc))
            return None

        alg = header.get("alg")
        if alg not in self.settings.JWT_ALLOWED_ALGORITHMS:
            logger.warning("jwt_alg_rejected", alg=alg)
            return None

        # 2. Resolve key from JWKS (with kid-miss refresh)
        kid = header.get("kid")
        key = await self._resolve_key(kid)
        if key is None:
            logger.warning("jwt_kid_not_in_jwks", kid=kid)
            return None

        # 3. Decode + verify signature, issuer, exp/nbf/iat. Two shapes pass:
        #   * the MCP audience (KEYCLOAK_AUDIENCE), verified as before;
        #   * the page path (F15, DESK-241 decided rule): an ACCESS token
        #     (typ == "Bearer") whose azp is a configured page client. A real
        #     contact-ops-app access token names the client as azp but not as
        #     aud, so aud is not required here; signature, issuer and expiry
        #     still are, and dispatch() always checks membership for it.
        mcp_audience = self.settings.KEYCLOAK_AUDIENCE
        base_options = {
            "verify_signature": True,
            "verify_exp": True,
            "verify_nbf": True,
            "verify_iat": True,
            "verify_iss": True,
            "verify_at_hash": False,
            "require_exp": True,
            "require_iss": True,
        }
        claims = None
        candidates: list[tuple[str | None, dict[str, bool]]] = []
        if mcp_audience:
            candidates.append(
                (mcp_audience, {**base_options, "verify_aud": True, "require_aud": True})
            )
        if self.settings.KEYCLOAK_PAGE_CLIENT_IDS:
            candidates.append((None, {**base_options, "verify_aud": False}))
        on_page_path = False
        for audience, options in candidates:
            try:
                claims = jwt.decode(
                    token,
                    key,
                    algorithms=self.settings.JWT_ALLOWED_ALGORITHMS,
                    audience=audience,
                    issuer=self.settings.KEYCLOAK_ISSUER,
                    options=options,
                )
            except ExpiredSignatureError:
                logger.info("jwt_expired")
                return None
            except JWTError as exc:
                # A wrong or missing aud only rules out the MCP shape; the page
                # path below still runs every other check.
                if audience is not None and _is_audience_error(exc):
                    continue
                logger.warning("jwt_invalid", error=str(exc))
                return None
            on_page_path = audience is None
            break
        if claims is None:
            logger.warning("jwt_invalid", error="Invalid audience")
            return None
        # 3a. The org-lookup audience and client (GATE-201) are good for the
        # service read alone, which authenticates itself outside this
        # middleware. Here they are refused on every path, onboard included.
        if self._is_org_lookup_token(claims):
            logger.warning("jwt_org_lookup_token_refused", azp=claims.get("azp"))
            return None
        # 3b. Only an access token is an API credential. Keycloak stamps every
        # token with its type; an ID token ("ID") names the page client as both
        # aud and azp, so without this check it would pass as a page token.
        if not _is_access_token_type(claims):
            logger.warning("jwt_not_access_token", typ=claims.get("typ"))
            return None
        if on_page_path and (
            claims.get("typ") != BEARER_TYP
            or claims.get("azp") not in self.settings.KEYCLOAK_PAGE_CLIENT_IDS
        ):
            logger.warning(
                "jwt_page_token_refused", typ=claims.get("typ"), azp=claims.get("azp")
            )
            return None

        # 4. Required custom claim: tenant_id. FAIL-CLOSED by default — the ONLY
        # exception is the onboarding route (allow_missing_tenant=True, set
        # narrowly by dispatch() for POST /api/auth/onboard), because a
        # not-yet-provisioned user legitimately has no tenant_id yet. uc_uid still
        # resolves from `sub` below, so onboard provisions against the right user.
        #
        # R4-F1: a token can carry ANY claim name in its payload, so resolver
        # state is NEVER kept in the decoded claims dict. The resolver returns
        # the identity it resolved (local ``resolved_identity`` below), and the
        # uc_uid pin in step 5 reads that local, not the token. A forged
        # ``_resolved_by_email`` claim is stripped right after decode so it
        # cannot influence anything below.
        resolved_identity: str | None = None
        claims.pop("_resolved_by_email", None)
        tenant_was_resolved = False
        if not claims.get("tenant_id") and not allow_missing_tenant:
            # R5-3: consult the short-TTL resolution cache BEFORE the
            # human-session check. A token that carries no session (no sid /
            # session_state) would otherwise 401 here and never reach the
            # step-4b gate; a cached tenant is not a reason to admit a
            # non-human credential, so it must still run the MCP-aud +
            # human-session assertions and be refused there. A cache hit stamps
            # the tenant and is treated as resolved; a miss falls through to a
            # fresh human-session resolution (or 401 for a machine credential).
            cached = self._resolution_cache_hit(str(claims.get("sub") or ""))
            # R6-1: a cache HIT may only be used for a genuine human session.
            # The step-4b gate re-checks the human session for every resolved
            # token, but requiring it HERE too means the gate and the resolver
            # cannot drift: a token that is not a human uchub session never
            # takes the cached tenant, so it gets the same refusal cold and warm.
            #
            # R7-1: a cache hit is re-proved against the live DB BEFORE it
            # stamps the tenant: one indexed read confirms the subject still
            # holds an ACTIVE membership in that exact tenant and the tenant is
            # still active (the cold path's own predicate). A removed, revoked
            # or suspended member, or a deactivated tenant, drops the entry and
            # falls through to the cold path, which answers membership_inactive
            # (or the right other tenant) exactly as a cold request would --
            # a warm cache never widens access. A read failure is the same 503
            # the cold path gives.
            if cached is not None and self._is_human_uchub_session(claims):
                # R7-1: a human credential with a warm cache must still re-prove
                # the cached tenant against the live DB before it is stamped
                # (removed / suspended / revoked members and deactivated tenants
                # drop the entry and fall through to the cold path below).
                re_proof = await self._cached_tenant_still_active(
                    cached[0], cached[1]
                )
                if re_proof:
                    cached_identity, cached_tenant, _resolution = cached
                    claims["uc_uid"] = cached_identity
                    claims["tenant_id"] = cached_tenant
                    resolved_identity = cached_identity
                    tenant_was_resolved = True
                # re-proof failed (or was refused): the entry is stale; the
                # cold path below re-resolves and answers the same way a cold
                # request would. The cache entry itself is dropped there too
                # (a successful re-resolution overwrites it; a refusal leaves
                # it stale but harmless, since every hit re-proves first).
            elif self._is_human_uchub_session(claims):
                resolved_identity = await self._resolve_human_tenant(claims, token)
                tenant_was_resolved = True
            else:
                logger.warning(
                    "jwt_missing_tenant_id", sub=claims.get("sub"), iss=claims.get("iss")
                )
                return None

            # A resolver refusal is returned above; this guard preserves the
            # old fail-closed behavior if a future resolver implementation ever
            # returns without setting a tenant.
            if not claims.get("tenant_id"):
                logger.warning(
                    "jwt_missing_tenant_id", sub=claims.get("sub"), iss=claims.get("iss")
                )
                return None

        # 4b. azp/client_id allow-list (design §5): only sanctioned Keycloak
        # clients may PRESENT a tenant_id claim, so a rogue uchub client cannot
        # forge a workspace binding. Brigade/PAT use separate validation paths.
        # Warn-only until TENANT_CLAIM_AZP_ENFORCE is set, so real azp values can
        # be observed in logs before any hard rejection.
        #
        # F6 (R4): the allow-list applies to EVERY tenant claim, INCLUDING the
        # server-resolved case. The resolved tenant is derived from the
        # identity's membership (never a client forgery), but the CREDENTIAL
        # that reached the resolver is still gated: the azp allow-list is the
        # only per-client control the resolver path has, and skipping it (the
        # Round-3 fix) let any sanctioned uchub client drive a membership read
        # for a human session that did not name the MCP audience. A non-listed
        # azp with TENANT_CLAIM_AZP_ENFORCE on is a 403 (the token is verified,
        # only its credential is not sanctioned), not a 401; while enforcement
        # is off the unlisted azp warns (jwt_azp_not_allowlisted_warn_only) and
        # passes, as on every other path.
        #
        # R5-3: the MCP-aud + human-session assertions run for EVERY
        # tenant_was_resolved token, OUTSIDE the azp-listed branch. A resolved
        # tenant is an MCP credential, so the token must name the MCP audience
        # and be a human session regardless of whether its azp is on the
        # allow-list -- an unlisted azp (ENFORCE off) and an EMPTY
        # TENANT_CLAIM_ALLOWED_AZP must get the same gate, not skip it. A page
        # token (a different aud) or a machine credential (no session) must not
        # ride the resolver path on any branch.
        #
        # R6-1: the human-session assertion is the SAME
        # ``_is_human_uchub_session`` predicate the resolver uses to decide
        # whether to resolve at all -- not a partial copy. A partial copy that
        # omitted ``typ == "Bearer"`` let a token with no ``typ`` ride a WARM
        # cache hit (the cache branch does not re-check typ) while the same
        # token was refused cold: the answer then depended on cache warmth.
        # Calling the one predicate here means the gate and the resolver cannot
        # drift, and a non-Bearer token is refused the same way warm and cold.
        if tenant_was_resolved:
            if self.settings.KEYCLOAK_AUDIENCE not in _audiences(claims):
                logger.warning(
                    "jwt_resolved_tenant_not_mcp_aud",
                    azp=claims.get("azp") or claims.get("client_id"),
                    aud=_audiences(claims),
                )
                raise _RequestRefusedError(_forbidden("not_a_mcp_credential"))
            if not self._is_human_uchub_session(claims):
                logger.warning(
                    "jwt_resolved_tenant_not_human_session",
                    azp=claims.get("azp") or claims.get("client_id"),
                    has_sid=bool(claims.get("sid") or claims.get("session_state")),
                    has_act=bool(claims.get("act")),
                )
                raise _RequestRefusedError(_forbidden("not_a_human_session"))

        allowed_azp = self.settings.TENANT_CLAIM_ALLOWED_AZP
        if allowed_azp:
            azp = claims.get("azp") or claims.get("client_id")
            if azp not in allowed_azp:
                if self.settings.TENANT_CLAIM_AZP_ENFORCE:
                    logger.warning(
                        "jwt_azp_rejected",
                        azp=azp,
                        tenant_id=claims.get("tenant_id"),
                        resolved=tenant_was_resolved,
                    )
                    if tenant_was_resolved:
                        # A verified token with a non-sanctioned credential:
                        # forbidden, not invalid_token (never 401 for a
                        # verified human).
                        raise _RequestRefusedError(_forbidden("azp_not_allowlisted"))
                    return None
                logger.warning(
                    "jwt_azp_not_allowlisted_warn_only",
                    azp=azp,
                    tenant_id=claims.get("tenant_id"),
                    resolved=tenant_was_resolved,
                )

        # 5. Resolve the actor identity. Contact-Ops keys identity on the
        # Keycloak subject (the keycloakId) for KC-issued tokens. This is the
        # canonical key per the federation identity model (apps resolve by
        # keycloakId/email) and is exactly what `user_tenant_membership.user_uc_uid`
        # is seeded with. We deliberately do NOT prefer a `uc_uid` claim here:
        # contact-ops-app emits none today, and pinning to `sub` makes the
        # membership key immune to a future stray `uc_uid` mapper silently
        # re-keying every user (which would 403 them under the membership gate).
        # If such a mapper is ever added, the divergence is logged LOUDLY so the
        # change is made deliberately (with memberships re-keyed in lockstep),
        # never silently. Fail-closed if `sub` is absent (same pattern as
        # tenant_id) so downstream can always rely on claims["uc_uid"].
        #
        # One exception: when the resolver fell back to the verified-email
        # identity (F1), the membership key is that email, not sub. The pin to
        # sub must NOT overwrite it, or every downstream gate (org claim, role
        # read, membership gate, RLS) re-keys on sub and 403s the user. The
        # exception is driven by ``resolved_identity`` (set ONLY by the resolver
        # call in step 4, R4-F1) -- never by a token claim, which a Keycloak
        # mapper or user attribute must not be able to choose. A stray uc_uid
        # token claim is still ignored.
        sub = claims.get("sub")
        claimed_uc_uid = claims.get("uc_uid") if not resolved_identity else None
        if claimed_uc_uid and claimed_uc_uid != sub:
            logger.error(
                "jwt_uc_uid_diverges_from_sub",
                note=(
                    "A Keycloak token carried a uc_uid claim that differs from "
                    "sub. Contact-Ops keys membership on sub, so this claim is "
                    "being IGNORED. If uc_uid is now the intended identity, "
                    "re-key user_tenant_membership.user_uc_uid in lockstep "
                    "before honoring it."
                ),
                uc_uid=claimed_uc_uid,
                sub=sub,
                tenant_id=claims.get("tenant_id"),
            )
        if resolved_identity:
            claims["uc_uid"] = resolved_identity
        else:
            claims["uc_uid"] = sub
        if not claims["uc_uid"]:
            logger.warning(
                "jwt_missing_uc_uid", tenant_id=claims.get("tenant_id"), iss=claims.get("iss")
            )
            return None

        # Contract D P5: the first request of each new person token admits the
        # person to the org tenants Ops-Center names (their own token reads the
        # answer), before any membership read below, so this very request runs
        # on the refreshed row. Never raises; dormant while provisioning is off.
        if (
            self.settings.PROVISIONING_ENABLED
            and self.settings.OPS_CENTER_ENTITLEMENTS_URL
            and self._org_claim_token_kind(claims) == "person"
        ):
            await admit_from_control_plane(token, claims, self.settings)

        # GATE-198 (b): an org tenant needs the token's org claim on EVERY
        # request, before the role read below and before any route or tool.
        org_tenant_person = False
        if org_claim_check and claims.get("tenant_id"):
            org_tenant_person = await self._check_ops_center_org(claims)

        # Human Keycloak roles are the higher of the realm role and the active
        # membership role for this exact workspace. The membership gate still
        # runs at the downstream tenant/tool set-points; this lookup only adds
        # the role that those set-points already read from realm_access.roles.
        #
        # R2-4: a person on an ORG tenant (checked above) gets the membership
        # role ALONE, which Ops-Center's role claim feeds: a realm role never
        # lifts it, so an Ops-Center demotion removes tenant ADMIN. The one
        # platform-admin override is off the org tenant: a token naming a
        # personal or other non-org tenant keeps max(realm, membership), so
        # realm ADMIN's cross-tenant tools run from there, as today.
        #
        # R6: an org person is served only from an ACTIVE row read here, after
        # the check: an end that landed since (ended_claim, an admin's suspend
        # or revoke) is 403, never CLIENT, and a failed read is 503.
        if claims.get("tenant_id"):
            membership_role = await self._lookup_human_membership_role(
                str(claims["uc_uid"]), str(claims["tenant_id"]),
                fail_closed=org_tenant_person,
            )
            if org_tenant_person:
                if membership_role is None:
                    logger.warning(
                        "ops_center_org_member_not_active",
                        uc_uid=claims["uc_uid"],
                        tenant_id=claims["tenant_id"],
                        membership_status=None,
                    )
                    raise _RequestRefusedError(_forbidden(NOT_A_MEMBER))
                _set_membership_role_only(claims, membership_role)
            elif membership_role is not None:
                _append_effective_human_role(claims, membership_role)

        return claims

    def _is_human_uchub_session(self, claims: dict[str, Any]) -> bool:
        """Return true only for a signed-in Keycloak person session.

        A verified human access token carries a session marker (``sid`` or
        ``session_state``), a subject, and the Keycloak issuer. Service
        accounts and client-credentials tokens are excluded by token facts
        (:func:`_is_service_account_token`); token-exchange (``act``) and
        other machine credentials stay on the existing 401 path and never
        enter the local-user tenant resolver.

        The gate is sid + MCP audience + the subject's own ACTIVE membership
        (Kit's ruling, R7-3): a human token that ALSO carries a ``client_id``
        claim (a Keycloak client id, not the client-credentials marker) is
        still a human session and stays admitted; ``client_id`` is not a
        machine-credential fact here. The service-account exclusion is the
        only client-derived refusal, and it keys on the service-account
        ``preferred_username`` shape, never on ``client_id`` alone.
        """
        if claims.get("iss") != self.settings.KEYCLOAK_ISSUER:
            return False
        if claims.get("typ") != BEARER_TYP or not claims.get("sub"):
            return False
        if not (claims.get("sid") or claims.get("session_state")):
            return False
        if claims.get("act"):
            return False
        if _is_service_account_token(claims, self.settings.OPS_CENTER_SERVICE_CLIENT_IDS):
            return False
        return True

    def _resolution_cache_hit(self, subject: str) -> tuple[str, str, str] | None:
        """Return (identity, tenant_id, resolution) from the short-TTL cache.

        F7: a verified human's tenant resolution is memoized by sub. A hit
        re-stamps the same identity / tenant the resolver would have derived and
        skips the two membership reads. R5-3: the lookup is consulted at step 4
        (BEFORE the human-session check) so a token that carries no session but
        has a cached resolution still reaches the step-4b MCP-aud +
        human-session gate and is refused there -- a cached tenant is never
        admitted for a non-human credential. The cache stores the (possibly
        email) identity, reused as the membership key and returned to step 5.
        """
        if self._resolution_cache_ttl <= 0 or not subject:
            return None
        cached = self._resolution_cache.get(subject)
        if cached is None:
            return None
        expires_at, cached_identity, cached_tenant, cached_resolution = cached
        if time.monotonic() >= expires_at:
            return None
        return (cached_identity, cached_tenant, cached_resolution)

    async def _resolve_human_tenant(
        self, claims: dict[str, Any], token: str
    ) -> str:
        """Resolve a verified human's workspace without trusting token input.

        Contact-Ops' local user key is the membership's ``user_uc_uid``. The
        subject is tried first; the normalized verified email is the legacy
        identity fallback when a subject has NO local membership row at all.
        Both reads are self-scoped by ``app.uc_uid`` before the membership query
        runs.

        Returns the identity the tenant was resolved from (the subject, or the
        verified email on the fallback path). Step 5 (the uc_uid=sub pin) reads
        that return value -- the resolver's result is kept OUT of the token
        claims namespace (R4-F1), so no token claim can steer the pin.
        """
        subject = str(claims.get("sub") or "")
        # R6-2: the short-TTL cache is consulted ONCE, at step 4 (before the
        # human-session check), so there is a single cache path and a single
        # place that stamps the claims. This method runs only on a cache miss
        # (a fresh human-session resolution), so its own cache read would never
        # hit: it is removed. A hit re-stamps the cached tenant and skips this
        # method entirely, and the step-4b gate then re-checks the human
        # session (R6-1) so a cached tenant is never admitted for a non-human
        # credential.
        has_row = await self._load_has_membership_row(subject)
        rows = await self._load_local_memberships(subject)
        identity = subject
        active_rows = _active_membership_rows(rows)
        if not active_rows and has_row:
            # R4-A: a row exists under the subject but none is active: the
            # membership is gone (removed, revoked, suspended, or ended_claim)
            # or the only rows sit in a suspended / archived workspace. This
            # is NOT a new user: it must not fall through to the legacy email
            # identity (a different account) and it must not be sent to
            # onboarding, where POST /api/auth/onboard would provision a fresh
            # personal workspace for the removed account.
            raise _RequestRefusedError(_membership_inactive())
        if not active_rows:
            # No row at all under the subject. A legacy account may still
            # carry memberships stored under its verified email; look there
            # before refusing, so an existing account is never sent to
            # onboarding.
            #
            # F2: the email fallback consults the issuer's userinfo endpoint.
            # A FAILED consultation (outage, non-200, bad JSON) is a transient
            # infrastructure problem: answer retryable 503, never no_account.
            # Only a SUCCESSFUL userinfo read that yields no email may fall
            # through to no_account below.
            try:
                email = await self._verified_email(claims, token)
            except _UserinfoUnavailableError as exc:
                raise _RequestRefusedError(_membership_unavailable()) from exc
            if email:
                email_has_row = await self._load_has_membership_row(email)
                rows = await self._load_local_memberships(email)
                identity = email
                active_rows = _active_membership_rows(rows)
                if not active_rows and email_has_row:
                    # R4-A: a row exists under the verified email but none is
                    # active: that legacy account is gone too. Same refusal as
                    # the subject case -- never no_account (onboarding would
                    # mint a second workspace for it).
                    raise _RequestRefusedError(_membership_inactive())

        if not active_rows:
            raise _RequestRefusedError(_no_account(self._onboarding_url()))

        tenant_id = _select_human_tenant(active_rows)
        if tenant_id is None:
            raise _RequestRefusedError(_tenant_ambiguous())

        # Keep the local identity used by membership gates and RLS. For the
        # normal subject path this is exactly the verified sub; the fallback is
        # only used when the local membership was stored under the verified
        # email identity.
        claims["uc_uid"] = identity
        claims["tenant_id"] = tenant_id
        resolution = "subject" if identity == subject else "verified_email"
        # F7: log the resolution (a non-sensitive fact) -- NOT the raw email.
        # The email is personal data (and, under the verified-email fallback,
        # the identity is the email); logging it verbatim leaks it into every
        # log sink. The membership key it was derived from is already bound to
        # the RLS session for downstream reads, and `resolution` tells the
        # operator which path ran without exposing the value.
        logger.info(
            "jwt_tenant_resolved_without_claim",
            tenant_id=tenant_id,
            resolution=resolution,
        )
        # F7: memoize the successful resolution for its short TTL. Refusals
        # (no_account / 503 / ambiguous) are raised before this point and are
        # never cached, so a transient membership outage or an onboarding
        # boundary is never frozen in.
        if self._resolution_cache_ttl > 0:
            self._resolution_cache[subject] = (
                time.monotonic() + self._resolution_cache_ttl,
                identity,
                tenant_id,
                resolution,
            )
        return identity

    # The resolver's membership read (F4/F5): kept as a module constant so the
    # test can pin the exact SQL (parameterized, never f-string) and the RLS
    # binding it relies on. The status filter is in the SQL (utm_user_active_idx
    # partial index); the JOIN to tenants excludes suspended / archived workspaces
    # (F5) so the resolver never picks a tenant Ops-Center has deactivated.
    _MEMBERSHIP_SQL = """
        SELECT m.user_uc_uid, m.tenant_id::text AS tenant_id,
               m.status, m.is_default, m.added_at
        FROM user_tenant_membership m
        JOIN tenants t ON t.id = m.tenant_id
        WHERE m.user_uc_uid = :u
          AND m.status = 'active'
          AND coalesce(t.provisioning_state, 'active') = 'active'
        """

    # R4-A: the any-row existence check. The active read above returns nothing
    # for BOTH "no row at all" (new user: email fallback / no_account) and "a
    # row exists but none is active" (removed / suspended / revoked, or active
    # only in a suspended / archived workspace). This second read, with NO
    # status filter and NO tenants JOIN, separates the two: a single
    # EXISTS over the identity's rows, keyed on the identity alone (no tenant
    # parameter, so no cross-tenant probe) and bound by app.uc_uid like the
    # active read.
    _HAS_MEMBERSHIP_ROW_SQL = """
        SELECT EXISTS (
            SELECT 1 FROM user_tenant_membership
            WHERE user_uc_uid = :u
        ) AS has_row
    """

    # R7-1: the warm-cache re-proof. A cached resolution is a fact that can go
    # stale mid-TTL (a removal, a suspend, a revoke, a tenant deactivation), so
    # BEFORE a cache hit stamps the tenant it must prove, with ONE indexed read,
    # that the subject still has an ACTIVE membership in that exact tenant and
    # the tenant itself is active. The predicate is the same as the cold path's
    # resolver read (the status filter plus the tenants JOIN, not a second copy
    # of the SQL) with the tenant added to the WHERE clause; the row is still
    # bound by app.uc_uid. A failed read raises the same 503 the cold path
    # gives (the session-maker context manager propagates it), never an
    # admission.
    _CACHED_TENANT_STILL_ACTIVE_SQL = """
        SELECT 1
        FROM user_tenant_membership m
        JOIN tenants t ON t.id = m.tenant_id
        WHERE m.user_uc_uid = :u
          AND m.tenant_id = CAST(:t AS uuid)
          AND m.status = 'active'
          AND coalesce(t.provisioning_state, 'active') = 'active'
        LIMIT 1
    """

    async def _cached_tenant_still_active(
        self, identity: str, tenant_id: str
    ) -> bool:
        """True while the identity still holds an ACTIVE membership in the tenant.

        R7-1: re-proves a warm cache hit against the live DB before the cached
        tenant is stamped. Reuses the cold path's resolver predicate (active
        status, active tenant) plus the cached tenant id. A read failure raises
        the cold path's 503 refusal, so a removed member never rides a warm
        cache into an admission.
        """
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, tenant_id, identity, self.settings)
                result = await db.execute(
                    text(self._CACHED_TENANT_STILL_ACTIVE_SQL),
                    {"u": identity, "t": tenant_id},
                )
                return result.first() is not None
        except _RequestRefusedError:
            raise
        except Exception as exc:
            logger.warning(
                "human_tenant_lookup_failed",
                identity_kind="cached_re_proof",
                error_type=type(exc).__name__,
            )
            raise _RequestRefusedError(_membership_unavailable()) from exc

    async def _load_local_memberships(self, identity: str) -> list[dict[str, Any]]:
        """Read one local identity's active membership rows under its own RLS scope.

        F4: the status filter is in the SQL (uses the utm_user_active_idx
        partial index). F5: the JOIN to tenants drops memberships of suspended
        or archived workspaces, so the resolver never resolves a tenant
        Ops-Center has deactivated (it is refused downstream, and should not be
        offered at sign-in). The rows are bound by ``app.uc_uid`` (set by
        bind_session_context before the read) so the RLS policy on
        user_tenant_membership scopes the read to this identity; the SELECT does
        not re-filter by tenant, so a tenant id can never be passed in to probe
        another workspace.
        """
        if not identity:
            return []
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, "", identity, self.settings)
                result = await db.execute(text(self._MEMBERSHIP_SQL), {"u": identity})
                return [dict(row) for row in result.mappings().all()]
        except Exception as exc:
            logger.warning(
                "human_tenant_lookup_failed",
                identity_kind="subject_or_email",
                error_type=type(exc).__name__,
            )
            raise _RequestRefusedError(_membership_unavailable()) from exc

    async def _load_has_membership_row(self, identity: str) -> bool:
        """True when ANY membership row exists for the identity (R4-A).

        No status filter, no tenants JOIN: it answers "has this identity ever
        had a membership here", which separates "no row at all" (a new user:
        the verified-email fallback and, failing that, no_account are allowed)
        from "a row exists but none is active" (removed / suspended / revoked,
        or active only in a suspended / archived workspace: 403
        membership_inactive, never the email fallback, never onboarding). A
        read failure is the same 503 as the active read: a failed lookup must
        not be answered as "no account".
        """
        if not identity:
            return False
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, "", identity, self.settings)
                result = await db.execute(
                    text(self._HAS_MEMBERSHIP_ROW_SQL), {"u": identity}
                )
                return bool(result.scalar_one_or_none())
        except Exception as exc:
            logger.warning(
                "human_tenant_lookup_failed",
                identity_kind="any_row",
                error_type=type(exc).__name__,
            )
            raise _RequestRefusedError(_membership_unavailable()) from exc

    async def _verified_email(
        self, claims: dict[str, Any], token: str
    ) -> str | None:
        """Return an issuer-verified email, fetching OIDC userinfo if needed.

        Raises :class:`_UserinfoUnavailableError` when the userinfo endpoint
        could not be consulted (transport error, non-200, or invalid JSON). The
        caller answers 503 (retryable) for that -- a failed lookup is NOT "no
        account". A successful read that yields no verified email returns None,
        which the caller answers ``no_account`` (F2).
        """
        email = claims.get("email")
        if email:
            if claims.get("email_verified") is True:
                return str(email).strip().lower() or None
            return None

        userinfo_url = (
            f"{str(claims.get('iss') or '').rstrip('/')}/"
            "protocol/openid-connect/userinfo"
        )
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(
                    userinfo_url, headers={"Authorization": f"Bearer {token}"}
                )
        except httpx.HTTPError as exc:
            logger.warning(
                "oidc_userinfo_lookup_failed", error_type=type(exc).__name__
            )
            raise _UserinfoUnavailableError() from exc
        if response.status_code != 200:
            logger.warning("oidc_userinfo_lookup_failed", status=response.status_code)
            raise _UserinfoUnavailableError()
        try:
            userinfo = response.json()
        except ValueError as exc:
            logger.warning("oidc_userinfo_lookup_failed", error_type="invalid_json")
            raise _UserinfoUnavailableError() from exc
        if userinfo.get("sub") != claims.get("sub"):
            logger.warning("oidc_userinfo_subject_mismatch")
            raise _RequestRefusedError(_forbidden("userinfo subject mismatch"))
        if userinfo.get("email_verified") is not True:
            return None
        email = str(userinfo.get("email") or "").strip().lower()
        return email or None

    def _onboarding_url(self) -> str:
        return (
            self.settings.CONTACT_OPS_ONBOARDING_URL
            or self.settings.FRONTEND_URL
        )

    def _org_claim_token_kind(self, claims: dict[str, Any]) -> str:
        """Classify an accepted Keycloak token for the org-claim check (R2-3).

        ``"service"``: a service account by token facts alone (GATE-299,
        :func:`_is_service_account_token`), an agent's own client-credentials
        token included; not checked. ``"person"``: every other typed access
        token, whatever its azp (an unlisted azp is only warned about while
        ``TENANT_CLAIM_AZP_ENFORCE`` is off) and with or without an ``act``
        chain (a token exchanged to act for a person is that person's).
        ``"unclassifiable"``: no Keycloak issuer, no ``typ == "Bearer"``, or a
        client-credentials marker (``client_id`` / ``clientId``) whose facts
        fail; on an org tenant it is refused and never ends a membership.
        """
        if _is_service_account_token(claims, self.settings.OPS_CENTER_SERVICE_CLIENT_IDS):
            return "service"
        if claims.get("iss") != self.settings.KEYCLOAK_ISSUER:
            return "unclassifiable"
        if claims.get("typ") != BEARER_TYP:
            return "unclassifiable"
        if "client_id" in claims or "clientId" in claims:
            return "unclassifiable"
        return "person"

    async def _check_ops_center_org(self, claims: dict[str, Any]) -> bool:
        """GATE-198 (b): an org tenant answers only to a token naming its org.

        DORMANT while ``OPS_CENTER_ORG_ID_CLAIM`` is unset. Service tokens
        (:meth:`_org_claim_token_kind`) are not checked; every person token is.
        One indexed read of the tenant's ``ops_center_org_id`` and the caller's
        membership row; a tenant with no org id (personal, legacy) passes
        untouched. For an org tenant:

          * a token that cannot be classified safely: refuse only (fail closed);
          * claim equals the org id: pass with an ACTIVE membership row, else
            refuse (403, no write; R3-1): no fallback to CLIENT;
          * claim names ANOTHER org: refuse (403) and end an active membership
            (``ended_claim``, with time and reason) when the token's iat is
            later than the row's ``authority_at`` (R5-1, 0057); an older or
            undated token is refused without ending it. Onboarding re-activates
            it from a token issued after the end (migrations 0056, 0057);
          * claim absent or not a UUID: refuse only. The row is NOT touched: a
            misconfigured mapper drops the claim for everyone, and that must
            never revoke a whole org. Logged once per user per hour.

        With the claim matching, an active row's role follows the Ops-Center
        role claim (GATE-198 c) when one is configured and present, and only
        from a token issued after the row's ``authority_at`` (R4-2, 0057),
        which such a token stamps even when it only confirms the current role
        (R5-2); the update commits before the role read in :meth:`_validate`,
        so this very request already runs with it. An older or undated token
        runs on the row's current role and changes nothing. A lookup failure
        refuses with 503, never passes.

        Returns True when a person token passed the check on an ORG tenant (its
        role then comes from the membership alone, R2-4), False otherwise.
        """
        claim_name = self.settings.OPS_CENTER_ORG_ID_CLAIM
        if not claim_name:
            return False
        kind = self._org_claim_token_kind(claims)
        if kind == "service":
            return False
        uc_uid = str(claims.get("uc_uid") or "")
        tenant_id = str(claims.get("tenant_id") or "")
        try:
            uuid.UUID(tenant_id)
        except ValueError:
            return False  # not a workspace id; every downstream set-point refuses it
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, tenant_id, uc_uid, self.settings)
                row = (
                    await db.execute(
                        text(
                            """
                            SELECT t.ops_center_org_id, m.status, m.role, m.authority_at
                            FROM tenants t
                            LEFT JOIN user_tenant_membership m
                              ON m.tenant_id = t.id AND m.user_uc_uid = :u
                            WHERE t.id = CAST(:t AS uuid)
                            """
                        ),
                        {"u": uc_uid, "t": tenant_id},
                    )
                ).first()
                if row is None or row[0] is None:
                    return False
                org_id = uuid.UUID(str(row[0]))
                if kind != "person":
                    logger.warning(
                        "ops_center_org_claim_token_unclassifiable",
                        uc_uid=uc_uid,
                        tenant_id=tenant_id,
                        azp=claims.get("azp"),
                        typ=claims.get("typ"),
                    )
                    raise _RequestRefusedError(_forbidden(NOT_A_MEMBER))
                # R5 (0057): every authority write on the row below is dated by
                # this token's iat and runs only when it is STRICTLY later than
                # the row's authority_at (NULL: any dated token may act); the
                # write stamps authority_at = iat. A token that loses changes
                # nothing and is answered from the row's current state.
                issued_at = token_issued_at(claims)
                claimed = _org_id_claim(claims.get(claim_name))
                if claimed is None:
                    _warn_org_claim_absent(uc_uid, tenant_id)
                    raise _RequestRefusedError(_forbidden(NOT_A_MEMBER))
                if claimed != org_id:
                    # The end is an authority write: an undated token, or one
                    # issued before the row's last authority (a re-join from a
                    # newer token), is refused without ending it (R5-1).
                    ended = False
                    if row[1] == "active" and issued_at is not None:
                        # R2-5: the ended row and its event commit in ONE
                        # transaction. If the event cannot be written, nothing
                        # is: the row stays active, the request is refused all
                        # the same, and the next mismatched request retries.
                        try:
                            result = await db.execute(
                                text(
                                    """
                                    UPDATE user_tenant_membership
                                    SET status = 'ended_claim',
                                        claim_ended_at = now(),
                                        claim_ended_reason = :reason,
                                        authority_at = :iat,
                                        updated_at = now()
                                    WHERE user_uc_uid = :u
                                      AND tenant_id = CAST(:t AS uuid)
                                      AND status = 'active'
                                      AND (authority_at IS NULL OR authority_at < :iat)
                                    """
                                ),
                                {
                                    "u": uc_uid,
                                    "t": tenant_id,
                                    "reason": ORG_CLAIM_MISMATCH_REASON,
                                    "iat": issued_at,
                                },
                            )
                            ended = bool(getattr(result, "rowcount", 0))
                            if ended:
                                await _insert_membership_event(
                                    db,
                                    claims=claims,
                                    uc_uid=uc_uid,
                                    tenant_id=tenant_id,
                                    event_type="tenant.membership_ended",
                                    payload={
                                        "user_uc_uid": uc_uid,
                                        "status": "ended_claim",
                                        "reason": ORG_CLAIM_MISMATCH_REASON,
                                        "ops_center_org_id": str(org_id),
                                        "token_issued_at": issued_at.isoformat(),
                                    },
                                )
                            await db.commit()
                        except Exception as exc:  # noqa: BLE001 (refused either way)
                            await db.rollback()
                            ended = False
                            logger.error(
                                "ops_center_membership_end_failed",
                                uc_uid=uc_uid,
                                tenant_id=tenant_id,
                                error_type=type(exc).__name__,
                            )
                    logger.warning(
                        "ops_center_org_claim_mismatch",
                        uc_uid=uc_uid,
                        tenant_id=tenant_id,
                        membership_ended=ended,
                    )
                    raise _RequestRefusedError(_forbidden(NOT_A_MEMBER))
                # R3-1: a matching claim is not membership. A person on an org
                # tenant needs an ACTIVE row on every surface, whatever
                # MEMBERSHIP_GATE_ENFORCED says: no row, or an ended_claim /
                # suspended / revoked one (an older token still naming this
                # org after a newer one ended the row), is 403, never CLIENT.
                if row[1] != "active":
                    logger.warning(
                        "ops_center_org_member_not_active",
                        uc_uid=uc_uid,
                        tenant_id=tenant_id,
                        membership_status=row[1],
                    )
                    raise _RequestRefusedError(_forbidden(NOT_A_MEMBER))
                # GATE-198 (c): an ACTIVE row follows the Ops-Center role. The
                # role claim never touches membership itself, and no answer
                # (claim unset or missing) keeps the role as it is. The role
                # and its event commit together; a failure rolls both back and
                # refuses with 503 below rather than run on the stale role.
                #
                # R4-2 / R5-2 (0057): only a token issued AFTER the row's
                # authority_at may act on the role, and acting stamps
                # authority_at = iat, whether the role changes or is only
                # CONFIRMED: a newer same-role token is newer authority, so an
                # older token replayed after it can no longer reverse it. A
                # token that loses (older, same second, or no numeric iat)
                # neither promotes nor demotes: the request runs on the row's
                # CURRENT role, read after this check. The read above skips
                # the write for a token already stamped, so this is one
                # conditional UPDATE per newer token, not one per request.
                role = ops_center_membership_role(claims, self.settings)
                if role is None:
                    pass
                elif issued_at is None:
                    if role != row[2]:
                        logger.warning(
                            "ops_center_role_claim_undated",
                            uc_uid=uc_uid,
                            tenant_id=tenant_id,
                            role=row[2],
                        )
                elif row[3] is not None and row[3] >= issued_at:
                    if role != row[2]:
                        logger.warning(
                            "ops_center_role_claim_stale",
                            uc_uid=uc_uid,
                            tenant_id=tenant_id,
                            role=row[2],
                            claimed_role=role,
                        )
                else:
                    try:
                        # The subquery locks the row and reads the role it replaces,
                        # so the event names the true previous role even when
                        # another request changed it since the read above.
                        changed = (
                            await db.execute(
                                text(
                                    """
                                    UPDATE user_tenant_membership m
                                    SET role = :role, authority_at = :iat, updated_at = now()
                                    FROM (
                                        SELECT user_uc_uid, tenant_id, role
                                        FROM user_tenant_membership
                                        WHERE user_uc_uid = :u
                                          AND tenant_id = CAST(:t AS uuid)
                                        FOR UPDATE
                                    ) prev
                                    WHERE m.user_uc_uid = prev.user_uc_uid
                                      AND m.tenant_id = prev.tenant_id
                                      AND m.status = 'active'
                                      AND (m.authority_at IS NULL OR m.authority_at < :iat)
                                    RETURNING prev.role
                                    """
                                ),
                                {"u": uc_uid, "t": tenant_id, "role": role, "iat": issued_at},
                            )
                        ).first()
                        if changed is None:
                            # R6: the UPDATE matched no row. A newer authority
                            # stamped it, or an end (ended_claim, an admin's
                            # suspend/revoke) landed after the read above;
                            # re-read, and serve only a row still ACTIVE.
                            status = (
                                await db.execute(
                                    text(
                                        """
                                        SELECT status FROM user_tenant_membership
                                        WHERE user_uc_uid = :u
                                          AND tenant_id = CAST(:t AS uuid)
                                        """
                                    ),
                                    {"u": uc_uid, "t": tenant_id},
                                )
                            ).scalar_one_or_none()
                            await db.commit()
                            if status != "active":
                                logger.warning(
                                    "ops_center_org_member_not_active",
                                    uc_uid=uc_uid,
                                    tenant_id=tenant_id,
                                    membership_status=status,
                                )
                                raise _RequestRefusedError(_forbidden(NOT_A_MEMBER))
                            if role != row[2]:
                                logger.warning(
                                    "ops_center_role_claim_stale",
                                    uc_uid=uc_uid,
                                    tenant_id=tenant_id,
                                    role=row[2],
                                    claimed_role=role,
                                )
                        elif changed[0] != role:
                            await _insert_membership_event(
                                db,
                                claims=claims,
                                uc_uid=uc_uid,
                                tenant_id=tenant_id,
                                event_type="tenant.membership_role_changed",
                                payload={
                                    "user_uc_uid": uc_uid,
                                    "role": role,
                                    "previous_role": changed[0],
                                    "source": "ops_center_role_claim",
                                    "token_issued_at": issued_at.isoformat(),
                                },
                            )
                            logger.info(
                                "ops_center_role_synced",
                                uc_uid=uc_uid,
                                tenant_id=tenant_id,
                                previous_role=changed[0],
                                role=role,
                            )
                        await db.commit()
                    except _RequestRefusedError:
                        raise
                    except Exception:
                        await db.rollback()
                        raise
                return True
        except _RequestRefusedError:
            raise
        except Exception as exc:  # noqa: BLE001 (the org-claim check fails closed)
            logger.warning(
                "ops_center_org_claim_check_failed",
                uc_uid=uc_uid,
                tenant_id=tenant_id,
                error_type=type(exc).__name__,
            )
            raise _RequestRefusedError(_membership_unavailable()) from exc

    def _is_org_lookup_token(self, claims: dict[str, Any]) -> bool:
        lookup_audience = self.settings.ORG_LOOKUP_AUDIENCE
        lookup_client = self.settings.ORG_LOOKUP_CLIENT_ID
        if lookup_audience and lookup_audience in _audiences(claims):
            return True
        return bool(lookup_client) and lookup_client in (
            claims.get("azp"),
            claims.get("client_id"),
        )

    def _is_page_client_token(self, claims: dict[str, Any]) -> bool:
        """True for any Keycloak token a page client was issued, whatever its aud.

        Membership is checked for every one of them, including a page token
        that also carries the MCP audience through a realm mapper.
        """
        return (
            claims.get("iss") == self.settings.KEYCLOAK_ISSUER
            and claims.get("azp") in self.settings.KEYCLOAK_PAGE_CLIENT_IDS
        )

    async def _provisioning_state_refusal(self, claims: dict[str, Any]) -> Response | None:
        """403 / 503 for a tenant Ops-Center suspended or archived, else None."""
        tenant_id = str(claims.get("tenant_id") or "")
        try:
            uuid.UUID(tenant_id)
        except ValueError:
            return None  # not a workspace id; every downstream set-point refuses it
        uc_uid = str(claims.get("uc_uid") or claims.get("sub") or "")
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, tenant_id, uc_uid, self.settings)
                state = (
                    await db.execute(
                        text(
                            "SELECT provisioning_state FROM tenants "
                            "WHERE id = CAST(:t AS uuid)"
                        ),
                        {"t": tenant_id},
                    )
                ).scalar_one_or_none()
                await db.rollback()
        except Exception as exc:  # noqa: BLE001 (the state check fails closed)
            logger.warning(
                "provisioning_state_lookup_failed",
                tenant_id=tenant_id,
                error_type=type(exc).__name__,
            )
            return _membership_unavailable()
        if state == "archived":
            logger.info("provisioning_state_refused", tenant_id=tenant_id, state=state)
            return _forbidden(WORKSPACE_ARCHIVED)
        if state == "suspended" and not _is_service_account_token(
            claims, self.settings.OPS_CENTER_SERVICE_CLIENT_IDS
        ):
            logger.info("provisioning_state_refused", tenant_id=tenant_id, state=state)
            return _forbidden(WORKSPACE_SUSPENDED)
        return None

    async def _page_member(self, claims: dict[str, Any]) -> bool | None:
        """Active-membership check for a page-client token.

        True or False is the answer; None means the lookup itself failed (the
        caller answers 503, still refusing, but never claims "not a member").
        """
        uc_uid = str(claims.get("uc_uid") or "")
        tenant_id = str(claims.get("tenant_id") or "")
        try:
            uuid.UUID(tenant_id)
        except ValueError:
            return False
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, tenant_id, uc_uid, self.settings)
                return bool(await _user_is_active_member(db, uc_uid, tenant_id))
        except Exception as exc:  # noqa: BLE001 (membership failures fail closed)
            logger.warning("page_token_membership_lookup_failed", error_type=type(exc).__name__)
            return None

    async def _lookup_human_membership_role(
        self, uc_uid: str, tenant_id: str, *, fail_closed: bool = False
    ) -> str | None:
        """Return the caller's active role for this tenant, or ``None``.

        With ``fail_closed`` (an org-tenant person, R6) a failed read refuses
        with 503 instead of answering ``None``.

        The boolean membership predicate is the same SECURITY DEFINER gate used
        by the request paths. The role read then runs through the normal app
        session with both RLS GUCs bound, so an active row in another tenant can
        never provide an uplift.
        """
        try:
            async with async_session_maker() as db:
                await bind_session_context(db, tenant_id, uc_uid, self.settings)
                if not await _user_is_active_member(db, uc_uid, tenant_id):
                    return None
                result = await db.execute(
                    text(
                        """
                        SELECT role
                        FROM user_tenant_membership
                        WHERE user_uc_uid = :u
                          AND tenant_id = CAST(:t AS uuid)
                          AND status = 'active'
                        """
                    ),
                    {"u": uc_uid, "t": tenant_id},
                )
                return result.scalar_one_or_none()
        except Exception as exc:
            if fail_closed:
                logger.warning(
                    "human_membership_role_lookup_failed",
                    uc_uid=uc_uid,
                    tenant_id=tenant_id,
                    error_type=type(exc).__name__,
                )
                raise _RequestRefusedError(_membership_unavailable()) from exc
            # Preserve the pre-existing human-token behavior when the optional
            # role enrichment cannot be read. If membership enforcement is on,
            # its existing downstream predicate remains the fail-closed gate.
            logger.warning(
                "human_membership_role_lookup_failed",
                uc_uid=uc_uid,
                tenant_id=tenant_id,
                error=str(exc),
            )
            return None

    async def _validate_brigade(self, token: str) -> dict[str, Any] | None:
        brigade_claims = verify_brigade_jwt(token)
        if brigade_claims is None:
            return None

        # Preserve the deployed workspace_id-only tenant boundary. Legacy org_id
        # has app-specific meanings and cannot select a Contact workspace.
        tenant_id = str(brigade_claims.get("workspace_id") or "")
        uc_uid = str(brigade_claims.get("sub") or "")
        if not tenant_id or not uc_uid:
            logger.warning(
                "brigade_identity_missing",
                has_tenant=bool(tenant_id),
                has_sub=bool(uc_uid),
            )
            return None

        try:
            async with async_session_maker() as db:
                # Bind the verified Brigade token's asserted tenant as the RLS
                # context (transaction-local via set_config is_local=true; it
                # never leaks to the pooled connection) so this resolution read
                # satisfies the tenants_select policy (id = current_tenant_id()).
                # The token is already signature/issuer/audience-verified, so
                # trusting its asserted workspace for the existence+metadata read
                # is safe; the same set_config pattern CO uses for normal requests.
                await db.execute(
                    text(
                        "SELECT set_config('app.tenant_id', :tid, true), "
                        "set_config('app.uc_uid', :uid, true)"
                    ),
                    {"tid": tenant_id, "uid": uc_uid},
                )
                row = await db.execute(
                    text(
                        """
                        SELECT id, slug, hipaa_mode
                        FROM tenants
                        WHERE id = CAST(:tenant_id AS uuid)
                          AND deprecated_at IS NULL
                        """
                    ),
                    {"tenant_id": tenant_id},
                )
                tenant = row.mappings().first()
                # Membership gate (design §4.4): a revoked membership must
                # immediately disable Brigade access for this tenant. Reuse the
                # already-open session; check only when the flag is on (no
                # behavior change otherwise). uc_uid here is the federated
                # service-principal sub from the verified Brigade JWT. Fail-closed.
                membership_role = None
                if tenant is not None:
                    member = await db.execute(text(
                        "SELECT role FROM user_tenant_membership "
                        "WHERE user_uc_uid=:u AND tenant_id=:t AND status='active'"
                    ), {"u": uc_uid, "t": str(tenant["id"])})
                    membership_role = member.scalar_one_or_none()
                member_ok = (
                    not self.settings.MEMBERSHIP_GATE_ENFORCED or membership_role is not None
                )
        except Exception as exc:
            logger.warning(
                "brigade_identity_lookup_failed",
                reason="tenant-lookup-failed",
                error=str(exc),
            )
            return None

        if tenant is None:
            logger.warning("brigade_identity_lookup_failed", reason="tenant-not-found")
            return None

        if not member_ok:
            logger.warning(
                "brigade_membership_denied",
                uc_uid=uc_uid,
                tenant_id=str(tenant["id"]),
            )
            return None

        scopes = brigade_claims.get("scopes", [])
        if not isinstance(scopes, list):
            logger.warning("brigade_identity_lookup_failed", reason="scopes-not-list")
            return None
        role = str(brigade_claims.get("role") or _role_from_scopes(scopes)).upper()
        # The suite contract authorizes ingestion with contacts:read /
        # contacts:write; CO's MCP tools gate on the internal person:read /
        # person:write. Map so a federated contacts:* token satisfies them.
        effective_scopes = {str(s) for s in scopes}
        if membership_role == "viewer":
            # A service token cannot exceed its current workspace membership.
            effective_scopes &= {"contacts:read", "person:read", "organization:read", "tenant:read"}
            role = "CLIENT"
        if "contacts:read" in effective_scopes or "contacts:write" in effective_scopes:
            effective_scopes.add("person:read")
        if "contacts:write" in effective_scopes:
            effective_scopes.add("person:write")
        return {
            "sub": uc_uid,
            "uc_uid": uc_uid,
            "tenant_id": str(tenant["id"]),
            "tenant_slug": str(tenant["slug"]),
            "tenant_hipaa": bool(tenant["hipaa_mode"]),
            "iss": self.settings.BRIGADE_TRUSTED_ISSUER,
            "aud": self.settings.BRIGADE_EXPECTED_AUDIENCE,
            "preferred_username": uc_uid,
            "scope": " ".join(sorted(effective_scopes)),
            "realm_access": {"roles": [role]},
            "brigade_claims": brigade_claims,
        }

    async def _validate_pat(
        self,
        token: str,
    ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        token_hash = hashlib.sha256(token.encode()).digest()
        try:
            async with async_session_maker() as db:
                row = await db.execute(
                    text(
                        """
                        SELECT id, tenant_id, user_uc_uid, display_name,
                               scopes, expires_at, revoked_at
                        FROM lookup_personal_access_token(:token_hash)
                        """
                    ),
                    {"token_hash": token_hash},
                )
                data = row.mappings().first()
                if data is None:
                    return None, "personal access token not found", None
                if data["revoked_at"] is not None:
                    return None, "personal access token revoked", None
                expires_at = data["expires_at"]
                if expires_at is not None:
                    expiry = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)
                    if expiry <= datetime.now(UTC):
                        return None, "personal access token expired", None
                # CNT59-R2-1: a PAT never outlives or outranks its owner. At
                # every use, read the owner's CURRENT membership in the PAT's
                # tenant, whatever MEMBERSHIP_GATE_ENFORCED says: a gone,
                # suspended, revoked or removed owner (or a suspended or
                # archived tenant, via the 0059 predicate) ends the PAT.
                owner_role = await _pat_owner_membership_role(
                    db, str(data["user_uc_uid"]), str(data["tenant_id"]), self.settings
                )
                if owner_role is None:
                    logger.warning(
                        "pat_membership_denied",
                        uc_uid=str(data["user_uc_uid"]),
                        tenant_id=str(data["tenant_id"]),
                    )
                    return None, "personal access token membership revoked", None
        except Exception as exc:
            logger.warning("pat_lookup_failed", error=str(exc))
            return None, "personal access token lookup failed", None

        pat_role = _pat_effective_role(owner_role)
        if pat_role is None:
            logger.warning(
                "pat_owner_role_unknown",
                uc_uid=str(data["user_uc_uid"]),
                tenant_id=str(data["tenant_id"]),
            )
            return None, "personal access token owner role unknown", None
        stored_scopes = list(data["scopes"] or [])
        empty_scope = not stored_scopes
        requested = stored_scopes or self._pat_inherited_scope().split()
        scopes = _pat_owner_scope_ceiling(requested, owner_role)
        claims: dict[str, Any] = {
            "sub": str(data["user_uc_uid"]),
            "uc_uid": str(data["user_uc_uid"]),
            "tenant_id": str(data["tenant_id"]),
            "iss": "contact-ops:personal-access-token",
            "aud": self.settings.KEYCLOAK_AUDIENCE,
            "preferred_username": str(data["user_uc_uid"]),
            "scope": " ".join(scopes),
            "realm_access": {"roles": [pat_role]},
            "act": {"sub": f"pat:{data['id']}"},
            "pat_id": str(data["id"]),
            "pat_display_name": str(data["display_name"]),
        }
        if empty_scope:
            # CNT59-R2-2: this PAT is read-only only because it was minted
            # without explicit scopes; a refused write logs one WARN for it.
            claims["pat_empty_scope"] = True
        return claims, None, str(data["id"])

    async def _mark_pat_used(self, pat_id: str) -> None:
        try:
            async with async_session_maker() as db:
                await db.execute(
                    text("SELECT mark_personal_access_token_used(CAST(:pat_id AS uuid))"),
                    {"pat_id": pat_id},
                )
                await db.commit()
        except Exception as exc:
            logger.warning("pat_last_used_update_failed", pat_id=pat_id, error=str(exc))

    # ---------- JWKS cache ----------

    async def _resolve_key(self, kid: str | None) -> dict[str, Any] | None:
        key = self._find_in_cached_jwks(kid)
        if key is not None:
            return key

        # Cache miss OR kid not in current JWKS — force refresh.
        await self._refresh_jwks()
        return self._find_in_cached_jwks(kid)

    def _find_in_cached_jwks(self, kid: str | None) -> dict[str, Any] | None:
        if self._jwks is None:
            return None
        for k in self._jwks.get("keys", []):
            if k.get("kid") == kid:
                return k
        return None

    async def _refresh_jwks(self) -> None:
        """Fetch JWKS from Keycloak. Coalesces concurrent refreshes."""
        async with self._jwks_lock:
            now = time.time()
            # If another coroutine just refreshed, skip.
            if self._jwks is not None and now < self._jwks_expires - 5:
                return

            url = self.settings.KEYCLOAK_JWKS_URL
            if not url:
                logger.error("jwks_url_unconfigured")
                return

            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    self._jwks = resp.json()
                    self._jwks_expires = now + self.settings.JWKS_CACHE_TTL_SECONDS
                    logger.info(
                        "jwks_refreshed",
                        keys=len(self._jwks.get("keys", [])),
                        ttl_s=self.settings.JWKS_CACHE_TTL_SECONDS,
                    )
            except httpx.HTTPError as exc:
                logger.warning("jwks_fetch_failed", url=url, error=str(exc))

    # ---------- standalone-mode claims ----------

    def _standalone_claims(self) -> dict[str, Any]:
        return {
            "sub": self.settings.STANDALONE_USER_ID,
            "iss": "standalone://contact-ops",
            "aud": self.settings.KEYCLOAK_AUDIENCE,
            "tenant_id": self.settings.STANDALONE_TENANT_ID,
            "tenant_slug": "standalone",
            "tenant_hipaa": False,
            "email": "REMOVED",
            "preferred_username": "standalone-user",
            "uc_uid": self.settings.STANDALONE_USER_ID,
        }

    @staticmethod
    def _pat_inherited_scope() -> str:
        """Read-only scopes inherited by PATs with no explicit scope list.

        A PAT minted before CNT-SEC-2 may have an empty ``scopes`` array.
        Rather than granting a broad default (which included write and admin
        scopes), an empty-scope PAT is restricted to read-only access so it
        cannot mutate data, issue further tokens, or apply proposals.
        """
        return (
            " ".join(
                [
                    "people:read",
                    "orgs:read",
                    "relationships:read",
                    "inbox:read",
                    "connectors:read",
                    "carddav:read",
                    "contactops:inbox.review",
                    "dedup:read",
                    "pat:read",
                ]
            )
        )


# ---------- helpers (module level so they're easy to test) ----------


def _build_actor_chain(claims: dict[str, Any]) -> dict[str, Any]:
    """Return the full nested actor chain from the claims.

    OBO chain encoding per RFC 8693 + design doc §3 + §6.3:

        {"sub": user, "act": {"sub": agent, "act": {"sub": upstream}}}

    The chain is preserved verbatim — Contact-Ops stores it in
    `action_event.actor` JSONB so audit queries can reconstruct
    'who, on behalf of whom, via which intermediate'.
    """
    chain: dict[str, Any] = {"sub": claims.get("sub")}
    act = claims.get("act")
    if isinstance(act, dict):
        chain["act"] = _build_actor_chain(act)
    return chain


def _root_subject(claims: dict[str, Any]) -> str:
    """Walk the actor chain to find the root (human) subject.

    Used to denormalize `human_authority` on action_event so 'show me
    everything Aaron did, regardless of which agent did the writing' is
    a single index scan.
    """
    current: dict[str, Any] | None = claims
    while current is not None:
        sub = current.get("sub")
        act = current.get("act")
        if not isinstance(act, dict):
            return str(sub) if sub else ""
        current = act
    return ""


BEARER_TYP = "Bearer"


def _is_service_account_token(claims: dict[str, Any], service_clients: list[str]) -> bool:
    """True only for a Keycloak service-account (client-credentials) token (GATE-299).

    Decided by facts Keycloak sets and a person cannot choose, never by a
    username shape (a person may self-register "service-account-x@...") and
    never by azp alone. ALL must hold:

      * no sign-in session: neither ``sid`` nor ``session_state``;
      * a ``client_id`` (or the older ``clientId``) claim, ``azp`` equal to it,
        and ``preferred_username`` exactly "service-account-" + that client id;
      * when ``service_clients`` is non-empty, ``azp`` is one of them (the list
        only narrows which service clients are exempt, R3-2).
    """
    if claims.get("sid") or claims.get("session_state"):
        return False
    azp = claims.get("azp")
    if not isinstance(azp, str) or not azp:
        return False
    client_id = claims.get("client_id") or claims.get("clientId")
    if not isinstance(client_id, str) or client_id != azp:
        return False
    username = claims.get("preferred_username")
    # Keycloak stores usernames lower-cased, client ids keep their case.
    if not (isinstance(username, str) and username == f"service-account-{client_id.lower()}"):
        return False
    # R3-2: the list only NARROWS which service clients are exempt.
    return not service_clients or azp in service_clients


# CNT59-R2-1: the role a PAT acts with is the owner's CURRENT membership role,
# capped at STAFF (a PAT is never an ADMIN or MANAGER credential).
_PAT_ROLE_CAP = "STAFF"
# Scopes only a tenant admin holds. A PAT keeps them only while its owner is
# still an admin; a demoted owner's PATs lose them at the next use.
_PAT_ADMIN_ONLY_SCOPES = frozenset({"pat:write", "carddav:admin"})


async def _pat_owner_membership_role(
    db: Any, uc_uid: str, tenant_id: str, settings: Any
) -> str | None:
    """The PAT owner's active membership role in ``tenant_id``, or None.

    Uses the SECURITY DEFINER ``user_is_active_member`` predicate (status
    'active' and tenant provisioning state 'active'), then reads the role
    with both RLS GUCs bound to the owner and the PAT's tenant.
    """
    if not uc_uid:
        return None
    await bind_session_context(db, tenant_id, uc_uid, settings)
    if not await _user_is_active_member(db, uc_uid, tenant_id):
        return None
    role = (
        await db.execute(
            text(
                """
                SELECT role
                FROM user_tenant_membership
                WHERE user_uc_uid = :u
                  AND tenant_id = CAST(:t AS uuid)
                  AND status = 'active'
                """
            ),
            {"u": uc_uid, "t": tenant_id},
        )
    ).scalar_one_or_none()
    return str(role) if role is not None else None


def _pat_effective_role(owner_membership_role: str | None) -> str | None:
    """min(owner's current role, STAFF); None for an unknown membership role."""
    mapped = _MEMBERSHIP_ROLE_TO_REALM_ROLE.get(str(owner_membership_role or "").lower())
    if mapped is None:
        return None
    return min(
        (mapped, _PAT_ROLE_CAP),
        key=_HUMAN_ROLE_LADDER.__getitem__,
    )


def _is_admin_only_scope(scope: str) -> bool:
    return (
        scope in _PAT_ADMIN_ONLY_SCOPES
        or scope.startswith("admin:")
        or scope.endswith(".admin")
        or scope.endswith(":admin")
    )


def _pat_owner_scope_ceiling(scopes: list[str], owner_membership_role: str) -> list[str]:
    """Intersect a PAT's stored scopes with what its owner may hold NOW.

    Keycloak, not this DB, holds a user's scopes, so the ceiling is derived
    from the owner's current membership role:
      * admin: every stored scope;
      * manager / member: every stored scope except admin-only ones;
      * viewer: only ``*:read`` scopes;
      * anything else: nothing.
    Order and duplicates of the stored list are preserved for stable claims.
    """
    role = str(owner_membership_role or "").lower()
    if role == "admin":
        allowed = list(scopes)
    elif role in ("manager", "member"):
        allowed = [s for s in scopes if not _is_admin_only_scope(s)]
    elif role == "viewer":
        allowed = [s for s in scopes if s.endswith(":read")]
    else:
        allowed = []
    return list(dict.fromkeys(allowed))


async def _is_org_tenant(db: Any, tenant_id: str, uc_uid: str, settings: Any) -> bool:
    """True when the tenant is owned by an Ops-Center org (one indexed read).

    Binds the tenant GUC on ``db`` (transaction-local) so the tenants RLS
    policy admits the read; an unknown tenant reads as not an org tenant.
    """
    await bind_session_context(db, tenant_id, uc_uid, settings)
    org_id = (
        await db.execute(
            text("SELECT ops_center_org_id FROM tenants WHERE id = CAST(:t AS uuid)"),
            {"t": tenant_id},
        )
    ).scalar_one_or_none()
    return org_id is not None


def _uuid_or_none(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _org_id_claim(raw: Any) -> uuid.UUID | None:
    """The token's Ops-Center org id, or None when absent, empty or not a UUID."""
    if raw is None or raw == "":
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


def _warn_org_claim_absent(uc_uid: str, tenant_id: str) -> None:
    """One structured warning per user per hour; never any token content."""
    now = time.monotonic()
    last = _ORG_CLAIM_ABSENT_LOGGED.get(uc_uid)
    if last is not None and now - last < _ORG_CLAIM_ABSENT_LOG_INTERVAL:
        return
    if len(_ORG_CLAIM_ABSENT_LOGGED) >= _ORG_CLAIM_ABSENT_LOG_MAX_USERS:
        _ORG_CLAIM_ABSENT_LOGGED.clear()
    _ORG_CLAIM_ABSENT_LOGGED[uc_uid] = now
    logger.warning(
        "ops_center_org_claim_absent",
        uc_uid=uc_uid,
        tenant_id=tenant_id,
        note=(
            "A human token for an org tenant carries no valid Ops-Center org "
            "claim; the request is refused and the membership left as is. "
            "If this repeats for many users, check the Keycloak claim mapper."
        ),
    )


async def _insert_membership_event(
    db: Any,
    *,
    claims: dict[str, Any],
    uc_uid: str,
    tenant_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    """Insert a membership-change ``action_event`` on the caller's session.

    Runs in the SAME transaction as the membership write it records (R2-5), as
    the app role (INSERT is granted on action_event; UPDATE/DELETE are not),
    tenant-bound by RLS. It never commits and never swallows an error: the
    caller commits both or rolls both back. Aggregate is the tenant.
    """
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    await db.execute(
        text(
            """
            INSERT INTO action_event (
                event_type, event_version,
                tenant_id, aggregate_type, aggregate_id,
                payload, actor, actor_type,
                human_authority,
                evidence, status,
                content_hash
            ) VALUES (
                :event_type, 1,
                CAST(:tenant_id AS uuid), 'tenant'::entity_kind,
                CAST(:tenant_id AS uuid),
                CAST(:payload AS jsonb), CAST(:actor AS jsonb), 'human'::actor_type,
                CAST(:human_authority AS uuid),
                CAST(:evidence AS jsonb), 'applied'::event_status,
                :content_hash
            )
            """
        ),
        {
            "event_type": event_type,
            "tenant_id": tenant_id,
            "payload": payload_json,
            "actor": json.dumps(
                _build_actor_chain(claims), sort_keys=True, separators=(",", ":")
            ),
            # The person whose membership changed; never an agent id from an
            # act chain (the column is a uuid).
            "human_authority": _uuid_or_none(uc_uid),
            "evidence": json.dumps(
                {"source": "ops-center-org-claim", "client_id": claims.get("azp")},
                sort_keys=True,
                separators=(",", ":"),
            ),
            "content_hash": hashlib.sha256(payload_json.encode("utf-8")).digest(),
        },
    )


def _audiences(claims: dict[str, Any]) -> set[str]:
    aud = claims.get("aud")
    if isinstance(aud, str):
        return {aud}
    if isinstance(aud, list):
        return {str(a) for a in aud}
    return set()


def _is_audience_error(exc: Exception) -> bool:
    """python-jose's wrong-aud (JWTClaimsError) or missing-aud (JWTError) failure."""
    message = str(exc)
    return "audience" in message.lower() or 'missing required key "aud"' in message


def _is_access_token_type(claims: dict[str, Any]) -> bool:
    """False for any token Keycloak typed as something other than an access token.

    ID, Refresh and Logout tokens carry their own ``typ``. A token without a
    ``typ`` passes here (non-Keycloak issuers on the MCP audience); the page
    path additionally requires ``typ == "Bearer"``.
    """
    return "typ" not in claims or claims["typ"] == BEARER_TYP


def _role_from_scopes(scopes: list[Any]) -> str:
    normalized = {str(scope) for scope in scopes}
    if "admin:debug" in normalized or "admin:*" in normalized:
        return "ADMIN"
    # Suite scopes are resource:action (e.g. contacts:write); the legacy
    # convention was write:resource. Accept both for the member+ -> STAFF map.
    if any(scope.startswith("write:") or scope.endswith(":write") for scope in normalized):
        return "STAFF"
    return "CLIENT"


def _active_membership_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if str(row.get("status") or "") == "active"]


def _select_human_tenant(rows: list[dict[str, Any]]) -> str | None:
    """Pick the tenant for a verified human whose connector token has no tenant_id.

    Returns the one active tenant, or None when the choice is ambiguous and the
    caller must refuse with ``tenant_ambiguous``.

    A single active membership resolves on its own. With several, the user's
    home workspace is the one membership stamped ``is_default`` (the onboarding
    path stamps exactly one). With NO default -- or MORE than one, which the DB
    does not maintain -- there is no safe deterministic pick: choosing by
    ``added_at`` (earliest) would silently route the user to a tenant they may
    not intend, and a later-joined org would outrank their original workspace.
    The resolver refuses with ``tenant_ambiguous`` (F3); the user picks
    explicitly via switch-workspace. Never fall back to earliest.
    """
    if not rows:
        return None
    tenant_ids = {str(row["tenant_id"]) for row in rows if row.get("tenant_id")}
    if len(tenant_ids) == 1:
        return tenant_ids.pop()
    # Rule (R7-2): several active memberships -> the single is_default one;
    # zero or several defaults -> 403 tenant_ambiguous. Never pick the earliest.
    defaults = [row for row in rows if bool(row.get("is_default"))]
    if len(defaults) == 1:
        return str(defaults[0]["tenant_id"])
    return None


def _forbidden(reason: str) -> Response:
    return Response(
        content=json.dumps({"error": "forbidden", "detail": reason}).encode(),
        status_code=status.HTTP_403_FORBIDDEN,
        media_type="application/json",
    )


def _tenant_ambiguous() -> Response:
    return Response(
        content=b'{"error":"tenant_ambiguous"}',
        status_code=status.HTTP_403_FORBIDDEN,
        media_type="application/json",
    )


def _no_account(onboarding_url: str) -> Response:
    return Response(
        content=json.dumps(
            {"error": "no_account", "onboarding_url": onboarding_url}
        ).encode(),
        status_code=status.HTTP_403_FORBIDDEN,
        media_type="application/json",
    )


def _membership_inactive() -> Response:
    """403 when a membership row exists for the identity but none is active.

    Removed / revoked / suspended / ended_claim rows (or active rows only in a
    suspended / archived workspace) mean the account's access has ended. This
    is NOT ``no_account``: there is no onboarding_url, and the answer must
    never route the user to POST /api/auth/onboard, where it would provision a
    fresh personal workspace for the removed account (R4-A).
    """
    return Response(
        content=json.dumps(
            {
                "error": "membership_inactive",
                "detail": "no active membership for this user",
            }
        ).encode(),
        status_code=status.HTTP_403_FORBIDDEN,
        media_type="application/json",
    )


def _membership_unavailable() -> Response:
    """503 when the membership lookup failed: refused, and retryable."""
    return Response(
        content=json.dumps(
            {"error": "unavailable", "detail": "membership check unavailable"}
        ).encode(),
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        media_type="application/json",
        headers={"Retry-After": "5"},
    )


def _unauthorized(
    reason: str,
    *,
    request: Request | None = None,
    token_present: bool = True,
) -> Response:
    if request is not None and request.url.path in {"/mcp", "/mcp/"}:
        return mcp_unauthorized_response(token_present=token_present)
    return Response(
        content=b'{"detail":"unauthorized"}',
        status_code=status.HTTP_401_UNAUTHORIZED,
        media_type="application/json",
        headers={"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{reason}"'},
    )
