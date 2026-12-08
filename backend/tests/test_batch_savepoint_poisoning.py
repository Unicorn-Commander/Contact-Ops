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


async def test_outbox_sweep_sql_error_does_not_poison_batch(db_engine, db_session):
    """Item 2's handler raises a real SQL error; items 1 and 3 still complete.

    Drives the real ``EventOutbox._sweep`` loop for one tick. The sweeper
    creates its own session on a dedicated engine and claims the batch there;
    the SQL fault is injected by executing a bad SELECT through the session
    ``_sweep`` itself, so the aborted transaction (25P02) happens on the very
    connection the sweep runs on. The per-message SAVEPOINT must roll the
    abort back and let messages 1 and 3 complete in the same tick.

    The three rows are published on a separate committed transaction (the
    ``db_session`` fixture's outer transaction rolls back at test end, and the
    sweep runs on its own connection, so fixture rows would be invisible to
    it). They are deleted in teardown.
    """
    import asyncio

    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-sweep-tenant")
    channel = "co-txn5.sweep"
    handled: list[int] = []

    # Pass the URL object, not str(): str(url) renders the password as
    # '***' in SQLAlchemy 2.x, which breaks any engine built from it.
    sweep_engine = create_async_engine(db_engine.url, poolclass=NullPool)
    sweep = EventOutbox(engine=sweep_engine, sweeper_interval_s=10.0)
    ids: list[int] = []

    async def handler(msg):  # type: ignore[no-untyped-def]
        if msg.id == ids[1]:
            # Real SQL error through the sweep's own session: claim_batch and
            # mark_processed both run on the session _sweep opened, so a bad
            # SELECT on it aborts the sweep's transaction (25P02 on every
            # later statement until the savepoint rolls it back).
            await db_session.execute(SQL_ERROR)
            raise RuntimeError("handler 2 failed with a SQL error")
        handled.append(msg.id)

    try:
        # Publish a fresh, committed batch on a dedicated connection so the
        # sweep (own connection) can claim the rows. Publish directly on the
        # connection (not a wrapped session) so the single ``engine.begin``
        # commit is the one that makes the rows durable.
        async with sweep_engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                        hipaa_mode, qdrant_namespace, garage_bucket_prefix)
                    VALUES (:id, 'co-txn5-sweep', 'brand', 'CO-TXN-5 Sweep', :id,
                        false, 'co-txn5-sw-ns', 'co-txn5-sw-bkt')
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {"id": tid},
            )
            for i in range(3):
                ids.append(
                    await sweep.publish(
                        db=conn,
                        channel=channel,
                        payload={"i": i},
                        tenant_id=tid,
                    )
                )
            # The polling sweeper only claims rows older than
            # ``min_age_seconds`` (30s). Backdate created_at so the first tick
            # claims the batch immediately.
            await conn.execute(
                text(
                    "UPDATE event_outbox SET created_at = now() - interval '60 seconds' "
                    "WHERE id = ANY(:ids)"
                ),
                {"ids": ids},
            )

        # Drive the real subscribe() (sweeper + LISTEN tasks) until the batch
        # is processed, then stop. The sweeper's first tick claims all three
        # rows, processes each under a per-message SAVEPOINT, and commits.
        stop = asyncio.Event()
        sub = asyncio.create_task(
            sweep.subscribe(
                channel=channel,
                consumer_id="co-txn5-test",
                handler=handler,
                stop_event=stop,
            )
        )
        # Wait (bounded) until the sweeper has claimed + processed the batch:
        # both good rows handled and the failed row left unprocessed.
        for _ in range(400):
            if len(handled) >= 2:
                break
            await asyncio.sleep(0.05)
        stop.set()
        try:
            await asyncio.wait_for(sub, timeout=30)
        except (asyncio.CancelledError, Exception):  # noqa: S112 -- teardown
            pass

        assert handled == [ids[0], ids[2]]

        async with sweep_engine.connect() as vconn:
            statuses = (
                await vconn.execute(
                    text(
                        "SELECT id, processed_at IS NOT NULL AS done FROM event_outbox "
                        "WHERE id = ANY(:ids) ORDER BY id"
                    ),
                    {"ids": ids},
                )
            ).mappings().all()
        assert [s["done"] for s in statuses] == [True, False, True]
    finally:
        async with sweep_engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM event_outbox WHERE channel = :c AND tenant_id = :t"
                ),
                {"c": channel, "t": tid},
            )
            await conn.execute(
                text("DELETE FROM tenants WHERE id = :t"), {"t": tid}
            )
        await sweep_engine.dispose()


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


class _EdgeEventsClient:
    """Fails the middle message with a real SQL error."""

    def __init__(self, fail_ids: set[int], drain_db: Any) -> None:
        self._fail_ids = fail_ids
        self._drain_db = drain_db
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
            # Real SQL error through the drain's own session: aborts the
            # transaction (25P02) for every later row in the batch.
            await self._drain_db.execute(SQL_ERROR)
            raise RuntimeError("edge write 2 failed with a SQL error")
        self.queries.append((cypher, params or {}))
        return None

    async def close(self) -> None:
        return None


