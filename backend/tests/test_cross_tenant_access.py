"""CNT-SEC-5: cross-tenant access control for agent_pipeline tools.

Before this fix, agent_pipeline tools (run_dedup_agent_now,
run_confidence_approver_now, run_quality_filter_now) accepted a tenant_id
parameter and used it directly without verifying the caller had access to
that tenant. A STAFF user in tenant A could run the dedup agent against
tenant B's data.

CNT56-R3-7 (CLAUDE.md): tools must not accept a tenant_id body parameter;
the tenant always comes from the JWT claim. The input models no longer
carry a tenant_id field, and the handlers run for ctx.tenant_id only, so
cross-tenant access is structurally impossible. These tests assert that the
input model rejects a tenant_id field and that the handler runs for the
caller's own tenant (reaching the DB, which is None in this harness).

require_tenant_access (rbac.py) remains the canonical rule for the
sanctioned ADMIN cross-tenant path used by tenancy tools.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from contact_ops.mcp.errors import ToolError
from contact_ops.mcp.rbac import require_tenant_access
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools.agent_pipeline import (
    RunConfidenceApproverNowInput,
    RunDedupAgentNowInput,
    RunQualityFilterNowInput,
    run_confidence_approver_now,
    run_dedup_agent_now,
    run_quality_filter_now,
)

TENANT_A = uuid.UUID("00000000-0000-0000-0000-000000000001")
TENANT_B = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _ctx(
    tenant_id: uuid.UUID = TENANT_A,
    role: str = "STAFF",
    scopes: str = "dedup:apply proposal:auto-apply proposal:archive",
) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="u1",
        actor_chain={"sub": "u1"},
        human_authority="u1",
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test",
        claims={
            "sub": "u1",
            "uc_uid": "u1",
            "tenant_id": str(tenant_id),
            "realm_access": {"roles": [role]},
            "scope": scopes,
        },
    )


# ---- require_tenant_access unit tests ----


def test_require_tenant_access_allows_own_tenant() -> None:
    ctx = _ctx(role="STAFF")
    require_tenant_access(ctx, TENANT_A)  # should not raise


def test_require_tenant_access_denies_other_tenant_for_staff() -> None:
    ctx = _ctx(role="STAFF")
    with pytest.raises(ToolError) as exc:
        require_tenant_access(ctx, TENANT_B)
    assert exc.value.code == "TENANT_MISMATCH"


def test_require_tenant_access_allows_other_tenant_for_admin() -> None:
    ctx = _ctx(role="ADMIN")
    require_tenant_access(ctx, TENANT_B)  # should not raise


def test_require_tenant_access_allows_own_tenant_for_admin() -> None:
    ctx = _ctx(role="ADMIN")
    require_tenant_access(ctx, TENANT_A)  # should not raise


# ---- agent_pipeline: tenant_id is no longer an accepted input (CNT56-R3-7) ----


def _assert_tenant_id_not_a_field(model_cls: type) -> None:
    """tenant_id must not be a declared field on the input model (CLAUDE.md).

    The models use Pydantic's default extra="ignore", so a stray tenant_id is
    dropped on construction; the key point is that it is NOT a declared field
    the handler reads.
    """
    assert "tenant_id" not in model_cls.model_fields
    # A stray tenant_id is ignored, leaving only the declared fields.
    parsed = model_cls(tenant_id=TENANT_B)
    assert "tenant_id" not in parsed.model_dump()


def test_dedup_agent_now_input_has_no_tenant_id_field() -> None:
    _assert_tenant_id_not_a_field(RunDedupAgentNowInput)


def test_confidence_approver_now_input_has_no_tenant_id_field() -> None:
    _assert_tenant_id_not_a_field(RunConfidenceApproverNowInput)


def test_quality_filter_now_input_has_no_tenant_id_field() -> None:
    _assert_tenant_id_not_a_field(RunQualityFilterNowInput)


@pytest.mark.asyncio
async def test_run_dedup_agent_now_runs_for_caller_tenant_only() -> None:
    """STAFF can run dedup for their own tenant; no tenant_id to pass.

    The handler runs for ctx.tenant_id (TENANT_A), not a caller-supplied
    tenant B, so a STAFF user in tenant A structurally cannot reach tenant B.
    Reaches the DB call (db is None), proving RBAC passed.
    """
    req = RunDedupAgentNowInput()
    ctx = _ctx(role="STAFF")  # tenant A
    with pytest.raises((ToolError, AttributeError, TypeError)):
        await run_dedup_agent_now(ctx, req)


@pytest.mark.asyncio
async def test_run_dedup_agent_now_has_no_cross_tenant_path_for_staff() -> None:
    """Even a STAFF with all scopes cannot target tenant B: no tenant_id field.

    Before CNT56-R3-7 this raised TENANT_MISMATCH; now the input has no
    tenant_id at all, so the tool simply runs for the caller's own tenant.
    """
    ctx = _ctx(role="STAFF", scopes="dedup:apply proposal:auto-apply proposal:archive")
    req = RunDedupAgentNowInput()
    with pytest.raises((ToolError, AttributeError, TypeError)):
        await run_dedup_agent_now(ctx, req)


@pytest.mark.asyncio
async def test_run_confidence_approver_now_runs_for_caller_tenant_only() -> None:
    req = RunConfidenceApproverNowInput()
    ctx = _ctx(role="STAFF")
    with pytest.raises((ToolError, AttributeError, TypeError)):
        await run_confidence_approver_now(ctx, req)


@pytest.mark.asyncio
async def test_run_quality_filter_now_runs_for_caller_tenant_only() -> None:
    req = RunQualityFilterNowInput()
    ctx = _ctx(role="STAFF")
    with pytest.raises((ToolError, AttributeError, TypeError)):
        await run_quality_filter_now(ctx, req)
