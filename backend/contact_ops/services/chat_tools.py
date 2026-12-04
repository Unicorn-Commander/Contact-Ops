"""LLM-facing wrappers around curated Contact-Ops MCP tools."""

from __future__ import annotations

import json
import uuid
from typing import Any

from pydantic import BaseModel

from contact_ops.core.config import get_settings
from contact_ops.core.database import (
    async_session_maker,
    audit_session_maker,
    bind_session_context,
)
from contact_ops.billing import AGENT_RUN_METRIC, check_quota, get_billing_provider
from contact_ops.mcp.entitlement import DEFAULT_TIER, check_entitlement, tier_for_tool
from contact_ops.mcp.errors import ToolError
from contact_ops.mcp.registry import MCPContext, ToolDef, get_tool
from contact_ops.mcp.tools import register_all_tools
from contact_ops.mcp.tools.common import enforce_tool_rbac

register_all_tools()

# Reads, plus proposals a person approves. Contact fields, notes and connector
# data reach the model as text, so a tool that writes or starts work on the
# model's word alone must not be listed here: append_note, pull_connector_now,
# the run_*_now agents (run_confidence_approver_now applies proposals) and
# propose_vcard_records (its auto_approve flag applies rows). Token metadata
# (list_personal_access_tokens) is left out too. Each has a control in the app.
CURATED_MCP_TOOLS: tuple[str, ...] = (
    # Name search: list_people and list_organizations take filters, not names.
    "search_people",
    # Name or email, and it lists duplicates; find_person_by_identifier errors on them.
    "search_people_for_identity_link",
    "search_organizations",
    "find_person_by_identifier",
    "list_people",
    "list_organizations",
    "get_person",
    "get_organization",
    "list_pending_proposals",
    "suggest_relationships",
    # The only write: it lands in the Review Queue, with a score the app computes.
    "propose_merge",
    "list_notes",
    "list_connectors",
    "list_connector_runs",
    "get_brigade_registration_status",
    # Graph reasoning — let the analyst answer questions about the relationship
    # network. These return small, answer-shaped rows (not the whole graph), so
    # they fit the chat context. The agent resolves names→ids via the people/org
    # tools above, then calls these. Reads only (CLIENT + person:read).
    "who_knows",
    "shortest_path",
    "mutual_connections",
    "suggest_intro",
)

AI_CONTACTS_ANALYST_AGENT_SLUG = "ai-contacts-analyst"


class ChatRequestContext(BaseModel):
    """Trusted request context resolved from JWT middleware."""

    tenant_id: uuid.UUID
    user_id: str
    actor_chain: dict[str, Any]
    human_authority: str
    claims: dict[str, Any]
    request_id: str


class ChatToolExecutor:
    """Expose safe MCP tools as OpenAI function tools and execute them."""

    def definitions(self) -> list[dict[str, Any]]:
        definitions: list[dict[str, Any]] = []
        for name in CURATED_MCP_TOOLS:
            tool = get_tool(name)
            if tool is None:
                continue
            definitions.append(_to_openai_tool(tool))
        return definitions

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ChatRequestContext,
    ) -> dict[str, Any]:
        if name not in CURATED_MCP_TOOLS or name.startswith("apply_"):
            return {"error": f"tool '{name}' is not available to chat"}

        tool = get_tool(name)
        if tool is None:
            return {"error": f"tool '{name}' is not registered"}

        try:
            parsed = tool.input_model.model_validate(args)
        except Exception as exc:
            return {"error": f"invalid arguments: {exc}"}

        settings = get_settings()
        # uc_uid source: ctx.claims["uc_uid"] (normalized at JWT validation),
        # falling back to ctx.user_id.
        uc_uid = str(ctx.claims.get("uc_uid") or ctx.user_id)
        async with async_session_maker() as db, audit_session_maker() as audit_db:
            await bind_session_context(db, str(ctx.tenant_id), uc_uid, settings)
            await bind_session_context(audit_db, str(ctx.tenant_id), uc_uid, settings)
            mcp_ctx = MCPContext(
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                actor_chain=ctx.actor_chain,
                human_authority=ctx.human_authority,
                db=db,
                audit_db=audit_db,
                request_id=ctx.request_id,
                claims=ctx.claims,
            )
            try:
                enforce_tool_rbac(mcp_ctx, tool)
                # Entitlement gate (P-00075 §4) — the in-app AI assistant honors
                # plan tiers too; shadow-first + self-host bypass live inside.
                entitlement_error = await check_entitlement(
                    tool_name=tool.name,
                    tenant_id=ctx.tenant_id,
                    db=db,
                    settings=settings,
                )
                if entitlement_error is not None:
                    raise entitlement_error
                # Quota gate (P-00075 billing) — same allowance check as MCP
                # dispatch; shadow-first + self-host bypass live inside.
                quota_error = await check_quota(tool.name, ctx.tenant_id, db, settings)
                if quota_error is not None:
                    raise quota_error
                output = await tool.handler(mcp_ctx, parsed)
                await db.commit()
                await audit_db.commit()
                # Meter the op after commit (best-effort, never raises); only
                # metered tools, never self-host. Dormant Manual provider logs.
                if (
                    settings.DEPLOYMENT_MODE != "self_host"
                    and tier_for_tool(tool.name) != DEFAULT_TIER
                ):
                    await get_billing_provider(settings).emit_usage(
                        tenant_id=str(ctx.tenant_id),
                        code=AGENT_RUN_METRIC,
                        properties={"tool": tool.name, "via": "chat"},
                    )
            except ToolError as exc:
                await db.rollback()
                await audit_db.rollback()
                return {"error": exc.message, "code": exc.code, "retryable": exc.retryable}
            except Exception:
                await db.rollback()
                await audit_db.rollback()
                raise
        result = output.model_dump(mode="json")
        if name == "list_pending_proposals" and isinstance(result, dict):
            result = _compact_pending_proposals(result)
        elif name in _ROW_LIST_TOOLS and isinstance(result, dict):
            result = _compact_rows(result)
        if _is_empty_result(result):
            # An empty list would otherwise be fed to the model as ``"items": []``,
            # which a small-context local model reads as "the tool is broken" or
            # silently drops in favour of an answer from memory. A plain
            # ``found: false`` plus a retry hint keeps the model honest and
            # gives it one concrete next step (try a different search) instead
            # of guessing. The full result is still available to the app layer
            # via the structured events; this only changes what the model sees.
            result = {
                "found": False,
                "note": (
                    "no results for this query; try a different name or a shorter "
                    "substring"
                ),
            }
        return result