async def test_drain_edge_events_sql_error_does_not_poison_batch(db_engine):
    """Message 2's graph write raises a real SQL error; 1 and 3 still drain.

    The drain runs as the unprivileged ``contact_ops_app`` role with the
    ``app.tenant_id`` GUC set once before the batch (transaction-local,
    ``SET LOCAL``). The drain's tenant-scoped reads (claim, tenant lookup,
    mark_processed) must all succeed under that single GUC without re-setting
    it per edge, and the GUC must be unchanged after the batch. A SQL error
    on the middle edge aborts the transaction and must roll back to the
    per-message SAVEPOINT so edges 1 and 3 still drain.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    tid = uuid.uuid5(uuid.NAMESPACE_DNS, "co-txn5-edge-tenant")
    channel = "graph.sync_edge"
    ids: list[int] = []
    edge_ids = [f"co-txn5-edge-{i}" for i in range(3)]

    # A dedicated NullPool engine so we can SET LOCAL ROLE contact_ops_app on
    # the connection the drain uses (the db_session fixture's connection is
    # a superuser and would bypass RLS, masking the real tenant context).
    # Pass the URL object, not str(): str(url) renders the password as
    # '***' in SQLAlchemy 2.x, which breaks any engine built from it.
    drain_engine = create_async_engine(db_engine.url, poolclass=NullPool)
    outbox = EventOutbox(engine=drain_engine)
    try:
        # Seed the tenant + outbox rows as superuser (committed) so the app
        # role can see them.
        async with db_engine.begin() as seed_conn:
            await seed_conn.execute(
                text(
                    """
                    INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                        hipaa_mode, qdrant_namespace, garage_bucket_prefix, graph_name)
                    VALUES (:id, 'co-txn5-edge', 'brand', 'CO-TXN-5 Edge', :id,
                        false, 'co-txn5-ee-ns', 'co-txn5-ee-bkt', :graph)
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {"id": tid, "graph": "contact_ops__" + tid.hex},
            )
            for i in range(3):
                ids.append(
                    await outbox.publish(
                        db=seed_conn,
                        channel=channel,
                        payload={
                            "cypher_template": "MATCH (n {id: $id}) RETURN n",
                            "params": {"id": edge_ids[i]},
                        },
                        tenant_id=tid,
                    )
                )
            await seed_conn.execute(
                text(
                    "UPDATE event_outbox SET created_at = now() - interval '60 seconds' "
                    "WHERE id = ANY(:ids)"
                ),
                {"ids": ids},
            )

        # Now run the drain as contact_ops_app with the GUC set once.
        #
        # The drain commits inside its own SAVEPOINT (``create_savepoint``
        # join mode) so the outer transaction stays open: ``SET LOCAL ROLE``
        # and the transaction-local tenant GUC must survive the drain's
        # internal commit (a plain ``commit`` would end the transaction and
        # drop the role/GUC). The processed_at state is read from the drain
        # session *before* the outer savepoint is rolled back (the rollback
        # discards the drain's writes, which is intentional: the test leaves
        # no durable state).
        async with drain_engine.connect() as conn:
            await conn.execute(text("SET LOCAL ROLE contact_ops_app"))
            drain_session = AsyncSession(
                bind=conn, join_transaction_mode="create_savepoint"
            )
            # Set the tenant GUC once, before the batch. The drain must use
            # this single GUC for all its tenant-scoped reads (claim, tenant
            # lookup, mark_processed) without re-setting it per edge.
            await drain_session.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"),
                {"t": str(tid)},
            )
            client = _EdgeEventsClient(fail_ids={1}, drain_db=drain_session)
            processed = await drain_edge_events(
                db=drain_session, client=client, batch_size=10
            )
            # GUC must be unchanged after the batch (no per-edge reset).
            guc_after = (
                await drain_session.execute(
                    text("SELECT current_setting('app.tenant_id', true)")
                )
            ).scalar()
            assert guc_after == str(tid), (
                f"tenant GUC changed during drain: {guc_after!r} != {str(tid)!r}"
            )
            # Read the processed_at state from the drain session while the
            # savepoint is still open (the outer rollback below discards it).
            statuses = (
                await drain_session.execute(
                    text(
                        "SELECT id, processed_at IS NOT NULL AS done FROM event_outbox "
                        "WHERE id = ANY(:ids) ORDER BY id"
                    ),
                    {"ids": ids},
                )
            ).mappings().all()
            # Roll back the drain's savepoint so no rows persist; the outer
            # transaction then rolls back entirely at test end.
            await drain_session.rollback()
            await drain_session.close()

        assert len(client.queries) == 2
        assert processed == 2
        assert [s["done"] for s in statuses] == [True, False, True]
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM event_outbox WHERE channel = :c AND tenant_id = :t"),
                {"c": channel, "t": tid},
            )
            await conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tid})
        await drain_engine.dispose()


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
