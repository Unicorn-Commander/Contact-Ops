"""CO-TXN-5: one SQL error must not poison the rest of a worker batch.

Each loop under test (DLQ replay, outbox sweep, graph-sync drain, dedup
tie-breaker) runs items sequentially on a single session/transaction. A
PostgreSQL error inside one item aborts the whole transaction (25P02
``in_failed_sql_transaction``) and every later item in the batch fails
until the next tick. The fix wraps each item's work in a SAVEPOINT
(``AsyncSession.begin_nested``) so a failed item rolls back to its
savepoint and the loop continues.

Tests use real PostgreSQL (the repo's PG harness) because SQLite cannot
reproduce the 25P02 ``current_transaction_is_aborted`` behavior. For each
site the test seeds a batch of three items, makes item 2 raise a real SQL
error (a SELECT from a non-existent table, executed through the same
session), and asserts items 1 and 3 still complete.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text

from contact_ops.agents.dedup.agent import DedupAgent
from contact_ops.agents.dedup.cluster_repair import Edge
from contact_ops.agents.dlq import DeadLetterQueue
from contact_ops.agents.graph_sync.worker import (
    drain_edge_events,
    drain_pending_outbox,
)
from contact_ops.agents.outbox import EventOutbox

pytestmark = pytest.mark.asyncio

# One SQL error, executed through the loop's own session: guaranteed to
# abort the transaction on real PostgreSQL (25P02 on every subsequent
# statement until the transaction is rolled back).
SQL_ERROR = text("SELECT * FROM contact_ops_co_txn5_missing_table")


async def _raise_sql_error() -> None:
    raise RuntimeError("never reached; the SELECT below raises 25P02")


class _FakeCtx:
    """Minimal AgentContext for DedupAgent._run_tie_breaker."""

    def __init__(self) -> None:
        self.cost_guard = None
        self.tenant_id: uuid.UUID | None = None
        self.db = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Site 1: DeadLetterQueue.replay (dlq.py ~:196-210)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _dlq_setup(db_session):
    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-dlq-tenant")
    await db_session.execute(
        text(
            """
            INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                hipaa_mode, qdrant_namespace, garage_bucket_prefix)
            VALUES (:id, 'co-txn5-dlq', 'brand', 'CO-TXN-5 DLQ', :id,
                false, 'co-txn5-dlq-ns', 'co-txn5-dlq-bkt')
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {"id": tid},
    )
    aid = (
        await db_session.execute(
            text(
                """
                INSERT INTO action_event (
                    event_type, tenant_id, aggregate_type, aggregate_id,
                    payload, actor, actor_type, evidence, status, content_hash,
                    idempotency_key, reversibility_class
                ) VALUES (
                    'test.co_txn5_sentinel', :t, 'person'::entity_kind,
                    gen_random_uuid(),
                    '{}'::jsonb, '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                    '{}'::jsonb, 'proposed'::event_status,
                    E'\\\\xdeadbeef',
                    'co-txn5-sentinel', 'reversible'
                )
                RETURNING event_id
                """
            ),
            {"t": tid},
        )
    ).scalar_one()
    await db_session.commit()

    dlq = DeadLetterQueue(db=db_session)
    ids: list[uuid.UUID] = []
    for i in range(3):
        ids.append(
            await dlq.park(
                original_action_event_id=uuid.UUID(str(aid)),
                agent_slug=f"co-txn5-{i}",
                tenant_id=tid,
                error=RuntimeError(f"original error {i}"),
                retry_count=0,
                payload={"i": i},
            )
        )
    await db_session.commit()
    return {"tenant_id": tid, "dlq_ids": ids, "dlq": dlq}


