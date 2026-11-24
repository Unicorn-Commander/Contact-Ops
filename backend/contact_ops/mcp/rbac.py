"""RBAC and OAuth scope checks for MCP tools."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from contact_ops.mcp.errors import (
    INSUFFICIENT_ROLE,
    INSUFFICIENT_SCOPE,
    TENANT_MISMATCH,
    ToolError,
)
from contact_ops.mcp.registry import MCPContext

ROLE_LADDER = {"CLIENT": 0, "STAFF": 1, "MANAGER": 2, "ADMIN": 3}
KNOWN_SCOPES = frozenset({"admin:debug"})


def get_role(claims: dict[str, Any]) -> str:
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


def require_scopes(ctx: MCPContext, scopes: Iterable[str]) -> None:
    required = set(scopes)
    if not required:
        return
    granted = get_scopes(ctx.claims)
    missing = sorted(required - granted)
    if missing:
        raise ToolError(
            INSUFFICIENT_SCOPE,
            f"missing required scope(s): {', '.join(missing)}",
            retryable=False,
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
    if get_role(ctx.claims) != "ADMIN":
        raise ToolError(
            TENANT_MISMATCH,
            f"cross-tenant access to {target_tenant_id} requires ADMIN",
            retryable=False,
        )


