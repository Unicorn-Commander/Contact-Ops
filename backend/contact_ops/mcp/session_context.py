"""Re-bind a tool's RLS session context after a mid-handler commit.

``bind_session_context`` sets ``app.tenant_id`` (and ``app.uc_uid``) with
``set_config(..., true)``: transaction-local. A tool handler that commits
``ctx.db`` part-way (erasure / offboard: the SQL erase must be durable before
any outside store is purged) therefore starts its next transaction with NO
tenant GUC, and under FORCE RLS the non-superuser app role then sees and may
write nothing. Every statement after such a commit must run after
:func:`rebind_tool_session`.
"""

from __future__ import annotations

from contact_ops.core.config import get_settings
from contact_ops.core.database import bind_session_context
from contact_ops.mcp.registry import MCPContext


async def rebind_tool_session(ctx: MCPContext) -> None:
    """Bind ``ctx.db`` to the caller's tenant + uc_uid for the new transaction."""
    uc_uid = str(ctx.claims.get("uc_uid") or ctx.user_id)
    await bind_session_context(ctx.db, str(ctx.tenant_id), uc_uid, get_settings())


__all__ = ["rebind_tool_session"]