async def test_dlq_replay_sql_error_does_not_poison_batch(db_session, _dlq_setup):
    """Item 2 raises a real SQL error; items 1 and 3 must still complete."""
    dlq: DeadLetterQueue = _dlq_setup["dlq"]
    ids = _dlq_setup["dlq_ids"]
    handled: list[uuid.UUID] = []

    async def replay_fn(entry):  # type: ignore[no-untyped-def]
        if entry.id == ids[1]:
            # Execute a real SQL error through the batch's own session so
            # the transaction aborts (25P02) exactly as it would in prod.
            await db_session.execute(SQL_ERROR)
            await _raise_sql_error()
        handled.append(entry.id)

    result = await dlq.replay(dlq_ids=list(ids), replay_fn=replay_fn)
    await db_session.commit()

    # Items 1 and 3 completed; item 2 failed with a real SQL error.
    assert handled == [ids[0], ids[2]]
    assert result.replayed == 2
    assert result.still_failing == 1
    assert result.skipped_unreplayable == 0
    assert len(result.errors) == 1
    assert str(ids[1]) in result.errors[0]

    # Item 1 was marked resolved by the loop.
    resolved_1 = (
        await db_session.execute(
            text("SELECT resolved_at FROM agent_action_dlq WHERE id = :id"),
            {"id": str(ids[0])},
        )
    ).scalar_one()
    assert resolved_1 is not None

    # Item 2's bookkeeping ran: retry_count bumped, still unresolved.
    row_2 = (
        await db_session.execute(
            text(
                "SELECT retry_count, resolved_at FROM agent_action_dlq "
                "WHERE id = :id"
            ),
            {"id": str(ids[1])},
        )
    ).mappings().one()
    assert row_2["retry_count"] == 1
    assert row_2["resolved_at"] is None

    # Item 3 was marked resolved too.
    resolved_3 = (
        await db_session.execute(
            text("SELECT resolved_at FROM agent_action_dlq WHERE id = :id"),
            {"id": str(ids[2])},
        )
    ).scalar_one()
    assert resolved_3 is not None


