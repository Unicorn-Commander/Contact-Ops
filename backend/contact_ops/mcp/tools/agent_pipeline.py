from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from pydantic import BaseModel

from contact_ops.mcp.rbac import require_role, require_scopes
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools.common import ToolOutput, register
from contact_ops.services.agents.confidence_approver import run_confidence_approver
from contact_ops.services.agents.dedup_agent import run_dedup_agent
from contact_ops.services.agents.quality_filter import run_quality_filter
from contact_ops.services.brigade_registration import registration_status


class RunDedupAgentNowInput(BaseModel):
    since: datetime | None = None


class AgentRunOutput(ToolOutput):
    result: dict[str, Any]


class RunConfidenceApproverNowInput(BaseModel):
    dry_run: bool = False


class RunQualityFilterNowInput(BaseModel):
    dry_run: bool = False


class GetBrigadeRegistrationStatusInput(BaseModel):
    pass


class GetBrigadeRegistrationStatusOutput(ToolOutput):
    # ERR-CNT-1: the raw Brigade body (last_response) and the last exception
    # text (last_error) were dropped from this model. They stay in the log only.
    # Callers get a fixed status word, the timestamps and the attempt count.
    status: str
    last_successful_registration_at: str | None
    last_attempt_at: str | None
    attempt_count: int


async def run_dedup_agent_now(ctx: MCPContext, req: RunDedupAgentNowInput) -> AgentRunOutput:
    # CNT56-R3-7: no tenant_id body parameter (CLAUDE.md: tenant comes from
    # the JWT claim); the agent runs for the caller's tenant only.
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("dedup:apply",))
    result = await run_dedup_agent(ctx.db, tenant_id=ctx.tenant_id, since=req.since)
    return AgentRunOutput(result=result)


async def run_confidence_approver_now(
    ctx: MCPContext,
    req: RunConfidenceApproverNowInput,
) -> AgentRunOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("proposal:auto-apply",))
    return AgentRunOutput(
        result=await run_confidence_approver(
            ctx.db, tenant_id=ctx.tenant_id, dry_run=req.dry_run
        )
    )


async def run_quality_filter_now(ctx: MCPContext, req: RunQualityFilterNowInput) -> AgentRunOutput:
    require_role(ctx, "STAFF")
    require_scopes(ctx, ("proposal:archive",))
    result = await run_quality_filter(ctx.db, tenant_id=ctx.tenant_id, dry_run=req.dry_run)
    return AgentRunOutput(result=result)


async def get_brigade_registration_status(
    ctx: MCPContext,
    _req: GetBrigadeRegistrationStatusInput,
) -> GetBrigadeRegistrationStatusOutput:
    require_role(ctx, "CLIENT")
    return GetBrigadeRegistrationStatusOutput(**registration_status())


for _name, _input, _output, _handler, _scopes, _read_only in [
    (
        "run_dedup_agent_now",
        RunDedupAgentNowInput,
        AgentRunOutput,
        run_dedup_agent_now,
        ("dedup:apply",),
        False,
    ),
    (
        "run_confidence_approver_now",
        RunConfidenceApproverNowInput,
        AgentRunOutput,
        run_confidence_approver_now,
        ("proposal:auto-apply",),
        False,
    ),
    (
        "run_quality_filter_now",
        RunQualityFilterNowInput,
        AgentRunOutput,
        run_quality_filter_now,
        ("proposal:archive",),
        False,
    ),
    (
        "get_brigade_registration_status",
        GetBrigadeRegistrationStatusInput,
        GetBrigadeRegistrationStatusOutput,
        get_brigade_registration_status,
        (),
        True,
    ),
]:
    register(
        name=_name,
        description=f"{_name.replace('_', ' ')}.",
        input_model=_input,
        output_model=cast(type[BaseModel], _output),
        handler=cast(Any, _handler),
        required_role="STAFF" if _scopes else "CLIENT",
        required_scopes=_scopes,
        annotations={
            "readOnlyHint": bool(_read_only),
            "destructiveHint": not _read_only,
            "idempotentHint": _read_only,
            "openWorldHint": False,
        },
        idempotency="none",
    )
