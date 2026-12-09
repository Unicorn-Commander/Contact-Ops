"""CO-TXN-5 (HIGH-1): worker batches must COMMIT their good rows durably.

The older ``test_batch_savepoint_poisoning`` tests run on the shared
``db_session`` fixture, whose outer transaction is never really committed
(``session.commit()`` only releases a savepoint). They therefore cannot see
the failure that matters in production: with asyncpg a COMMIT on an aborted
transaction silently becomes a ROLLBACK, so one swallowed SQL error loses the
whole batch, good rows included.

Every test here drives one batch site on its OWN engine (NullPool, like the
real workers), lets the site perform its real commit, and then verifies the
final state on a FRESH connection. One item of three raises a real SQL error
through the batch's own session; the other two must be durable and the bad
one must have recorded its failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

import contact_ops.agents.dedup.agent as dedup_agent_module
from contact_ops.agents.dedup.agent import DedupAgent
from contact_ops.agents.dedup.cluster_repair import Edge
from contact_ops.agents.dedup.tie_breaker import TieBreakerResult
from contact_ops.agents.dlq import DeadLetterQueue
from contact_ops.agents.graph_sync.worker import drain_edge_events, drain_pending_outbox
from contact_ops.agents.outbox import EventOutbox

pytestmark = pytest.mark.asyncio

MISSING_TABLE = "contact_ops_co_txn5_durable_missing"
SQL_ERROR = text(f"SELECT * FROM {MISSING_TABLE}")  # noqa: S608 -- constant, no input


@contextlib.asynccontextmanager
async def _own_engine(db_engine: Any) -> AsyncIterator[Any]:
    # Pass the URL object, not str(): str(url) masks the password as '***'.
    engine = create_async_engine(db_engine.url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _seed_tenant(engine: Any, tag: str) -> UUID:
    tid = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                    hipaa_mode, qdrant_namespace, garage_bucket_prefix, graph_name)
                VALUES (:id, :slug, 'brand', :name, :id, false, :ns, :bkt, :graph)
                """
            ),
            {
                "id": tid,
                "slug": f"co-txn5-d-{tag}-{tid.hex[:8]}",
                "name": f"CO-TXN-5 durable {tag}",
                "ns": f"co-txn5-d-{tid.hex[:12]}-ns",
                "bkt": f"co-txn5-d-{tid.hex[:12]}-bkt",
                "graph": f"contact_ops__{tid.hex}",
            },
        )
    return tid


async def _cleanup_tenant(engine: Any, tid: UUID, *tables: str) -> None:
    """Best-effort removal of rows this test committed (throwaway test DB)."""
    # Table names come from this file's literals, never from input.
    for stmt in tables:
        with contextlib.suppress(Exception):
            async with engine.begin() as conn:
                await conn.execute(text(stmt), {"t": tid})
    with contextlib.suppress(Exception):
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tid})


# ---------------------------------------------------------------------------
# Site 1: DeadLetterQueue.replay
# ---------------------------------------------------------------------------


