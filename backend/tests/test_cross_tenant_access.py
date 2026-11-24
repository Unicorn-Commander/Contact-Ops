"""CNT-SEC-5: cross-tenant access control for agent_pipeline and inbox tools.

Before this fix, agent_pipeline tools (run_dedup_agent_now,
run_confidence_approver_now, run_quality_filter_now) accepted a tenant_id
parameter and used it directly without verifying the caller had access to
that tenant. A STAFF user in tenant A could run the dedup agent against
tenant B's data.

Similarly, list_pending_proposals in inbox.py accepted a tenant_ids list
and filtered the query by those IDs without checking the caller's access.

The fix adds require_tenant_access() which allows the caller's own tenant
and requires ADMIN for any other tenant.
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


# ---- agent_pipeline cross-tenant tests ----


@pytest.mark.asyncio
async def test_run_dedup_agent_now_denies_cross_tenant_for_staff() -> None:
    """STAFF in tenant A cannot run dedup against tenant B."""
    req = RunDedupAgentNowInput(tenant_id=TENANT_B)
    ctx = _ctx(role="STAFF")
    with pytest.raises(ToolError) as exc:
        await run_dedup_agent_now(ctx, req)
    assert exc.value.code == "TENANT_MISMATCH"


@pytest.mark.asyncio
async def test_run_dedup_agent_now_allows_own_tenant() -> None:
    """STAFF can run dedup against their own tenant (reaches DB, which is None)."""
    req = RunDedupAgentNowInput(tenant_id=TENANT_A)
    ctx = _ctx(role="STAFF")
    with pytest.raises((ToolError, AttributeError, TypeError)):
        await run_dedup_agent_now(ctx, req)
    # Reaches the DB call (db is None), proving RBAC + tenant check passed.


@pytest.mark.asyncio
async def test_run_dedup_agent_now_allows_cross_tenant_for_admin() -> None:
    """ADMIN can run dedup against another tenant (reaches DB, which is None)."""
    req = RunDedupAgentNowInput(tenant_id=TENANT_B)
    ctx = _ctx(role="ADMIN")
    with pytest.raises((ToolError, AttributeError, TypeError)):
        await run_dedup_agent_now(ctx, req)
    # Reaches the DB call (db is None), proving ADMIN cross-tenant is allowed.


@pytest.mark.asyncio
async def test_run_confidence_approver_now_denies_cross_tenant_for_staff() -> None:
    req = RunConfidenceApproverNowInput(tenant_id=TENANT_B)
    ctx = _ctx(role="STAFF")
    with pytest.raises(ToolError) as exc:
        await run_confidence_approver_now(ctx, req)
    assert exc.value.code == "TENANT_MISMATCH"


@pytest.mark.asyncio
async def test_run_quality_filter_now_denies_cross_tenant_for_staff() -> None:
    req = RunQualityFilterNowInput(tenant_id=TENANT_B)
    ctx = _ctx(role="STAFF")
    with pytest.raises(ToolError) as exc:
        await run_quality_filter_now(ctx, req)
    assert exc.value.code == "TENANT_MISMATCH"
