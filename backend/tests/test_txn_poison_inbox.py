"""CO-TXN-3: advisory graph read failures preserve approvals and tell callers."""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.mcp.tools.inbox import _handle_approve_proposal, _handle_bulk_approve
from contact_ops.schemas.inbox import ApproveProposalInput, BulkApproveInput
from tests.test_inbox_integration import _make_proposal
from tests.txn_poison_helpers import committed_db as _committed_db
from tests.txn_poison_helpers import committed_db_template as _committed_db_template
from tests.txn_poison_helpers import context, fail_sql, read_scalar, seed_tenant

committed_db = _committed_db
committed_db_template = _committed_db_template
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("mode", ["single", "separate_audit", "bulk"])
async def test_graph_sql_failure_still_commits_approval(committed_db, monkeypatch, mode):
    db = committed_db
    tid = await seed_tenant(db)
    graph = AsyncMock()
    monkeypatch.setattr(
        "contact_ops.agents.graph_sync.falkordb_client.FalkorDBGraphClient", lambda: graph
    )
    people = [uuid.uuid4() for _ in range(2 if mode == "bulk" else 1)]
    proposals = [
        await _make_proposal(
            db,
            tenant_id=tid,
            aggregate_id=pid,
            event_type="person.create",
            payload_after={"display_name": "Fictional Approved Person"},
        )
        for pid in people
    ]
    await db.commit()
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        ctx = context(db, tid, audit if mode == "separate_audit" else db)
        with fail_sql(db.bind, "SELECT address FROM emails WHERE person_id"):
            if mode == "bulk":
                result = await _handle_bulk_approve(
                    ctx, BulkApproveInput(proposal_ids=proposals, tier_assigned=1)
                )
            else:
                result = await _handle_approve_proposal(
                    ctx, ApproveProposalInput(proposal_id=proposals[0], tier_assigned=1)
                )
            # The MCP request lifecycle commits the app session after the handler.
            await db.commit()
        assert result.applied == len(people)
    for person, proposal in zip(people, proposals, strict=True):
        assert await read_scalar(db, "SELECT id FROM persons WHERE id=:p", p=person) == person
        assert (
            await read_scalar(db, "SELECT status FROM action_event WHERE event_id=:p", p=proposal)
            == "applied"
        )
    assert await read_scalar(
        db, "SELECT count(*) FROM inbox_decisions WHERE tenant_id=:t", t=tid
    ) == len(people)

    if mode == "bulk":
        assert result.graph_sync_failed == [proposals[0]]
        assert result.skipped == []
        graph.query.assert_awaited_once()
    else:
        assert result.graph_synced is False
        graph.query.assert_not_awaited()


@pytest.mark.parametrize("failure", ["constructor", "close"])
async def test_bulk_graph_lifecycle_failure_is_advisory(committed_db, monkeypatch, failure):
    db = committed_db
    tid = await seed_tenant(db)
    graph = AsyncMock()

    def client():
        if failure == "constructor":
            raise OSError("fictional graph setup failure")
        return graph

    if failure == "close":
        graph.close.side_effect = OSError("fictional graph close failure")
    monkeypatch.setattr("contact_ops.agents.graph_sync.falkordb_client.FalkorDBGraphClient", client)
    people = [uuid.uuid4(), uuid.uuid4()]
    proposals = [
        await _make_proposal(
            db,
            tenant_id=tid,
            aggregate_id=person,
            event_type="person.create",
            payload_after={"display_name": "Fictional Approved Person"},
        )
        for person in people
    ]
    await db.commit()
    result = await _handle_bulk_approve(
        context(db, tid), BulkApproveInput(proposal_ids=proposals, tier_assigned=1)
    )
    await db.commit()
    assert result.applied == 2
    assert result.skipped == []
    assert result.graph_sync_failed == proposals
    for person, proposal in zip(people, proposals, strict=True):
        assert await read_scalar(db, "SELECT id FROM persons WHERE id=:p", p=person) == person
        assert (
            await read_scalar(db, "SELECT status FROM action_event WHERE event_id=:p", p=proposal)
            == "applied"
        )
    assert (
        await read_scalar(db, "SELECT count(*) FROM inbox_decisions WHERE tenant_id=:t", t=tid) == 2
    )