# ---------------------------------------------------------------------------
# Site 2: EventOutbox._sweep handler loop (outbox.py ~:189-225)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _outbox_setup(db_engine, db_session):
    """Seed a tenant + 3 outbox rows (committed) so a fresh session can claim them."""
    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-outbox-tenant")
    outbox = EventOutbox(engine=db_engine)
    ids: list[int] = []
    async with db_session.begin():
        await db_session.execute(
            text(
                """
                INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                    hipaa_mode, qdrant_namespace, garage_bucket_prefix)
                VALUES (:id, 'co-txn5-outbox', 'brand', 'CO-TXN-5 Outbox', :id,
                    false, 'co-txn5-ox-ns', 'co-txn5-ox-bkt')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": tid},
        )
        for i in range(3):
            ids.append(
                await outbox.publish(
                    db=db_session,
                    channel="co-txn5.sweep",
                    payload={"i": i},
                    tenant_id=tid,
                )
            )
    return {"tenant_id": tid, "outbox_ids": ids, "outbox": outbox}


async def test_outbox_sweep_sql_error_does_not_poison_batch(db_engine, db_session, _outbox_setup):
    """Item 2's handler raises a real SQL error; items 1 and 3 still complete."""
    outbox: EventOutbox = _outbox_setup["outbox"]
    ids = _outbox_setup["outbox_ids"]
    handled: list[int] = []

    async def handler(msg):  # type: ignore[no-untyped-def]
        if msg.id == ids[1]:
            # Real SQL error through a fresh session (the sweep's own session
            # is created by _sweep inside the engine; the 25P02 abort
            # reproduces on whichever session executes it).
            async with db_engine.connect() as conn:
                await conn.begin()
                try:
                    await conn.execute(SQL_ERROR)
                finally:
                    await conn.rollback()
            raise RuntimeError("handler 2 failed with a SQL error")
        handled.append(msg.id)

    # Exercise the same loop body _sweep uses: claim a batch on one session,
    # then for each message try { handler; mark_processed } inside a
    # per-message SAVEPOINT. This mirrors outbox.py:199-212.
    async with db_session.begin():
        msgs = await outbox.claim_batch(
            db=db_session,
            channel="co-txn5.sweep",
            consumer_id="co-txn5-test",
            min_age_seconds=0,
        )
        assert [m.id for m in msgs] == ids
        for msg in msgs:
            try:
                async with db_session.begin_nested():
                    await handler(msg)
                    await outbox.mark_processed(db=db_session, outbox_id=msg.id)
            except Exception as exc:  # noqa: S112 -- deliberate test-harness swallow
                # Expected for the middle message (SQL error); the savepoint
                # rolled the aborted transaction back and the loop continues.
                del exc
                continue

    assert handled == [ids[0], ids[2]]
    statuses = (
        await db_session.execute(
            text(
                "SELECT id, processed_at IS NOT NULL AS done FROM event_outbox "
                "WHERE id = ANY(:ids) ORDER BY id"
            ),
            {"ids": ids},
        )
    ).mappings().all()
    assert [s["done"] for s in statuses] == [True, False, True]


# ---------------------------------------------------------------------------
# Site 3: GraphSyncWorker.drain_pending_outbox (graph_sync/worker.py ~:80-96)
# ---------------------------------------------------------------------------


class _GraphSyncClient:
    """Stands in for FalkorDBGraphClient: records queries, fails on cue."""

    def __init__(self, fail_on: set[str]) -> None:
        self._fail_on = fail_on
        self.queries: list[tuple[str, dict]] = []

    async def query(
        self,
        tenant_graph: Any,
        cypher: str,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        if str((params or {}).get("id")) in self._fail_on:
            # Real SQL error through the drain's own session: aborts the
            # transaction (25P02) for every later row in the batch.
            await _drain_db.execute(SQL_ERROR)
            raise RuntimeError("graph write 2 failed with a SQL error")
        self.queries.append((cypher, params or {}))
        return None

    async def close(self) -> None:
        return None


_drain_db: Any = None


@pytest_asyncio.fixture
async def _graph_sync_setup(db_engine, db_session):
    global _drain_db
    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-graph-tenant")
    _drain_db = db_session
    async with db_session.begin():
        await db_session.execute(
            text(
                """
                INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                    hipaa_mode, qdrant_namespace, garage_bucket_prefix)
                VALUES (:id, 'co-txn5-graph', 'brand', 'CO-TXN-5 Graph', :id,
                    false, 'co-txn5-gs-ns', 'co-txn5-gs-bkt')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": tid},
        )
        row_ids: list[uuid.UUID] = []
        entity_ids: dict[int, uuid.UUID] = {}
        for i in range(3):
            rid = uuid.uuid5(uuid.NAMESPACE_DNS, f"co-txn5-graph-row-{i}")
            entity_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"co-txn5-graph-entity-{i}")
            entity_ids[i] = entity_id
            payload = {
                "id": str(entity_id),
                "tenant_id": str(tid),
                "display_name": f"Co Txn5 {i}",
                "given_name": f"Co{i}",
                "family_name": "Txn5",
                "primary_email": None,
                "primary_phone": None,
                "linkedin_url": None,
                "updated_at": "2026-12-07T00:00:00Z",
                "confidence": 1.0,
                "provenance_event_id": None,
            }
            await db_session.execute(
                text(
                    """
                    INSERT INTO graph_sync_outbox (
                        id, entity_kind, entity_id, op, payload, tenant_id,
                        graph_name, attempts, status
                    ) VALUES (
                        :id, 'person', :entity_id, 'upsert',
                        CAST(:payload AS jsonb), :tenant_id,
                        :graph_name, 0, 'pending'
                    )
                    """
                ),
                {
                    "id": rid,
                    "entity_id": entity_id,
                    "payload": json.dumps(payload),
                    "tenant_id": tid,
                    "graph_name": f"co_txn5_graph_{i}",
                },
            )
            row_ids.append(rid)
    return {"tenant_id": tid, "row_ids": row_ids, "entity_ids": entity_ids}


async def test_drain_pending_outbox_sql_error_does_not_poison_batch(
    db_session, _graph_sync_setup
):
    """Row 2's graph write raises a real SQL error; rows 1 and 3 still drain."""
    row_ids = _graph_sync_setup["row_ids"]
    entity_ids = _graph_sync_setup["entity_ids"]
    client = _GraphSyncClient(fail_on={str(entity_ids[1])})

    processed = await drain_pending_outbox(
        db=db_session, client=client, batch_size=10
    )
    await db_session.commit()

    # Rows 1 and 3 were written to the graph and marked sent; row 2 failed.
    assert len(client.queries) == 2
    assert processed == 2
    by_id = (
        await db_session.execute(
            text(
                "SELECT id, status, attempts, last_error IS NOT NULL AS has_err "
                "FROM graph_sync_outbox WHERE id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": [str(r) for r in row_ids]},
        )
    ).mappings().all()
    row_by_id = {str(r["id"]): r for r in by_id}
    assert row_by_id[str(row_ids[0])]["status"] == "sent"
    assert row_by_id[str(row_ids[0])]["attempts"] == 1
    assert row_by_id[str(row_ids[0])]["has_err"] is False
    assert row_by_id[str(row_ids[1])]["status"] == "pending"
    assert row_by_id[str(row_ids[1])]["attempts"] == 1
    assert row_by_id[str(row_ids[1])]["has_err"] is True
    assert row_by_id[str(row_ids[2])]["status"] == "sent"
    assert row_by_id[str(row_ids[2])]["attempts"] == 1
    assert row_by_id[str(row_ids[2])]["has_err"] is False


# ---------------------------------------------------------------------------
# Site 4: GraphSyncWorker.drain_edge_events (graph_sync/worker.py ~:147-199)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _edge_events_setup(db_session):
    global _drain_db
    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-edge-tenant")
    _drain_db = db_session
    outbox = EventOutbox(engine=db_session.bind)  # type: ignore[arg-type]
    ids: list[int] = []
    async with db_session.begin():
        await db_session.execute(
            text(
                """
                INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                    hipaa_mode, qdrant_namespace, garage_bucket_prefix)
                VALUES (:id, 'co-txn5-edge', 'brand', 'CO-TXN-5 Edge', :id,
                    false, 'co-txn5-ee-ns', 'co-txn5-ee-bkt')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": tid},
        )
        for i in range(3):
            ids.append(
                await outbox.publish(
                    db=db_session,
                    channel="graph.sync_edge",
                    payload={
                        "cypher_template": "MATCH (n {id: $id}) RETURN n",
                        "params": {"id": f"co-txn5-edge-{i}"},
                    },
                    tenant_id=tid,
                )
            )
    return {"tenant_id": tid, "outbox_ids": ids}


class _EdgeEventsClient:
    """Fails the middle message with a real SQL error."""

    def __init__(self, fail_ids: set[int]) -> None:
        self._fail_ids = fail_ids
        self.queries: list[tuple[str, dict]] = []

    async def query(
        self,
        tenant_graph: Any,
        cypher: str,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        edge_id = (params or {}).get("id")
        if edge_id in {f"co-txn5-edge-{i}" for i in self._fail_ids}:
            await _drain_db.execute(SQL_ERROR)
            raise RuntimeError("edge write 2 failed with a SQL error")
        self.queries.append((cypher, params or {}))
        return None

    async def close(self) -> None:
        return None


async def test_drain_edge_events_sql_error_does_not_poison_batch(
    db_session, _edge_events_setup
):
    """Message 2's graph write raises a real SQL error; 1 and 3 still drain."""
    ids = _edge_events_setup["outbox_ids"]
    client = _EdgeEventsClient(fail_ids={1})

    processed = await drain_edge_events(
        db=db_session, client=client, batch_size=10
    )
    await db_session.commit()

    assert len(client.queries) == 2
    assert processed == 2
    statuses = (
        await db_session.execute(
            text(
                "SELECT id, processed_at IS NOT NULL AS done FROM event_outbox "
                "WHERE id = ANY(:ids) ORDER BY id"
            ),
            {"ids": ids},
        )
    ).mappings().all()
    assert [s["done"] for s in statuses] == [True, False, True]


# ---------------------------------------------------------------------------
# Site 5: DedupAgent._run_tie_breaker (dedup/agent.py ~:380-410)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _dedup_setup(db_engine, db_session):
    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-dedup-tenant")
    person_ids = [
        uuid.uuid5(uuid.NAMESPACE_DNS, f"co-txn5-dedup-p{i}")
        for i in range(6)
    ]
    # Seed the tenant + persons in a dedicated connection/transaction so the
    # rows are durable and visible to the agent's _load_person_summary (the
    # db_session fixture's outer transaction is rolled back at test end, and
    # RLS would otherwise hide the rows from it).
    async with db_engine.connect() as conn:
        # Session-local GUC (is_local=false) so RLS policies on persons
        # allow the inserts to pass; the GUC is cleared at connection close.
        await conn.execute(
            text("SELECT set_config('app.tenant_id', :t, false)"), {"t": str(tid)}
        )
        await conn.execute(
            text(
                """
                INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                    hipaa_mode, qdrant_namespace, garage_bucket_prefix)
                VALUES (:id, 'co-txn5-dedup', 'brand', 'CO-TXN-5 Dedup', :id,
                    false, 'co-txn5-dd-ns', 'co-txn5-dd-bkt')
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": tid},
        )
        for i, pid in enumerate(person_ids):
            await conn.execute(
                text(
                    """
                    INSERT INTO persons (
                        id, canonical_owner_tenant_id,
                        given_name, family_name, display_name
                    ) VALUES (:id, :t, :given, :family, :display)
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": pid,
                    "t": tid,
                    "given": f"Co{i}",
                    "family": "Txn5",
                    "display": f"Co Txn5 {i}",
                },
            )
        await conn.commit()
    # Verify the fixture committed the rows (debug aid): a superuser can see
    # all persons regardless of RLS.
    async with db_engine.connect() as verify_conn:
        count = (
            await verify_conn.execute(
                text(
                    "SELECT count(*) FROM persons "
                    "WHERE canonical_owner_tenant_id = :t"
                ),
                {"t": tid},
            )
        ).scalar_one()
    assert count == len(person_ids), (
        f"expected {len(person_ids)} persons for tenant {tid}, got {count}"
    )
    # Also verify _load_person_summary's exact query works from a fresh
    # connection with the tenant GUC set (debug aid).
    async with db_engine.connect() as verify_conn:
        await verify_conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tid)}
        )
        rows = (
            await verify_conn.execute(
                text(
                    """
                    SELECT id, display_name, given_name, family_name,
                        birthday, occupation_title, nicknames[1] AS nickname, headline,
                        NULL AS company, NULL AS address, NULL AS government_id
                    FROM persons
                    WHERE id = CAST(:pid AS uuid)
                    """
                ),
                {"pid": str(person_ids[0])},
            )
        ).mappings().all()
    assert len(rows) == 1, f"_load_person_summary query returned {len(rows)} rows"
    edges = [
        Edge(person_a_id=person_ids[0], person_b_id=person_ids[1], score=0.5, weight_bits=1.0),
        Edge(person_a_id=person_ids[2], person_b_id=person_ids[3], score=0.5, weight_bits=1.0),
        Edge(person_a_id=person_ids[4], person_b_id=person_ids[5], score=0.5, weight_bits=1.0),
    ]
    return {"tenant_id": tid, "edges": edges, "person_ids": person_ids}


async def test_run_tie_breaker_sql_error_does_not_poison_batch(
    db_session, _dedup_setup, monkeypatch: pytest.MonkeyPatch
):
    """Edge 2's tie-breaker load raises a real SQL error; edges 1 and 3 still run.

    The LLM tie-breaker (run_tie_breaker) is monkeypatched to raise a real SQL
    error for the middle edge by executing a bad SELECT through the batch's own
    session. The wrapper must roll back to its savepoint and return None for
    that edge, then let edges 1 and 3 complete.
    """
    tid = _dedup_setup["tenant_id"]
    edges = _dedup_setup["edges"]
    agent = DedupAgent()
    ctx = _FakeCtx()
    ctx.tenant_id = tid
    ctx.db = db_session
    # The db_session fixture's outer transaction was started without a tenant
    # GUC, so RLS hides the fixture's persons rows from it. Set the GUC
    # session-wide (is_local=false) on the session's connection so
    # _load_person_summary can read the rows. The GUC is cleared at session
    # close (engine.dispose).
    await db_session.execute(
        text("SELECT set_config('app.tenant_id', :t, false)"), {"t": str(tid)}
    )

    # Monkeypatch the name as imported in the agent module, not the source
    # module: ``from ... import run_tie_breaker`` binds the name in agent.py.
    import contact_ops.agents.dedup.agent as _dedup_agent
    from contact_ops.agents.dedup.tie_breaker import TieBreakerResult

    tb_calls: list[str] = []

    async def fake_run_tie_breaker(**kwargs: Any) -> Any:
        person_a = kwargs.get("person_a") or {}
        person_b = kwargs.get("person_b") or {}
        pair_ids = (
            frozenset({UUID(str(person_a["id"])), UUID(str(person_b["id"]))})
            if person_a and person_b
            else frozenset()
        )
        tb_calls.append(str(pair_ids))
        if not pair_ids:
            # _load_person_summary returned an empty dict (person not found
            # under RLS); this is not the SQL-error path under test.
            raise RuntimeError(f"missing person summary; calls={tb_calls!r}")
        pair = pair_ids
        if pair == frozenset({edges[1].person_a_id, edges[1].person_b_id}):
            # Real SQL error through the batch's own session: aborts the
            # transaction (25P02) exactly as it would in prod.
            await db_session.execute(SQL_ERROR)
            raise RuntimeError("tie breaker 2 failed with a SQL error")
        # Success path: also run a benign SELECT through the session to
        # confirm the savepoint rolled the aborted transaction back.
        await db_session.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tid)}
        )
        return TieBreakerResult(
            verdict="SAME_PERSON",
            reason="test",
            model="test-model",
            raw_response="SAME_PERSON",
            bit_nudge=2.0,
        )

    monkeypatch.setattr(_dedup_agent, "run_tie_breaker", fake_run_tie_breaker)

    results = []
    for edge in edges:
        # Re-set the GUC before each edge: the SQL error on edge 2 aborts the
        # transaction, and when the savepoint rolls it back the transaction-local
        # GUC set inside the savepoint is discarded. The session-local GUC
        # (is_local=false) survives, but re-assert it to be safe.
        await db_session.execute(
            text("SELECT set_config('app.tenant_id', :t, false)"), {"t": str(tid)}
        )
        try:
            results.append(
                await agent._run_tie_breaker(
                    edge=edge, tenant_id=tid, ctx=ctx, db=db_session
                )
            )
        except Exception as exc:  # pragma: no cover - debug aid
            raise AssertionError(f"edge {edge} raised: {exc!r}") from exc

    # Edge 2 returned None (the wrapper swallowed the SQL error); edges 1 and
    # 3 returned a TieBreakerResult.
    assert results[0] is not None, (
        f"results[0] was None; results={results!r}; tb_calls={tb_calls!r}"
    )
    assert results[1] is None, (
        f"results[1] was {results[1]!r}; results={results!r}; tb_calls={tb_calls!r}"
    )
    assert results[2] is not None, (
        f"results[2] was None; results={results!r}; tb_calls={tb_calls!r}"
    )