async def test_dlq_replay_good_rows_are_durable_after_commit(db_engine):
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlq")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-{tid}"},
                    )
                ).scalar_one()

            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-d-{i}",
                        tenant_id=tid,
                        error=RuntimeError(f"parked {i}"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(3)
                ]
                await seed.commit()

            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    if entry.id == ids[1]:
                        await session.execute(SQL_ERROR)

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert (result.replayed, result.still_failing) == (2, 1)

            # FRESH connection: what actually persisted.
            async with engine.connect() as fresh:
                rows = {
                    r["id"]: r
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, resolved_at, retry_count, error "
                                "FROM agent_action_dlq WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            for good in (ids[0], ids[2]):
                assert rows[good]["resolved_at"] is not None
            assert rows[ids[1]]["resolved_at"] is None
            assert rows[ids[1]]["retry_count"] == 1
            # Original SQL error text, never the 25P02 that followed it.
            assert MISSING_TABLE in rows[ids[1]]["error"]
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


async def test_dlq_replay_failed_bookkeeping_does_not_poison_later_rows(db_engine):
    """The retry-count bump is itself a SQL statement; if it errors it must not
    abort the transaction for the rest of the batch either."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqb")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-b-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-db-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(3)
                ]
                await seed.commit()

            async with AsyncSession(engine) as session:
                dlq = DeadLetterQueue(db=session)
                real_bump = dlq._bump_retry_count

                async def flaky_bump(
                    *, entry_id: UUID, error: BaseException, batch_tenant: str
                ) -> None:
                    if entry_id == ids[0]:
                        await session.execute(SQL_ERROR)
                    await real_bump(
                        entry_id=entry_id, error=error, batch_tenant=batch_tenant
                    )

                dlq._bump_retry_count = flaky_bump  # type: ignore[method-assign]

                async def replay_fn(entry: Any) -> None:
                    if entry.id == ids[0]:
                        raise RuntimeError("replay failed")

                await dlq.replay(dlq_ids=ids, replay_fn=replay_fn)
                await session.commit()

            async with engine.connect() as fresh:
                resolved = {
                    r["id"]: r["resolved_at"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, resolved_at FROM agent_action_dlq "
                                "WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            assert resolved[ids[0]] is None
            assert resolved[ids[1]] is not None
            assert resolved[ids[2]] is not None
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# Site 2: drain_pending_outbox (graph_sync_outbox)
# ---------------------------------------------------------------------------


class _SqlFailingGraphClient:
    """FalkorDB stand-in: the write for ``bad_entity`` raises a real SQL error
    through the drain's own session."""

    def __init__(self, session: AsyncSession, bad_entity: str) -> None:
        self._session = session
        self._bad = bad_entity
        self.queries: list[dict[str, Any]] = []

    async def query(self, tenant_graph: Any, cypher: str, params: Any = None, **kw: Any):
        if str((params or {}).get("id")) == self._bad:
            await self._session.execute(SQL_ERROR)
        self.queries.append(params or {})

    async def close(self) -> None:
        return None


async def _seed_graph_rows(
    engine: Any, tid: UUID, attempts: list[int], projection: str | None = None
):
    row_ids: list[UUID] = []
    entity_ids: list[UUID] = []
    async with engine.begin() as conn:
        for i, att in enumerate(attempts):
            rid, eid = uuid.uuid4(), uuid.uuid4()
            payload = {
                "id": str(eid),
                "tenant_id": str(tid),
                "display_name": f"Durable {i}",
                "given_name": f"D{i}",
                "family_name": "Txn5",
                "primary_email": None,
                "primary_phone": None,
                "linkedin_url": None,
                "updated_at": "2026-12-07T00:00:00Z",
                "confidence": 1.0,
                "provenance_event_id": None,
            }
            if projection is not None:
                payload["projection"] = projection
            await conn.execute(
                text(
                    """
                    INSERT INTO graph_sync_outbox (id, entity_kind, entity_id, op,
                        payload, tenant_id, graph_name, attempts, status, created_at)
                    VALUES (:id, 'person', :eid, 'upsert', CAST(:p AS jsonb), :t,
                        :g, :a, 'pending', now() + make_interval(secs => :i))
                    """
                ),
                {
                    "id": rid,
                    "eid": eid,
                    "p": json.dumps(payload),
                    "t": tid,
                    "g": f"co_txn5_d_{i}",
                    "a": att,
                    "i": i,
                },
            )
            row_ids.append(rid)
            entity_ids.append(eid)
    return row_ids, entity_ids


async def test_drain_pending_outbox_good_rows_durable_bad_row_recorded(db_engine):
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "gso")
        try:
            row_ids, entity_ids = await _seed_graph_rows(engine, tid, [0, 4, 0])
            async with AsyncSession(engine) as session:
                # Scope the drain to this test's tenant: as contact_ops_app
                # with the tenant GUC set, RLS limits the claim to rows this
                # test seeded, so another test's rows cannot change the
                # processed count.
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(tid)},
                )
                client = _SqlFailingGraphClient(session, str(entity_ids[1]))
                processed = await drain_pending_outbox(
                    db=session, client=client, batch_size=10  # type: ignore[arg-type]
                )
            assert processed == 2

            async with engine.connect() as fresh:
                rows = {
                    r["id"]: r
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, status, attempts, last_error "
                                "FROM graph_sync_outbox WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
                dlq_rows = (
                    await fresh.execute(
                        text("SELECT outbox_id, last_error FROM graph_sync_dlq "
                             "WHERE tenant_id = :t"),
                        {"t": tid},
                    )
                ).mappings().all()
            for good in (row_ids[0], row_ids[2]):
                assert rows[good]["status"] == "sent"
                assert rows[good]["attempts"] == 1
                assert rows[good]["last_error"] is None
            bad = rows[row_ids[1]]
            # attempts 4 -> 5 crosses the ceiling: promoted to the DLQ.
            assert bad["status"] == "dlq"
            assert bad["attempts"] == 5
            assert [d["outbox_id"] for d in dlq_rows] == [row_ids[1]]
            # MED-2: the ORIGINAL SQL error is recorded, never the 25P02.
            for text_value in (bad["last_error"], dlq_rows[0]["last_error"]):
                assert MISSING_TABLE in text_value
                assert "aborted" not in text_value
        finally:
            await _cleanup_tenant(
                engine,
                tid,
                "DELETE FROM graph_sync_dlq WHERE tenant_id = :t",
                "DELETE FROM graph_sync_outbox WHERE tenant_id = :t",
            )


# ---------------------------------------------------------------------------
# Site 3: drain_edge_events (event_outbox, as the contact_ops_app role)
# ---------------------------------------------------------------------------


async def test_drain_edge_events_good_messages_durable_as_app_role(db_engine):
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "edge")
        channel = "graph.sync_edge"
        edge_ids = [f"co-txn5-durable-edge-{uuid.uuid4().hex[:8]}" for _ in range(3)]
        try:
            outbox = EventOutbox(engine=engine)
            ids: list[int] = []
            async with engine.begin() as conn:
                for eid in edge_ids:
                    ids.append(
                        await outbox.publish(
                            db=conn,
                            channel=channel,
                            payload={
                                "cypher_template": "MATCH (n {id: $id}) RETURN n",
                                "params": {"id": eid},
                            },
                            tenant_id=tid,
                        )
                    )

            async with AsyncSession(engine) as session:
                # Transaction-local role + tenant GUC, set once before the
                # batch; the drain's single commit ends the transaction.
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(tid)},
                )
                client = _SqlFailingGraphClient(session, edge_ids[1])
                processed = await drain_edge_events(
                    db=session, client=client, batch_size=10  # type: ignore[arg-type]
                )
            assert processed == 2

            async with engine.connect() as fresh:
                done = {
                    r["id"]: r["done"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, processed_at IS NOT NULL AS done "
                                "FROM event_outbox WHERE id = ANY(:ids)"
                            ),
                            {"ids": ids},
                        )
                    ).mappings()
                }
            assert [done[i] for i in ids] == [True, False, True]
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM event_outbox WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# Site 4: DedupAgent._run_tie_breaker
# ---------------------------------------------------------------------------


class _Ctx:
    cost_guard = None

    def __init__(self, tid: UUID, db: AsyncSession) -> None:
        self.tenant_id = tid
        self.db = db


