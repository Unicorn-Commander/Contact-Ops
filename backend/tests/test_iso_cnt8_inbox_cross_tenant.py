"""ISO-CNT-8: the inbox tools never see or decide another tenant's proposal.

A proposal (an ``action_event`` in status='proposed') is created in tenant B.
A caller with a real tenant-A context must:

  * list nothing (``list_pending_proposals`` is scoped to ``ctx.tenant_id``);
  * fail to approve or reject it by id (``get_proposal_for_decision`` re-checks
    ``ae.tenant_id`` and raises PROPOSAL_NOT_FOUND);
  * leave the proposal pending afterwards.

A positive control lists the same proposal as tenant B, proving the row exists
and is visible to its owner, so the empty tenant-A result is the tenant fence
(``ae.tenant_id = :caller_tenant`` in inbox_query / inbox_mutations) and not a
broken fixture.

Requires the testcontainers/CI Postgres (Docker); not runnable without it.
"""
# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.mcp.errors import ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import inbox
from contact_ops.schemas.inbox import (
    ApproveProposalInput,
    ListPendingProposalsInput,
    RejectProposalInput,
)

from .test_carddav_auth import _ensure_runtime_role

pytestmark = pytest.mark.asyncio


def _ctx(tenant_id: uuid.UUID, db) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id=str(uuid.uuid4()),
        actor_chain={"sub": "iso-cnt-8"},
        human_authority="iso-cnt-8",
        db=db,
        audit_db=db,
        request_id="iso-cnt-8",
        claims={"realm_access": {"roles": ["STAFF"]}, "scope": "proposal:read contactops:inbox.review"},
    )


async def _make_tenant(db: AsyncSession, label: str) -> uuid.UUID:
    tid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO tenants (id, slug, kind, display_name, owner_user_id, "
            "hipaa_mode, qdrant_namespace, garage_bucket_prefix) "
            "VALUES (CAST(:id AS uuid), :slug, 'brand', :name, CAST(:id AS uuid), "
            "false, :ns, :bkt)"
        ),
        {"id": str(tid), "slug": f"iso8-{label}-{tid.hex[:6]}", "name": label,
         "ns": f"iso8-{label}", "bkt": f"iso8-{label}"},
    )
    return tid


async def _make_person(db: AsyncSession, tenant_id: uuid.UUID) -> uuid.UUID:
    pid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO persons (id, display_name, kind, canonical_owner_tenant_id, created_at) "
            "VALUES (CAST(:id AS uuid), 'ISO8 Person', 'individual', CAST(:t AS uuid), now())"
        ),
        {"id": str(pid), "t": str(tenant_id)},
    )
    return pid


async def _make_proposal(db: AsyncSession, tenant_id: uuid.UUID, aggregate_id: uuid.UUID) -> uuid.UUID:
    eid = uuid.uuid4()
    payload_after = {"display_name": "Updated Name"}
    actor = {"sub": "enrichment", "agent_version": "test-1.0", "act": {"sub": "system"}}
    decision_payload = {
        "reversibility": "reversible",
        "tier_at_creation": 2,
        "auto_apply_eligible": False,
        "payload_after": payload_after,
        "payload_before": None,
    }
    raw = f"{eid}|enrichment|{tenant_id}|{aggregate_id}|enrichment.field_set"
    await db.execute(
        text(
            """
            INSERT INTO action_event (
                event_id, event_type, event_version, tenant_id, target_tenant_id,
                aggregate_type, aggregate_id, payload, actor, actor_type,
                confidence, evidence, rationale, status, content_hash, idempotency_key,
                decision_payload, reversibility_class, agent_version,
                trust_tier_at_creation, triggered_by
            ) VALUES (
                CAST(:event_id AS uuid), 'enrichment.field_set', 1,
                CAST(:tenant AS uuid), NULL,
                CAST('person' AS entity_kind), CAST(:agg AS uuid),
                CAST(:payload AS jsonb), CAST(:actor AS jsonb), 'agent'::actor_type,
                0.85, '{}'::jsonb, 'iso-cnt-8', CAST('proposed' AS event_status),
                :content_hash, :idempotency_key,
                CAST(:decision_payload AS jsonb), 'reversible', 'test-1.0', 2, 'iso-cnt-8'
            )
            """
        ),
        {
            "event_id": str(eid), "tenant": str(tenant_id), "agg": str(aggregate_id),
            "payload": json.dumps(payload_after), "actor": json.dumps(actor),
            "content_hash": hashlib.sha256(json.dumps(payload_after, sort_keys=True).encode()).digest(),
            "idempotency_key": hashlib.sha256(raw.encode()).hexdigest(),
            "decision_payload": json.dumps(decision_payload),
        },
    )
    return eid


async def _status(db: AsyncSession, eid: uuid.UUID) -> str:
    row = await db.execute(
        text("SELECT status FROM action_event WHERE event_id = CAST(:id AS uuid)"),
        {"id": str(eid)},
    )
    return row.scalar_one()


