from __future__ import annotations

import hashlib
import json
import uuid

import pytest
from sqlalchemy import text

from contact_ops.services.agents.dedup_agent import run_dedup_agent

pytestmark = pytest.mark.asyncio


async def test_dedup_agent_merges_duplicate_person_create_proposals(db_session):
    tenant_id = uuid.uuid4()
    await _tenant(db_session, tenant_id)
    events = [
        await _proposal(
            db_session,
            tenant_id,
            {
                "display_name": "Aaron",
                "emails": [{"address": "REMOVED"}],
                "phones": [{"e164": "+15551231234"}],
            },
        ),
        await _proposal(
            db_session,
            tenant_id,
            {
                "display_name": "aaron",
                "emails": [{"address": "REMOVED"}],
                "phones": [{"e164": "+15551231234"}],
            },
        ),
        await _proposal(
            db_session,
            tenant_id,
            {
                "display_name": "Aaron",
                "emails": [{"address": "REMOVED"}],
                "phones": [{"e164": "+15551231234"}],
            },
        ),
        await _proposal(
            db_session,
            tenant_id,
            {"display_name": "Other", "emails": [{"address": "REMOVED"}]},
        ),
    ]

    result = await run_dedup_agent(db_session, tenant_id=tenant_id)

    assert result["clusters_merged"] == 1
    rows = (
        await db_session.execute(
            text(
                """
                SELECT event_id, status
                FROM action_event
                WHERE event_id = ANY(CAST(:ids AS uuid[]))
                """
            ),
            {"ids": [str(item) for item in events]},
        )
    ).mappings().all()
    statuses = {row["event_id"]: row["status"] for row in rows}
    assert list(statuses.values()).count("proposed") == 2
    assert list(statuses.values()).count("resolved") == 2


async def test_dedup_agent_per_tenant_advisory_lock_prevents_overlap(
    db_engine, db_session
):
    """A second concurrent run for the same tenant returns early instead of double-scoring.

    A transaction-scoped advisory lock (pg_try_advisory_xact_lock keyed by the
    tenant id) serializes dedup runs per tenant. While a first run holds the
    lock, a second run of the same tenant cannot acquire it and returns early
    with a 'already running' summary, emitting no proposals and never reaching
    the blocking pipeline. A run for a *different* tenant is unaffected: its
    derived key is distinct, so it acquires its own lock and proceeds normally.

    The race is forced deterministically with a separate connection standing in
    for the first, still-in-flight run: it takes the tenant's advisory lock in
    its own transaction and holds it while the agent runs on db_session. A
    transaction-scoped lock is per-connection, so the agent's
    pg_try_advisory_xact_lock returns false and it must skip. Without the lock
    check the agent would proceed into the blocking pipeline -- the assertions
    below fail.
    """
    from unittest.mock import MagicMock

    from contact_ops.agents.base import AgentContext, Visibility
    from contact_ops.agents.cost_guard import CostBudget, CostGuard
    from contact_ops.agents.dedup.agent import DedupAgent, _dedup_lock_key

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    await _tenant(db_session, tenant_a)
    await _tenant(db_session, tenant_b)
    await db_session.commit()

    # Distinct tenants map to distinct lock keys.
    assert _dedup_lock_key(tenant_a) != _dedup_lock_key(tenant_b)

    agent = DedupAgent()
    ctx = AgentContext(
        db=db_session,
        audit_db=db_session,
        tenant_id=tenant_a,
        visibility=Visibility.PRIVATE,
        triggered_by="manual",
        event_payload={},
        cost_guard=CostGuard(db=db_session, budget=CostBudget()),
        circuit_breaker=MagicMock(),
    )

    # A separate connection plays the first, still-in-flight run: it takes
    # tenant_a's advisory lock in its own transaction and keeps it held for the
    # duration of the second run below.
    holder = await db_engine.connect()
    await holder.begin()
    acquired = await holder.execute(
        text("SELECT pg_try_advisory_xact_lock(:k)"),
        {"k": _dedup_lock_key(tenant_a)},
    )
    assert acquired.scalar_one() is True

    try:
        result = await agent._run(ctx)
    finally:
        await holder.commit()
        await holder.close()

    assert result.proposals_emitted == 0
    assert "already" in (result.decision_summary or "").lower()


async def _tenant(db, tenant_id: uuid.UUID) -> None:
    await db.execute(
        text(
            """
            INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                qdrant_namespace, garage_bucket_prefix)
            VALUES (:id, :slug, 'brand', 'Tenant', :id, :slug, :slug)
            """
        ),
        {"id": tenant_id, "slug": f"t-{tenant_id.hex[:8]}"},
    )


async def _proposal(db, tenant_id: uuid.UUID, payload_after: dict) -> uuid.UUID:
    event_id = uuid.uuid4()
    aggregate_id = uuid.uuid4()
    payload = {"before": None, "after": payload_after}
    await db.execute(
        text(
            """
            INSERT INTO action_event (
                event_id, tenant_id, event_type, aggregate_type, aggregate_id,
                payload, actor, actor_type, confidence, status, content_hash,
                decision_payload, reversibility_class
            ) VALUES (
                :event_id, :tenant_id, 'person.create', 'person', :aggregate_id,
                CAST(:payload AS jsonb), '{"agent":"connector"}', 'agent', 0.9,
                'proposed', :hash, CAST(:decision_payload AS jsonb), 'reversible'
            )
            """
        ),
        {
            "event_id": event_id,
            "tenant_id": tenant_id,
            "aggregate_id": aggregate_id,
            "payload": json.dumps(payload),
            "hash": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest(),
            "decision_payload": json.dumps(
                {"payload_before": None, "payload_after": payload_after}
            ),
        },
    )
    return event_id