async def test_dedup_tie_breaker_good_edges_durable_after_commit(
    db_engine, monkeypatch: pytest.MonkeyPatch
):
    """Runs as contact_ops_app (RLS applies) with the tenant GUC set ONCE,
    transaction-local. The middle item switches the GUC to another tenant and
    then raises a real SQL error; the savepoint rollback must restore the GUC
    so the third pair still loads and every person stays visible."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dedup")
        other_tid = uuid.uuid4()
        pids = [uuid.uuid4() for _ in range(6)]
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tid)}
                )
                for i, pid in enumerate(pids):
                    await conn.execute(
                        text(
                            "INSERT INTO persons (id, canonical_owner_tenant_id, "
                            "given_name, family_name, display_name) "
                            "VALUES (:id, :t, :g, 'Txn5', :d)"
                        ),
                        {"id": pid, "t": tid, "g": f"D{i}", "d": f"Durable {i}"},
                    )

            # Negative control: without the GUC the app role sees no persons,
            # so the visibility assertions below cannot pass vacuously.
            async with engine.begin() as conn:
                await conn.execute(text("SET LOCAL ROLE contact_ops_app"))
                blind = (
                    await conn.execute(
                        text("SELECT count(*) FROM persons WHERE id = ANY(:ids)"),
                        {"ids": pids},
                    )
                ).scalar_one()
            assert blind == 0

            edges = [
                Edge(person_a_id=pids[0], person_b_id=pids[1], score=0.5, weight_bits=1.0),
                Edge(person_a_id=pids[2], person_b_id=pids[3], score=0.5, weight_bits=1.0),
                Edge(person_a_id=pids[4], person_b_id=pids[5], score=0.5, weight_bits=1.0),
            ]
            seen: list[tuple[Any, Any]] = []

            async with AsyncSession(engine) as session:
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tid)}
                )

                async def fake_tie_breaker(**kw: Any) -> TieBreakerResult:
                    a = UUID(str(kw["person_a"]["id"]))
                    seen.append((kw["person_a"], kw["person_b"]))
                    await session.execute(
                        text("UPDATE persons SET headline = 'tb-done' WHERE id = :id"),
                        {"id": a},
                    )
                    if a == pids[2]:
                        # Leak a GUC change, then fail: only the savepoint
                        # rollback can put the tenant back.
                        await session.execute(
                            text("SELECT set_config('app.tenant_id', :t, true)"),
                            {"t": str(other_tid)},
                        )
                        await session.execute(SQL_ERROR)
                    return TieBreakerResult(
                        verdict="SAME_PERSON",
                        reason="test",
                        model="test-model",
                        raw_response="SAME_PERSON",
                        bit_nudge=2.0,
                    )

                monkeypatch.setattr(dedup_agent_module, "run_tie_breaker", fake_tie_breaker)
                agent = DedupAgent()
                results = [
                    await agent._run_tie_breaker(
                        edge=e, tenant_id=tid, ctx=_Ctx(tid, session), db=session  # type: ignore[arg-type]
                    )
                    for e in edges
                ]
                # After the middle failure, before the commit.
                guc = (
                    await session.execute(text("SELECT current_setting('app.tenant_id', true)"))
                ).scalar_one()
                role = (await session.execute(text("SELECT current_user"))).scalar_one()
                visible = (
                    await session.execute(
                        text("SELECT count(*) FROM persons WHERE id = ANY(:ids)"),
                        {"ids": pids},
                    )
                ).scalar_one()
                await session.commit()

            assert guc == str(tid)
            assert role == "contact_ops_app"
            assert visible == 6
            assert [r is not None for r in results] == [True, False, True]
            # The third pair (after the failure) was loaded with both people.
            third_a, third_b = seen[-1]
            assert UUID(str(third_a["id"])) == pids[4]
            assert UUID(str(third_b["id"])) == pids[5]

            async with engine.connect() as fresh:
                heads = {
                    r["id"]: r["headline"]
                    for r in (
                        await fresh.execute(
                            text("SELECT id, headline FROM persons "
                                 "WHERE canonical_owner_tenant_id = :t"),
                            {"t": tid},
                        )
                    ).mappings()
                }
            assert heads[pids[0]] == "tb-done"
            assert heads[pids[2]] is None  # failed pair rolled back to its savepoint
            assert heads[pids[4]] == "tb-done"
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM persons WHERE canonical_owner_tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# Site 5: EventOutbox.subscribe sweep
# ---------------------------------------------------------------------------


async def test_outbox_sweep_good_messages_durable_after_commit(db_engine):
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "sweep")
        channel = f"co-txn5.durable.{uuid.uuid4().hex[:8]}"
        try:
            sweep = EventOutbox(engine=engine, sweeper_interval_s=10.0)
            ids: list[int] = []
            async with engine.begin() as conn:
                for i in range(3):
                    ids.append(
                        await sweep.publish(
                            db=conn, channel=channel, payload={"i": i}, tenant_id=tid
                        )
                    )
                await conn.execute(
                    text(
                        "UPDATE event_outbox SET created_at = now() - interval "
                        "'60 seconds' WHERE id = ANY(:ids)"
                    ),
                    {"ids": ids},
                )

            real_mark = sweep.mark_processed

            async def flaky_mark(*, db: AsyncSession, outbox_id: int) -> None:
                if outbox_id == ids[1]:
                    # The handler has no access to the sweep's session, so the
                    # SQL fault is injected on the bookkeeping call, which does.
                    await db.execute(SQL_ERROR)
                await real_mark(db=db, outbox_id=outbox_id)

            sweep.mark_processed = flaky_mark  # type: ignore[method-assign]
            handled: list[int] = []

            async def handler(msg: Any) -> None:
                handled.append(msg.id)

            stop = asyncio.Event()
            sub = asyncio.create_task(
                sweep.subscribe(
                    channel=channel,
                    consumer_id="co-txn5-durable",
                    handler=handler,
                    stop_event=stop,
                )
            )
            for _ in range(400):
                if len(handled) >= 3:
                    break
                await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(sub, timeout=30)
            assert handled == ids

            async with engine.connect() as fresh:
                done = {
                    r["id"]: r["done"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, processed_at IS NOT NULL AS done "
                                "FROM event_outbox WHERE id = ANY(:ids)"
                            ),
                            {"ids": ids},
                        )
                    ).mappings()
                }
            assert [done[i] for i in ids] == [True, False, True]
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM event_outbox WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# Site 6: drain_current_projection (LOW-2)
# ---------------------------------------------------------------------------


async def test_drain_current_projection_good_rows_durable_bad_row_recorded(
    db_engine, monkeypatch: pytest.MonkeyPatch
):
    from contact_ops.agents.graph_sync import current_projection

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "proj")
        try:
            row_ids, entity_ids = await _seed_graph_rows(
                engine, tid, [0, 0, 0], projection=current_projection.PROJECTION
            )
            async with AsyncSession(engine) as session:
                # Scope the drain to this test's tenant: as contact_ops_app
                # with the tenant GUC set, RLS limits the claim to rows this
                # test seeded, so another test's rows cannot change the
                # processed count.
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(tid)},
                )

                async def fake_project_current(db: Any, client: Any, row: Any) -> None:
                    if row.entity_id == entity_ids[1]:
                        await session.execute(SQL_ERROR)

                monkeypatch.setattr(current_projection, "project_current", fake_project_current)
                client = _SqlFailingGraphClient(session, "unused")
                processed = await current_projection.drain_current_projection(
                    db=session, client=client, batch_size=50
                )
            assert processed == 2

            async with engine.connect() as fresh:
                rows = {
                    r["id"]: r
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, status, attempts, last_error "
                                "FROM graph_sync_outbox WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            for good in (row_ids[0], row_ids[2]):
                assert rows[good]["status"] == "sent"
                assert rows[good]["attempts"] == 1
            bad = rows[row_ids[1]]
            assert bad["status"] == "pending"
            assert bad["attempts"] == 1
            assert "current graph projection failed" in bad["last_error"]
            assert "aborted" not in bad["last_error"]
        finally:
            await _cleanup_tenant(
                engine,
                tid,
                "DELETE FROM graph_sync_dlq WHERE tenant_id = :t",
                "DELETE FROM graph_sync_outbox WHERE tenant_id = :t",
            )


# ---------------------------------------------------------------------------
# LOW-6: the tenant lookup in drain_edge_events is inside the savepoint
# ---------------------------------------------------------------------------


async def test_drain_edge_events_tenant_lookup_error_does_not_poison_batch(
    db_engine, monkeypatch: pytest.MonkeyPatch
):
    from contact_ops.agents.graph_sync import worker
    from contact_ops.agents.graph_sync.falkordb_client import TenantGraph

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "edgelk")
        channel = "graph.sync_edge"
        edge_ids = [f"co-txn5-lookup-{uuid.uuid4().hex[:8]}" for _ in range(3)]
        try:
            outbox = EventOutbox(engine=engine)
            ids: list[int] = []
            async with engine.begin() as conn:
                for eid in edge_ids:
                    ids.append(
                        await outbox.publish(
                            db=conn,
                            channel=channel,
                            payload={
                                "cypher_template": "MATCH (n {id: $id}) RETURN n",
                                "params": {"id": eid},
                            },
                            tenant_id=tid,
                        )
                    )

            async with AsyncSession(engine) as session:
                # Scope the drain to this test's tenant: as contact_ops_app
                # with the tenant GUC set, RLS limits the claim to the three
                # rows this test published, so another test's rows cannot
                # change the processed count.
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(tid)},
                )
                calls = 0

                async def flaky_resolve(*, db: Any, tenant_id: UUID) -> Any:
                    # The first lookup fails with a real SQL error on the
                    # drain's own session; later lookups succeed.
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        await db.execute(SQL_ERROR)
                    return TenantGraph(tenant_id=tenant_id, graph_name="co_txn5_lookup")

                monkeypatch.setattr(worker, "_resolve_tenant_graph", flaky_resolve)
                client = _SqlFailingGraphClient(session, "unused")
                processed = await drain_edge_events(
                    db=session, client=client, batch_size=10  # type: ignore[arg-type]
                )
            assert processed == 2

            async with engine.connect() as fresh:
                done = {
                    r["id"]: r["done"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, processed_at IS NOT NULL AS done "
                                "FROM event_outbox WHERE id = ANY(:ids)"
                            ),
                            {"ids": ids},
                        )
                    ).mappings()
                }
            assert sorted(done.values()) == [False, True, True]
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM event_outbox WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# LOW-4: a committing replay_fn is detected and reported
# ---------------------------------------------------------------------------


async def test_dlq_replay_fn_that_commits_is_reported_not_silent(db_engine):
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqc")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-c-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-dc-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(3)
                ]
                await seed.commit()

            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    if entry.id == ids[0]:
                        await session.commit()  # the contract violation

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert result.still_failing == 1
            assert any("must not commit" in e for e in result.errors)
            assert result.replayed == 2
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# CO-TXN-5-FU L1: a failed DLQ promotion must not strand the row
# ---------------------------------------------------------------------------


async def test_dlq_promotion_failure_demotes_row_to_pending_for_retry(
    db_engine, monkeypatch: pytest.MonkeyPatch
):
    """The 5th attempt fails AND the DLQ insert fails: the row must go back
    to 'pending' (the next drain retries it), not sit with status 'dlq' and
    no DLQ entry, which nothing would retry and neither alert would fire.
    The second drain (promotion works) must promote it for real."""
    import contact_ops.agents.graph_sync.worker as worker_module

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "promfail")
        try:
            row_ids, entity_ids = await _seed_graph_rows(engine, tid, [4])
            promote_calls = 0
            real_promote = worker_module.promote_to_dlq

            async def flaky_promote(*, db: Any, row: Any, error: str, attempts: int) -> None:
                nonlocal promote_calls
                promote_calls += 1
                if promote_calls == 1:
                    raise RuntimeError("DLQ insert failed (injected)")
                await real_promote(db=db, row=row, error=error, attempts=attempts)

            monkeypatch.setattr(worker_module, "promote_to_dlq", flaky_promote)

            async def drain_once() -> int:
                async with AsyncSession(engine) as session:
                    # Scope the drain to this test's tenant: as contact_ops_app
                    # with the tenant GUC set, RLS limits the claim to the row
                    # this test seeded, so another test's rows cannot change
                    # the processed count.
                    await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )
                    client = _SqlFailingGraphClient(session, str(entity_ids[0]))
                    return await drain_pending_outbox(
                        db=session, client=client, batch_size=10  # type: ignore[arg-type]
                    )

            assert await drain_once() == 0

            async with engine.connect() as fresh:
                bad = (
                    await fresh.execute(
                        text(
                            "SELECT status, attempts FROM graph_sync_outbox "
                            "WHERE id = :id"
                        ),
                        {"id": row_ids[0]},
                    )
                ).mappings().one()
                dlq_count = (
                    await fresh.execute(
                        text("SELECT count(*) FROM graph_sync_dlq WHERE outbox_id = :id"),
                        {"id": row_ids[0]},
                    )
                ).scalar_one()
            # Demoted, not stranded: pending with the attempts bump kept.
            assert bad["status"] == "pending"
            assert bad["attempts"] == 5
            assert dlq_count == 0

            # Second drain: the row is claimed again and the (now working)
            # promotion parks it in the DLQ with an entry.
            assert await drain_once() == 0

            async with engine.connect() as fresh:
                bad = (
                    await fresh.execute(
                        text(
                            "SELECT status, attempts FROM graph_sync_outbox "
                            "WHERE id = :id"
                        ),
                        {"id": row_ids[0]},
                    )
                ).mappings().one()
                dlq_rows = (
                    await fresh.execute(
                        text(
                            "SELECT outbox_id FROM graph_sync_dlq "
                            "WHERE outbox_id = :id"
                        ),
                        {"id": row_ids[0]},
                    )
                ).mappings().all()
            assert bad["status"] == "dlq"
            assert bad["attempts"] == 6
            assert [d["outbox_id"] for d in dlq_rows] == [row_ids[0]]
        finally:
            await _cleanup_tenant(
                engine,
                tid,
                "DELETE FROM graph_sync_dlq WHERE tenant_id = :t",
                "DELETE FROM graph_sync_outbox WHERE tenant_id = :t",
            )


async def test_dlq_promotion_failure_is_bounded_and_alertable(
    db_engine, monkeypatch: pytest.MonkeyPatch
):
    """MED-1: a DLQ insert that keeps failing must not loop silently forever.

    While promotion fails the row cycles pending with attempts climbing, so
    the GRAPH_DEPLOY.md alert `status='pending' AND attempts > 5` fires and
    `graph_sync_dlq_promotion_failed` logs at ERROR level. Once attempts
    reach PROMOTION_CEILING the row goes to the terminal 'dlq' state with no
    DLQ entry (the orphaned-dlq alert), `graph_sync_dlq_promotion_exhausted`
    logs at error level, and no further drain claims it.
    """
    from structlog.testing import capture_logs

    import contact_ops.agents.graph_sync.worker as worker_module

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "promloop")
        try:
            row_ids, entity_ids = await _seed_graph_rows(engine, tid, [4])

            async def always_fail_promote(*, db: Any, row: Any, error: str, attempts: int) -> None:
                raise RuntimeError("DLQ insert failed (injected)")

            monkeypatch.setattr(worker_module, "promote_to_dlq", always_fail_promote)

            async def drain_once() -> int:
                async with AsyncSession(engine) as session:
                    # Scope the drain to this test's tenant: as contact_ops_app
                    # with the tenant GUC set, RLS limits the claim to the row
                    # this test seeded, so another test's rows cannot change
                    # the processed count.
                    await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )
                    client = _SqlFailingGraphClient(session, str(entity_ids[0]))
                    return await drain_pending_outbox(
                        db=session, client=client, batch_size=10  # type: ignore[arg-type]
                    )

            async def row_state() -> Any:
                async with engine.connect() as fresh:
                    return (
                        await fresh.execute(
                            text(
                                "SELECT status, attempts, last_error "
                                "FROM graph_sync_outbox WHERE id = :id"
                            ),
                            {"id": row_ids[0]},
                        )
                    ).mappings().one()

            with capture_logs() as logs:
                for expected in (5, 6, 7):
                    assert await drain_once() == 0
                    state = await row_state()
                    # Retry window: visible to the pending-past-ceiling alert.
                    assert state["status"] == "pending"
                    assert state["attempts"] == expected
                    assert "dlq promotion failed" in state["last_error"]
            failed_logs = [
                e for e in logs if e["event"] == "graph_sync_dlq_promotion_failed"
            ]
            assert len(failed_logs) == 3
            assert all(e["log_level"] == "error" for e in failed_logs)

            with capture_logs() as logs2:
                assert await drain_once() == 0  # attempts hits the ceiling
                state = await row_state()
            exhausted = [
                e for e in logs2 if e["event"] == "graph_sync_dlq_promotion_exhausted"
            ]
            assert len(exhausted) == 1 and exhausted[0]["log_level"] == "error"
            assert state["status"] == "dlq"  # terminal: cycling stopped
            assert state["attempts"] == worker_module.PROMOTION_CEILING

            # No DLQ entry exists: the orphaned-dlq alert query must see it.
            async with engine.connect() as fresh:
                orphans = (
                    await fresh.execute(
                        text(
                            "SELECT count(*) FROM graph_sync_outbox o "
                            "WHERE o.status = 'dlq' AND o.id = :id AND NOT EXISTS "
                            "(SELECT 1 FROM graph_sync_dlq d WHERE d.outbox_id = o.id)"
                        ),
                        {"id": row_ids[0]},
                    )
                ).scalar_one()
            assert orphans == 1

            # A further drain claims nothing (terminal): attempts unchanged.
            assert await drain_once() == 0
            assert (await row_state())["attempts"] == worker_module.PROMOTION_CEILING
        finally:
            await _cleanup_tenant(
                engine,
                tid,
                "DELETE FROM graph_sync_dlq WHERE tenant_id = :t",
                "DELETE FROM graph_sync_outbox WHERE tenant_id = :t",
            )


# ---------------------------------------------------------------------------
# CO-TXN-5-FU L2: a replay_fn rollback must not leave undone items counted
# ---------------------------------------------------------------------------


async def test_dlq_replay_rollback_undoes_earlier_replayed_count(db_engine):
    """replay_fn rolls the session back on item 2: item 1's resolution is
    undone with it, so it must not be counted as replayed. Item 3, replayed
    after the rollback, still counts."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqrb")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-rb-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-drb-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(3)
                ]
                await seed.commit()

            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    if entry.id == ids[1]:
                        await session.rollback()  # the contract violation

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            # Item 1 was undone by the rollback: counted as still failing,
            # not replayed. Item 3 replayed after the rollback and survives.
            assert result.replayed == 1
            assert result.still_failing == 2
            assert any(
                "replay_fn must not commit or roll back the session" in e
                for e in result.errors
            )

            async with engine.connect() as fresh:
                resolved = {
                    r["id"]: r["resolved_at"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, resolved_at FROM agent_action_dlq "
                                "WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            assert resolved[ids[0]] is None  # undone by the rollback
            assert resolved[ids[1]] is None  # the violator
            assert resolved[ids[2]] is not None
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# CO-TXN-5-FU2 LOW-2: two commit violations in one batch are both handled
# ---------------------------------------------------------------------------


async def test_dlq_replay_two_commit_violations_both_handled(db_engine):
    """Two violating replay_fn COMMITs in the same batch must both be caught
    and counted as still failing, with no double counting.

    The callbacks end the session's transaction with raw SQL (``COMMIT``
    through the session's own DBAPI connection): a raw-SQL commit fires NO
    Connection-level event, so for BOTH violations the replay loop falls
    back to the visibility recount. Each violator (items 1 and 3) has a
    SUCCESSFUL item immediately before it (items 2 and 4) on the same
    superuser session, so the recount has something to undo: item 2's
    resolution (committed and still visible, superuser, no GUC) is undone
    by item 1's raw commit plus the implicit rollback, and item 4's by
    item 3's. Both violators are reported under the "must not commit"
    message. All four items end up still failing exactly once and nothing
    is counted replayed.
    """

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlq2v")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-2v-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-d2v-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(4)
                ]
                await seed.commit()

            async with AsyncSession(engine) as session:
                # Raw SQL on the session's own DBAPI connection: this
                # COMMIT ends the session's transaction without a
                # Connection-level event (raw SQL fires none), so the
                # replay loop's primary signal is unavailable for BOTH
                # violations and the visibility recount is the path that
                # runs. The session is the test superuser with no tenant
                # GUC, so the recount's SELECT still sees the rows.
                raw_commit = text("COMMIT")  # noqa: S608 -- constant

                async def replay_fn(entry: Any) -> None:
                    if entry.id in (ids[0], ids[2]):
                        await session.execute(raw_commit)  # the violation

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            # Both violators are reported as still failing. The good items
            # (2 and 4) are processed after their respective violators, so
            # their resolutions are not undone: they are counted replayed.
            assert result.replayed == 2
            assert result.still_failing == 2
            assert any(str(ids[0]) in e and "must not commit" in e for e in result.errors)
            assert any(str(ids[2]) in e and "must not commit" in e for e in result.errors)

            async with engine.connect() as fresh:
                resolved = {
                    r["id"]: r["resolved_at"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, resolved_at FROM agent_action_dlq "
                                "WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            assert resolved[ids[0]] is None  # violator 1
            assert resolved[ids[1]] is not None  # good item 2 (processed after violator 1)
            assert resolved[ids[2]] is None  # violator 2
            assert resolved[ids[3]] is not None  # good item 4 (processed after violator 2)
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# CO-TXN-5-FU2 LOW-7: the retry-count bump must land under RLS, not vanish
# ---------------------------------------------------------------------------


class _WarningCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextlib.contextmanager
def _capture_warning() -> Iterator[list[logging.LogRecord]]:
    handler = _WarningCapture()
    target = logging.getLogger("contact_ops.agents.dlq")
    target.addHandler(handler)
    old_level = target.level
    old_disabled = target.disabled
    # Alembic's fileConfig in conftest runs with disable_existing_loggers,
    # which disables this logger after the first migration; re-enable it or
    # every assertion on the captured warnings passes vacuously.
    target.disabled = False
    target.setLevel(logging.WARNING)
    try:
        yield handler.records
    finally:
        target.removeHandler(handler)
        target.setLevel(old_level)
        target.disabled = old_disabled


async def test_dlq_retry_bump_lands_under_app_role_rls(db_engine):
    """The violator's replay_fn COMMITs (the real contract violation) and
    then raises: the commit ends the transaction and drops the
    transaction-local tenant GUC, so when _bump_retry_count runs the first
    UPDATE matches 0 rows under RLS. The bump must re-bind the batch's
    captured tenant and retry once, so the retry count lands instead of
    being lost silently.
    """
    from sqlalchemy import event as sa_event

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "bumprls")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-bump-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-bump-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(2)
                ]
                await seed.commit()

            # A session whose every connection runs AS the app role, like a
            # direct login: SET ROLE (not SET LOCAL ROLE) survives the
            # callback's COMMIT, so only the transaction-local GUC is lost.
            app_engine = create_async_engine(db_engine.url, poolclass=NullPool)

            @sa_event.listens_for(app_engine.sync_engine, "connect")
            def _as_app_role(dbapi_conn: Any, _record: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("SET ROLE contact_ops_app")
                cur.close()

            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )

                    async def replay_fn(entry: Any) -> None:
                        if entry.id == ids[0]:
                            # COMMIT first (the real contract violation,
                            # ending the transaction and dropping the
                            # transaction-local tenant GUC), THEN raise:
                            # the bump now runs without the GUC bound, so
                            # under RLS the row is hidden from it.
                            await session.commit()
                            raise RuntimeError("still bad")

                    with _capture_warning() as warnings:
                        result = await DeadLetterQueue(db=session).replay(
                            dlq_ids=ids, replay_fn=replay_fn
                        )
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert result.replayed == 1
            assert result.still_failing == 1
            # The bump must NOT have been lost silently: no no-match warning.
            # r.getMessage(): record.message is the raw (unformatted) format
            # string, which never contains the interpolated entry id.
            assert not any(
                "dlq_retry_bump_no_match" in r.getMessage() for r in warnings
            )

            async with engine.connect() as fresh:
                counts = {
                    r["id"]: (r["retry_count"], r["resolved_at"])
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, retry_count, resolved_at "
                                "FROM agent_action_dlq WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            # The bump landed (retry_count 0 -> 1) despite the missing GUC.
            assert counts[ids[0]] == (1, None)
            assert counts[ids[1]][1] is not None
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


async def test_dlq_retry_bump_rebind_does_not_outlive_the_item(db_engine):
    """LOW-1/Flash LOW-4: the bump's GUC re-bind must be scoped to the item.

    After item 1's commit-then-raise violation, the tenant GUC is gone. The
    bump re-binds the batch's captured tenant to land, then restores the
    prior (empty) state. A later replay_fn in the same batch (item 2, which
    succeeds) must still see the post-violation GUC state, exactly as the
    LOW-2 / R2 MED-2 tests expect from an unmodified session: with no GUC
    bound, RLS hides every row, so item 2's resolution UPDATE matches 0
    rows and item 2 ends up still failing (not replayed, not double
    counted). If the re-bind leaked past item 1, item 2 would resolve and
    the assertions below would fail.
    """
    from sqlalchemy import event as sa_event

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "bumpscope")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-bs-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-bs-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(2)
                ]
                await seed.commit()

            app_engine = create_async_engine(db_engine.url, poolclass=NullPool)

            @sa_event.listens_for(app_engine.sync_engine, "connect")
            def _as_app_role(dbapi_conn: Any, _record: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("SET ROLE contact_ops_app")
                cur.close()

            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )
                    gucs_seen: list[str | None] = []

                    async def replay_fn(entry: Any) -> None:
                        # Read the GUC as a plain SELECT on the session's own
                        # live connection (the same way the test's final
                        # fresh-connection checks read state), not through a
                        # session API that may not surface the transaction's
                        # live state: a connection that committed or closed
                        # under a session call fails with no rows at all.
                        conn = await session.connection()
                        gucs_seen.append(
                            (
                                await conn.execute(
                                    text(
                                        "SELECT current_setting('app.tenant_id', true)"
                                    )
                                )
                            ).scalar_one()
                        )
                        if entry.id == ids[0]:
                            # Commit first (dropping the transaction-local
                            # GUC), then raise: the bump below must re-bind
                            # the batch's tenant only for itself.
                            await session.commit()
                            raise RuntimeError("still bad")

                    result = await DeadLetterQueue(db=session).replay(
                        dlq_ids=ids, replay_fn=replay_fn
                    )
                    await session.commit()
            finally:
                await app_engine.dispose()

            # Item 1: GUC bound (pre-violation), then the commit dropped it
            # (restored to the default empty string, which current_setting
            # reports as '' not None).
            assert gucs_seen == [str(tid), ""]
            # Item 2's resolution sees the re-bound GUC (scoped to item 2's
            # own savepoint), so it succeeds and is counted replayed.
            assert result.replayed == 1
            assert result.still_failing == 1

            async with engine.connect() as fresh:
                counts = {
                    r["id"]: (r["retry_count"], r["resolved_at"])
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, retry_count, resolved_at "
                                "FROM agent_action_dlq WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            # Item 1's bump still landed (re-bound, then restored). Item 2
            # was replayed (resolved).
            assert counts[ids[0]] == (1, None)
            assert counts[ids[1]][1] is not None
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# CO-TXN-5-FU R2 MED-2: replay recount under the production RLS posture
# ---------------------------------------------------------------------------


async def test_dlq_replay_recount_is_correct_under_app_role_rls_posture(db_engine):
    """The replay accounting must match what COMMITTED under the production
    posture: a session running AS contact_ops_app (SET ROLE at connect,
    session-level, so the role survives a COMMIT exactly like a direct login)
    with the transaction-local app.tenant_id GUC.

    A replay_fn that COMMITs on item 2 drops the GUC; from then on RLS hides
    this tenant's rows from the session. Item 1's resolution was committed
    (counts as replayed); item 3's resolution UPDATE matches 0 rows (counts
    as still failing). The old visibility-based recount reported the inverse:
    item 1 "undone by session rollback" (it was committed) and item 3 counted
    as replayed (its UPDATE matched nothing).
    """
    from sqlalchemy import event as sa_event

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "rlsreplay")
        try:
            async with engine.begin() as conn:
                aid = (
                    await conn.execute(
                        text(
                            """
                            INSERT INTO action_event (
                                event_type, tenant_id, aggregate_type, aggregate_id,
                                payload, actor, actor_type, evidence, status,
                                content_hash, idempotency_key, reversibility_class
                            ) VALUES (
                                'test.co_txn5_durable', :t, 'person'::entity_kind,
                                gen_random_uuid(), '{}'::jsonb,
                                '{"sub":"test"}'::jsonb, 'agent'::actor_type,
                                '{}'::jsonb, 'proposed'::event_status,
                                E'\\\\xdeadbeef', :key, 'reversible'
                            ) RETURNING event_id
                            """
                        ),
                        {"t": tid, "key": f"co-txn5-durable-rls-{tid}"},
                    )
                ).scalar_one()
            async with AsyncSession(engine) as seed:
                dlq = DeadLetterQueue(db=seed)
                ids = [
                    await dlq.park(
                        original_action_event_id=uuid.UUID(str(aid)),
                        agent_slug=f"co-txn5-drls-{i}",
                        tenant_id=tid,
                        error=RuntimeError("parked"),
                        retry_count=0,
                        payload={"i": i},
                    )
                    for i in range(3)
                ]
                await seed.commit()

            # A session whose every connection runs AS the app role, like a
            # direct login: SET ROLE (not SET LOCAL ROLE) survives the
            # callback's COMMIT, so only the transaction-local GUC is lost.
            app_engine = create_async_engine(db_engine.url, poolclass=NullPool)

            @sa_event.listens_for(app_engine.sync_engine, "connect")
            def _as_app_role(dbapi_conn: Any, _record: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("SET ROLE contact_ops_app")
                cur.close()

            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )

                    async def replay_fn(entry: Any) -> None:
                        if entry.id == ids[1]:
                            await session.commit()  # the contract violation

                    result = await DeadLetterQueue(db=session).replay(
                        dlq_ids=ids, replay_fn=replay_fn
                    )
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert result.replayed == 1
            assert result.still_failing == 2
            # Item 1 was COMMITTED, never "undone": the old code said otherwise.
            assert not any("undone" in e for e in result.errors)
            # Item 3's resolution matched 0 rows under RLS: it must be reported.
            assert any(str(ids[2]) in e and "0 rows" in e for e in result.errors)

            async with engine.connect() as fresh:
                resolved = {
                    r["id"]: r["resolved_at"]
                    for r in (
                        await fresh.execute(
                            text(
                                "SELECT id, resolved_at FROM agent_action_dlq "
                                "WHERE tenant_id = :t"
                            ),
                            {"t": tid},
                        )
                    ).mappings()
                }
            assert resolved[ids[0]] is not None  # committed by the violator
            assert resolved[ids[1]] is None  # the violator itself
            assert resolved[ids[2]] is None  # UPDATE matched 0 rows
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM agent_action_dlq WHERE tenant_id = :t"
            )


