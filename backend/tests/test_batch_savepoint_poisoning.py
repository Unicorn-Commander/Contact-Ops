"""CO-TXN-5: one SQL error must not poison the rest of a worker batch.

Each loop under test (DLQ replay, graph-sync drain, edge drain) runs items
sequentially on a single session/transaction. A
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


# The outbox sweep and the dedup tie-breaker are covered, with discriminating
# fault injection on the loop's own session and a fresh-connection read, in
# test_batch_savepoint_durability.py.