def _is_empty_result(result: dict[str, Any]) -> bool:
    """True when a list-shaped tool came back with zero rows.

    Only list tools (``items`` / ``proposals``) are treated as empty; a
    single-entity tool returning an empty dict is a valid "not found" that
    the model already knows how to handle.
    """
    if "items" in result:
        items = result["items"]
        return isinstance(items, list) and not items
    if "proposals" in result:
        proposals = result["proposals"]
        return isinstance(proposals, list) and not proposals
    return False


_ROW_LIST_TOOLS = frozenset(
    {"search_people", "search_organizations", "list_people", "list_organizations"}
)


def _compact_rows(result: dict[str, Any]) -> dict[str, Any]:
    """Drop empty fields from list rows so more rows fit the model's context."""
    items = result.get("items")
    if not isinstance(items, list):
        return result
    compact = [
        {
            key: value
            for key, value in row.items()
            if key != "etag" and value is not None and value != "" and value != [] and value != {}
        }
        if isinstance(row, dict)
        else row
        for row in items
    ]
    return {**result, "items": compact}


def _compact_pending_proposals(result: dict[str, Any]) -> dict[str, Any]:
    """Slim ``list_pending_proposals`` for the chat context.

    The full result carries every proposal's before/after payload (~1.8 KB each,
    ~30 k tokens for 50 rows) — fine for a 200 k cloud model but it overflows a
    locally-served model. This keeps just the fields needed to summarize/triage
    the queue, so the sovereign Qwen agent can reason over the WHOLE queue (all
    rows) inside its context window. Detail is one follow-up question away.
    """
    # Locally-served models can have an 8 k context (the gpu-node-1 Qwen does), so
    # this stays MINIMAL — just enough to triage: the name alone distinguishes a
    # real person ("Glen Porter") from import junk ("Voip4", "WaterEmerg"). Drop
    # rationale (boilerplate, repeated 50×) and all heavy payloads.
    proposals = result.get("proposals") or []
    compact: list[dict[str, Any]] = []
    for p in proposals:
        if not isinstance(p, dict):
            continue
        compact.append(
            {
                "id": str(p.get("proposal_id", ""))[-6:],
                "name": p.get("entity_display_name"),
                "kind": p.get("entity_kind"),
                "action": p.get("action_type"),
                "confidence": p.get("confidence"),
                "fields": p.get("fields_changed"),
                "dedup": p.get("is_dedup"),
            }
        )
    return {
        "total_estimate": result.get("total_estimate"),
        "returned": len(compact),
        "note": "compact triage view — payloads + rationale omitted; ask about a specific id for detail",
        "proposals": compact,
    }


# Keys that are purely human-facing — dropping them from the JSON schema shrinks
# the tool-definition footprint by ~half (load-bearing for small-context local
# models like the 8 k Qwen, and cheaper for every model). Structural keys
# (type/properties/required/enum/items/anyOf/$ref/$defs/...) are preserved.
_SCHEMA_NOISE = frozenset({"description", "title", "default", "examples"})


def _lean_schema(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _lean_schema(v) for k, v in node.items() if k not in _SCHEMA_NOISE}
    if isinstance(node, list):
        return [_lean_schema(item) for item in node]
    return node


def _to_openai_tool(tool: ToolDef) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": (tool.description or "")[:140],
            "parameters": _lean_schema(tool.input_model.model_json_schema()),
        },
    }


def parse_tool_arguments(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("tool arguments must be a JSON object")
    return parsed
