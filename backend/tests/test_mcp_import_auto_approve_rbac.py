"""CNT56-R3-2: the MCP import tools must gate auto_approve on proposal:auto-apply.

Before this fix the MCP propose_csv_records / propose_vcard_records tools only
checked STAFF + person:write + person:bulk and forwarded req.auto_approve
straight to the import service. A STAFF caller without proposal:auto-apply
could set auto_approve=true and bypass the Review Queue, auto-applying
high-confidence rows (exactly what the REST routes forbid).

The fix routes both MCP tools through the shared
mcp/rbac.require_import_role_and_scopes(ctx, auto_approve) helper, so the MCP
and REST paths enforce the identical gate. These tests verify:

  * auto_approve=true without proposal:auto-apply is rejected on BOTH MCP tools
    with INSUFFICIENT_SCOPE before any import work happens;
  * auto_approve=true WITH proposal:auto-apply passes the gate (the handler
    then reaches the import service, which needs a real DB -- here db is None
    so it raises, proving the RBAC gate did not fire);
  * auto_approve=false (the default) does not require proposal:auto-apply.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from contact_ops.mcp.errors import INSUFFICIENT_SCOPE, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools.import_csv import (
    ProposeCSVRecordsInput,
    propose_csv_records,
)
from contact_ops.mcp.tools.import_vcard import (
    ProposeVCardRecordsInput,
    propose_vcard_records,
)

TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

# Minimal recognisable Google-Contacts header so propose_csv_import gets past
# format detection and reaches the DB (ctx.db is None).
_CSV = "Given Name,Family Name,Email\nAlice,Smith,REMOVED\n"
_VCARD = "BEGIN:VCARD\nVERSION:3.0\nFN=Alice Smith\nEMAIL:REMOVED\nEND:VCARD\n"


def _ctx(scopes: str = "person:write person:bulk", role: str = "STAFF") -> MCPContext:
    return MCPContext(
        tenant_id=TENANT_ID,
        user_id="u1",
        actor_chain={"sub": "u1"},
        human_authority="u1",
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test",
        claims={
            "sub": "u1",
            "uc_uid": "u1",
            "tenant_id": str(TENANT_ID),
            "realm_access": {"roles": [role]},
            "scope": scopes,
        },
    )


# --- auto_approve=true without proposal:auto-apply is rejected ---


@pytest.mark.asyncio
async def test_mcp_csv_auto_approve_without_scope_rejected() -> None:
    ctx = _ctx(scopes="person:write person:bulk")
    with pytest.raises(ToolError) as exc:
        await propose_csv_records(
            ctx,
            ProposeCSVRecordsInput(csv_text=_CSV, auto_approve=True),
        )
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "proposal:auto-apply" in exc.value.message


@pytest.mark.asyncio
async def test_mcp_vcard_auto_approve_without_scope_rejected() -> None:
    ctx = _ctx(scopes="person:write person:bulk")
    with pytest.raises(ToolError) as exc:
        await propose_vcard_records(
            ctx,
            ProposeVCardRecordsInput(vcard_text=_VCARD, auto_approve=True),
        )
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "proposal:auto-apply" in exc.value.message


# --- auto_approve=true WITH proposal:auto-apply passes the gate ---


@pytest.mark.asyncio
async def test_mcp_csv_auto_approve_with_scope_passes_rbac() -> None:
    ctx = _ctx(scopes="person:write person:bulk proposal:auto-apply")
    # Gate passes; the import service then touches ctx.db (None) and raises,
    # proving the RBAC gate did NOT fire.
    with pytest.raises((AttributeError, TypeError)):
        await propose_csv_records(
            ctx,
            ProposeCSVRecordsInput(csv_text=_CSV, auto_approve=True),
        )


@pytest.mark.asyncio
async def test_mcp_vcard_auto_approve_with_scope_passes_rbac() -> None:
    ctx = _ctx(scopes="person:write person:bulk proposal:auto-apply")
    with pytest.raises((AttributeError, TypeError)):
        await propose_vcard_records(
            ctx,
            ProposeVCardRecordsInput(vcard_text=_VCARD, auto_approve=True),
        )


# --- auto_approve=false does not require proposal:auto-apply ---


@pytest.mark.asyncio
async def test_mcp_csv_no_auto_approve_needs_no_extra_scope() -> None:
    # A STAFF with only the base scopes can run a plain (non-auto-approving)
    # import; the gate must not demand proposal:auto-apply.
    ctx = _ctx(scopes="person:write person:bulk")
    with pytest.raises((AttributeError, TypeError)):
        await propose_csv_records(
            ctx,
            ProposeCSVRecordsInput(csv_text=_CSV, auto_approve=False),
        )


@pytest.mark.asyncio
async def test_mcp_csv_auto_approve_requires_staff_role() -> None:
    # A CLIENT with every scope still cannot auto-approve: the STAFF role
    # floor is checked before the scope gate.
    ctx = _ctx(scopes="person:write person:bulk proposal:auto-apply", role="CLIENT")
    with pytest.raises(ToolError) as exc:
        await propose_csv_records(
            ctx,
            ProposeCSVRecordsInput(csv_text=_CSV, auto_approve=True),
        )
    assert exc.value.code == "INSUFFICIENT_ROLE"
