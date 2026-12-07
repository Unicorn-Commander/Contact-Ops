"""RBAC and OAuth scope checks for MCP tools."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

import structlog

from contact_ops.mcp.errors import (
    INSUFFICIENT_ROLE,
    INSUFFICIENT_SCOPE,
    TENANT_MISMATCH,
    ToolError,
)
from contact_ops.mcp.registry import MCPContext

ROLE_LADDER = {"CLIENT": 0, "STAFF": 1, "MANAGER": 2, "ADMIN": 3}
KNOWN_SCOPES = frozenset({"admin:debug"})

logger = structlog.get_logger(__name__)

# CNT59-R2-2: PAT ids already warned about, so the WARN fires once per PAT
# per process. Bounded so a flood of distinct PATs cannot grow it forever.
_EMPTY_SCOPE_PAT_WARNED: set[str] = set()
_EMPTY_SCOPE_PAT_WARNED_MAX = 10_000


def get_role(claims: dict[str, Any]) -> str:
    tenant_role = str(claims.get("tenant_role") or "").upper()
    if tenant_role in ROLE_LADDER:
        return tenant_role
    roles = claims.get("realm_access", {}).get("roles", [])
    if isinstance(roles, str):
        roles = [roles]
    upper_roles = {str(role).upper() for role in roles}
    for role in ("ADMIN", "MANAGER", "STAFF", "CLIENT"):
        if role in upper_roles:
            return role
    return "CLIENT"


def get_platform_role(claims: dict[str, Any]) -> str:
    """Read only the original realm role, never tenant membership authority."""
    roles = claims.get("realm_access", {}).get("roles", [])
    if isinstance(roles, str):
        roles = [roles]
    upper_roles = {str(role).upper() for role in roles}
    for role in ("ADMIN", "MANAGER", "STAFF", "CLIENT"):
        if role in upper_roles:
            return role
    return "CLIENT"


def get_scopes(claims: dict[str, Any]) -> set[str]:
    raw = claims.get("scope", "")
    if isinstance(raw, str):
        return {scope for scope in raw.split() if scope}
    if isinstance(raw, list):
        return {str(scope) for scope in raw}
    return set()


def require_role(ctx: MCPContext, minimum: str) -> None:
    current = get_role(ctx.claims)
    if ROLE_LADDER.get(current, -1) < ROLE_LADDER[minimum]:
        raise ToolError(INSUFFICIENT_ROLE, f"requires {minimum}", retryable=False)


def require_platform_role(ctx: MCPContext, minimum: str) -> None:
    """Require a realm/platform role, excluding workspace membership roles."""
    current = get_platform_role(ctx.claims)
    if ROLE_LADDER.get(current, -1) < ROLE_LADDER[minimum]:
        raise ToolError(INSUFFICIENT_ROLE, f"requires platform {minimum}", retryable=False)


def require_tenant_role_or_platform(
    ctx: MCPContext, target_tenant_id: uuid.UUID, own_minimum: str
) -> None:
    """Authorize a tenant action without treating membership as platform power.

    An action on the caller's bound tenant uses the effective tenant role.  An
    action on any other tenant is a platform operation and uses only the
    original realm role.  The latter deliberately reuses
    :func:`require_tenant_access`, including its stable TENANT_MISMATCH error.
    """
    if target_tenant_id == ctx.tenant_id:
        require_role(ctx, own_minimum)
    else:
        require_tenant_access(ctx, target_tenant_id)


def require_scopes(ctx: MCPContext, scopes: Iterable[str]) -> None:
    required = set(scopes)
    if not required:
        return
    granted = get_scopes(ctx.claims)
    missing = sorted(required - granted)
    if missing:
        _warn_empty_scope_pat_write(ctx.claims, missing)
        raise ToolError(
            INSUFFICIENT_SCOPE,
            f"missing required scope(s): {', '.join(missing)}",
            retryable=False,
        )


def _warn_empty_scope_pat_write(claims: dict[str, Any], missing: list[str]) -> None:
    """WARN once when an empty-scope PAT is refused a write (CNT59-R2-2).

    Empty-scope PATs became read-only in CNT-SEC-3. Their owners get one log
    line (PAT id prefix and owner id, never the token) so an operator can
    tell them to re-mint the PAT with an explicit scopes list.
    """
    if not claims.get("pat_empty_scope"):
        return
    if all(scope.endswith(":read") for scope in missing):
        return
    pat_id = str(claims.get("pat_id") or "")
    if not pat_id or pat_id in _EMPTY_SCOPE_PAT_WARNED:
        return
    if len(_EMPTY_SCOPE_PAT_WARNED) >= _EMPTY_SCOPE_PAT_WARNED_MAX:
        _EMPTY_SCOPE_PAT_WARNED.clear()
    _EMPTY_SCOPE_PAT_WARNED.add(pat_id)
    logger.warning(
        "empty_scope_pat_write_refused",
        pat_id_prefix=pat_id[:8],
        owner=str(claims.get("uc_uid") or claims.get("sub") or ""),
    )


def require_import_role_and_scopes(ctx: MCPContext, auto_approve: bool) -> None:
    """RBAC for the CSV/vCard import tools, shared by MCP and REST.

    STAFF + person:write + person:bulk are always required; auto-approving a
    high-confidence row (auto_approve=True) additionally requires
    proposal:auto-apply so the review inbox cannot be bypassed. Raises
    ToolError, which the REST routes translate to 403.
    """
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("person:write", "person:bulk"))
    if auto_approve:
        require_scopes(ctx, ("proposal:auto-apply",))


def require_tenant_access(ctx: MCPContext, target_tenant_id: uuid.UUID) -> None:
    """Verify the caller may act on ``target_tenant_id``.

    Canonical cross-tenant rule (CLAUDE.md): the caller's own tenant is always
    allowed; any other tenant requires the ADMIN role, the only sanctioned
    cross-tenant path. Raises TENANT_MISMATCH otherwise.
    """
    if target_tenant_id == ctx.tenant_id:
        return
    if get_platform_role(ctx.claims) != "ADMIN":
        raise ToolError(
            TENANT_MISMATCH,
            f"cross-tenant access to {target_tenant_id} requires ADMIN",
            retryable=False,
        )