# ---------------------------------------------------------------------------
# CO-TXN-5-FU L5: a queued edge whose tenant is gone is consumed once
# ---------------------------------------------------------------------------


async def test_drain_edge_events_tenant_gone_row_processed_once(
    db_engine, monkeypatch: pytest.MonkeyPatch
):
    """A queued row whose tenant is gone is marked processed exactly
    once: no crash, no retry loop.

    Defensive test for a branch unreachable via tenant deletion today:
    event_outbox.tenant_id is NOT NULL REFERENCES tenants ON DELETE CASCADE,
    claim_batch locks the row FOR UPDATE (the cascade waits for it), and the
    production drain runs as a BYPASSRLS admin that sees the tenant row. The
    branch guards a future change (soft delete, FK removal, a non-admin drain
    session where tenants-table RLS hides the tenant). Tenant resolution is
    made to return None to exercise the drain's tenant-gone path."""
    from contact_ops.agents.graph_sync import worker

    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "gone")
        channel = "graph.sync_edge"
        edge_id = f"co-txn5-gone-{uuid.uuid4().hex[:8]}"
        try:
            outbox = EventOutbox(engine=engine)
            async with engine.begin() as conn:
                ids = [
                    await outbox.publish(
                        db=conn,
                        channel=channel,
                        payload={
                            "cypher_template": "MATCH (n {id: $id}) RETURN n",
                            "params": {"id": edge_id},
                        },
                        tenant_id=tid,
                    )
                ]

            async def gone_tenant(*, db: Any, tenant_id: UUID) -> None:
                return None  # tenant deleted

            monkeypatch.setattr(worker, "_resolve_tenant_graph", gone_tenant)

            async with AsyncSession(engine) as session:
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(tid)},
                )
                client = _SqlFailingGraphClient(session, "unused")
                processed = await drain_edge_events(
                    db=session, client=client, batch_size=10  # type: ignore[arg-type]
                )
            assert processed == 1
            assert client.queries == []  # no graph write for a gone tenant

            async with engine.connect() as fresh:
                first = (
                    await fresh.execute(
                        text(
                            "SELECT processed_at FROM event_outbox WHERE id = ANY(:ids)"
                        ),
                        {"ids": ids},
                    )
                ).mappings().one()
            assert first["processed_at"] is not None

            # Second drain: nothing left to claim, no retry loop.
            async with AsyncSession(engine) as session:
                await session.execute(text("SET LOCAL ROLE contact_ops_app"))
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(tid)},
                )
                client2 = _SqlFailingGraphClient(session, "unused")
                processed = await drain_edge_events(
                    db=session, client=client2, batch_size=10  # type: ignore[arg-type]
                )
            assert processed == 0

            async with engine.connect() as fresh:
                second = (
                    await fresh.execute(
                        text(
                            "SELECT processed_at FROM event_outbox WHERE id = ANY(:ids)"
                        ),
                        {"ids": ids},
                    )
                ).mappings().one()
            assert second["processed_at"] == first["processed_at"]
        finally:
            await _cleanup_tenant(
                engine, tid, "DELETE FROM event_outbox WHERE tenant_id = :t"
            )