@pytest.fixture
async def fake_redis(monkeypatch: pytest.MonkeyPatch):
    import fakeredis.aioredis  # type: ignore[import-untyped]

    def _open() -> object:
        return fakeredis.aioredis.FakeRedis()

    monkeypatch.setattr(inbox, "_open_redis", _open)
    yield


async def test_inbox_cross_tenant_isolation(db_session: AsyncSession, fake_redis) -> None:  # noqa: F811
    tenant_a = await _make_tenant(db_session, "a")
    tenant_b = await _make_tenant(db_session, "b")
    person_b = await _make_person(db_session, tenant_b)
    proposal = await _make_proposal(db_session, tenant_b, person_b)
    await db_session.flush()

    # tenant A lists its inbox: tenant B's proposal is not there.
    listed = await inbox._handle_list_pending_proposals(
        _ctx(tenant_a, db_session), ListPendingProposalsInput(status="proposed", limit=50)
    )
    assert all(p.proposal_id != proposal for p in listed.proposals)

    # tenant A cannot approve tenant B's proposal by id.
    with pytest.raises(ToolError) as exc:
        await inbox._handle_approve_proposal(
            _ctx(tenant_a, db_session),
            ApproveProposalInput(proposal_id=proposal, tier_assigned=1),
        )
    assert exc.value.code == "PROPOSAL_NOT_FOUND"

    # tenant A cannot reject tenant B's proposal by id.
    with pytest.raises(ToolError) as exc:
        await inbox._handle_reject_proposal(
            _ctx(tenant_a, db_session),
            RejectProposalInput(proposal_id=proposal, mode="reject"),
        )
    assert exc.value.code == "PROPOSAL_NOT_FOUND"

    # The proposal is still pending in tenant B.
    assert await _status(db_session, proposal) == "proposed"

    # Positive control: tenant B sees exactly that proposal (non-vacuity).
    listed_b = await inbox._handle_list_pending_proposals(
        _ctx(tenant_b, db_session), ListPendingProposalsInput(status="proposed", limit=50)
    )
    assert any(p.proposal_id == proposal for p in listed_b.proposals)

async def test_inbox_cross_tenant_isolation_on_runtime_role(
    db_session: AsyncSession, postgres_container: str, fake_redis
) -> None:
    """CNT-ISO-FU-1d: the inbox fence on the runtime role, so RLS is exercised.

    The test above runs as the postgres superuser, where RLS is inert and
    only the tool's own ``ae.tenant_id`` filter fences. Here the session
    switches to the unprivileged ``contact_ops_runtime`` role (NOBYPASSRLS,
    the role the request path uses) with ``app.tenant_id`` set, so tenant B's
    proposal is hidden by RLS itself, and under tenant B's GUC the same
    session lists it (the door is not simply broken).
    """
    _ensure_runtime_role(postgres_container)
    tenant_a = await _make_tenant(db_session, "ra")
    tenant_b = await _make_tenant(db_session, "rb")
    person_b = await _make_person(db_session, tenant_b)
    proposal = await _make_proposal(db_session, tenant_b, person_b)
    await db_session.flush()

    conn = await db_session.connection()
    await conn.execute(text("SET LOCAL ROLE contact_ops_runtime"))
    # Prove the fence is real: the session really runs as the NOBYPASSRLS
    # runtime role (the cnt7 Round-3 assertion; a silent superuser fallback
    # would make every assertion below vacuous).
    cur_user = (await conn.execute(text("SELECT current_user"))).scalar_one()
    bypass = (
        await conn.execute(
            text("SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user")
        )
    ).scalar_one()
    assert cur_user == "contact_ops_runtime"
    assert bypass is False
    await conn.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_a)}
    )
    # RLS is genuinely filtering, not just the tool's own filter: the foreign
    # proposal is invisible to a raw SELECT under tenant A's GUC.
    visible = (
        await conn.execute(
            text("SELECT count(*) FROM action_event WHERE event_id = CAST(:e AS uuid)"),
            {"e": str(proposal)},
        )
    ).scalar_one()
    assert visible == 0

    # tenant A lists nothing and cannot approve: RLS hides the row before
    # the tool's own tenant filter even runs.
    listed = await inbox._handle_list_pending_proposals(
        _ctx(tenant_a, db_session), ListPendingProposalsInput(status="proposed", limit=50)
    )
    assert all(p.proposal_id != proposal for p in listed.proposals)

    with pytest.raises(ToolError) as exc:
        await inbox._handle_approve_proposal(
            _ctx(tenant_a, db_session),
            ApproveProposalInput(proposal_id=proposal, tier_assigned=1),
        )
    assert exc.value.code == "PROPOSAL_NOT_FOUND"

    # Positive control on the same runtime session: under tenant B's GUC the
    # proposal is listed, so the empty tenant-A answer is the fence.
    await conn.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_b)}
    )
    listed_b = await inbox._handle_list_pending_proposals(
        _ctx(tenant_b, db_session), ListPendingProposalsInput(status="proposed", limit=50)
    )
    assert any(p.proposal_id == proposal for p in listed_b.proposals)
