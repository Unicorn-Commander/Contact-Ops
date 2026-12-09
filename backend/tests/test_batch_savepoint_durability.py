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
                    *, entry_id: UUID, error: BaseException, rebind_tenant: str
                ) -> None:
                    if entry_id == ids[0]:
                        await session.execute(SQL_ERROR)
                    await real_bump(
                        entry_id=entry_id, error=error, rebind_tenant=rebind_tenant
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

# ---------------------------------------------------------------------------
# CO-TXN-5-FU2b: stop-batch policy shared helpers
# ---------------------------------------------------------------------------


async def _seed_dlq_batch(engine: Any, tid: UUID, tag: str, n: int) -> list[UUID]:
    """Park ``n`` DLQ rows for ``tid`` (committed) and return their ids."""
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
                {"t": tid, "key": f"co-txn5-fu2b-{tag}-{tid}"},
            )
        ).scalar_one()
    async with AsyncSession(engine) as seed:
        dlq = DeadLetterQueue(db=seed)
        ids = [
            await dlq.park(
                original_action_event_id=uuid.UUID(str(aid)),
                agent_slug=f"co-txn5-fu2b-{tag}-{i}",
                tenant_id=tid,
                error=RuntimeError("parked"),
                retry_count=0,
                payload={"i": i},
            )
            for i in range(n)
        ]
        await seed.commit()
    return ids


async def _dlq_state(engine: Any, tid: UUID) -> dict[UUID, tuple[int, bool]]:
    """Fresh-connection view: id -> (retry_count, resolved)."""
    async with engine.connect() as fresh:
        return {
            r["id"]: (r["retry_count"], r["resolved_at"] is not None)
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


_DLQ_CLEANUP = "DELETE FROM agent_action_dlq WHERE tenant_id = :t"


def _make_app_role_engine(db_engine: Any) -> Any:
    """Engine whose every connection runs AS contact_ops_app (SET ROLE, not
    SET LOCAL ROLE), like a direct login: it survives a callback's COMMIT, so
    only the transaction-local tenant GUC is lost."""
    from sqlalchemy import event as sa_event

    app_engine = create_async_engine(db_engine.url, poolclass=NullPool)

    @sa_event.listens_for(app_engine.sync_engine, "connect")
    def _as_app_role(dbapi_conn: Any, _record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("SET ROLE contact_ops_app")
        cur.close()

    return app_engine


async def test_dlq_replay_fn_that_commits_stops_the_batch(db_engine):
    """[violator, good, good]: the violator's session.commit() ends the
    batch. Both good items get the SAME outcome: reported still failing, their
    replay_fn never called, nothing resolved. (MED-B/MED-D policy.)"""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqc")
        try:
            ids = await _seed_dlq_batch(engine, tid, "c", 3)
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)
                    if entry.id == ids[0]:
                        await session.commit()  # the contract violation

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert called == [ids[0]]
            assert (result.replayed, result.still_failing) == (0, 3)
            assert any(
                str(ids[0]) in e and "must not commit or roll back the session" in e
                for e in result.errors
            )
            for good in ids[1:]:
                assert any(
                    str(good) in e and "not replayed" in e for e in result.errors
                )
            state = await _dlq_state(engine, tid)
            assert all(not resolved for _, resolved in state.values())
            # The violator's own retry bump landed; the stopped items got none.
            assert state[ids[0]][0] == 1
            assert state[ids[1]][0] == 0 and state[ids[2]][0] == 0
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_rollback_undoes_earlier_replayed_count(db_engine):
    """[good, violator(session.rollback), good]: the rollback undoes item 1's
    resolution, so it is not counted replayed; the batch stops, so item 3 is
    still failing and its replay_fn is never called."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqrb")
        try:
            ids = await _seed_dlq_batch(engine, tid, "rb", 3)
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)
                    if entry.id == ids[1]:
                        await session.rollback()  # the contract violation

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert (result.replayed, result.still_failing) == (0, 3)
            assert called == [ids[0], ids[1]]
            assert (result.replayed, result.still_failing) == (0, 3)
            assert any(
                str(ids[0]) in e and "undone by session rollback" in e
                for e in result.errors
            )
            assert any(
                str(ids[1]) in e and "must not commit or roll back" in e
                for e in result.errors
            )
            assert any(
                str(ids[2]) in e and "not replayed" in e for e in result.errors
            )
            state = await _dlq_state(engine, tid)
            assert all(not resolved for _, resolved in state.values())
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_raw_rollback_recount_undoes_earlier_item(db_engine):
    """[good, violator(raw ROLLBACK), good] (MED-A). Raw SQL fires no
    Connection event, so the visibility recount is the ONLY thing that can
    tell item 1's resolution was undone. Without it item 1 stays counted
    replayed while the database says it is not."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqrawrb")
        try:
            ids = await _seed_dlq_batch(engine, tid, "rawrb", 3)
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)
                    if entry.id == ids[1]:
                        await session.execute(text("ROLLBACK"))

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert called == [ids[0], ids[1]]
            assert any(
                str(ids[0]) in e and "undone by session rollback" in e
                for e in result.errors
            )
            assert any(
                str(ids[1]) in e and "must not commit or roll back" in e
                for e in result.errors
            )
            assert any(
                str(ids[2]) in e and "not replayed" in e for e in result.errors
            )
            state = await _dlq_state(engine, tid)
            assert all(not resolved for _, resolved in state.values())
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_raw_commit_keeps_earlier_item_and_stops(db_engine):
    """[good, violator(raw COMMIT), good]: the raw COMMIT made item 1 durable,
    so it stays counted. The violator and the never-called item 3 are still
    failing."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqrawc")
        try:
            ids = await _seed_dlq_batch(engine, tid, "rawc", 3)
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)
                    if entry.id == ids[1]:
                        await session.execute(text("COMMIT"))

                with _capture_warning() as warnings:
                    result = await DeadLetterQueue(db=session).replay(
                        dlq_ids=ids, replay_fn=replay_fn
                    )
                await session.commit()

            assert called == [ids[0], ids[1]]
            # R2-5: the `continue` after a raw violation pins "no further
            # write": the retry bump is not even attempted (an attempt would
            # fail on SAVEPOINT with 25P01 and log dlq_retry_bump_failed).
            assert not any("dlq_retry_bump" in r.getMessage() for r in warnings)
            assert (result.replayed, result.still_failing) == (1, 2)
            assert not any("undone" in e for e in result.errors)
            assert any(
                str(ids[1]) in e and "must not commit or roll back" in e
                for e in result.errors
            )
            assert any(
                str(ids[2]) in e and "not replayed" in e for e in result.errors
            )
            state = await _dlq_state(engine, tid)
            assert state[ids[0]][1] is True
            assert state[ids[1]][1] is False and state[ids[2]][1] is False
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_raw_commit_under_app_role_reports_outcome_unknown(
    db_engine,
):
    """R2-2: app role + tenant GUC, [good, violator(raw COMMIT), good]. The
    raw COMMIT made item 1 durable, but the recount cannot see it (the GUC is
    gone under FORCE RLS), so it must NOT be reported "undone by session
    rollback"; it is reported "outcome unknown (raw-SQL transaction end)"
    and is not counted replayed."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqrawapp")
        try:
            ids = await _seed_dlq_batch(engine, tid, "rawapp", 3)
            app_engine = _make_app_role_engine(db_engine)
            called: list[UUID] = []
            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )

                    async def replay_fn(entry: Any) -> None:
                        called.append(entry.id)
                        if entry.id == ids[1]:
                            await session.execute(text("COMMIT"))

                    result = await DeadLetterQueue(db=session).replay(
                        dlq_ids=ids, replay_fn=replay_fn
                    )
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert called == [ids[0], ids[1]]
            assert (result.replayed, result.still_failing) == (0, 3)
            assert not any("undone" in e for e in result.errors)
            assert any(
                str(ids[0]) in e
                and "outcome unknown (raw-SQL transaction end)" in e
                for e in result.errors
            )
            state = await _dlq_state(engine, tid)
            assert state[ids[0]][1] is True  # durable, as the report says
            assert state[ids[1]][1] is False and state[ids[2]][1] is False
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_raw_commit_begin_is_a_violation(db_engine):
    """R2-3: a raw ``COMMIT`` then ``BEGIN`` leaves the server inside a NEW
    transaction, so the savepoint RELEASE fails with 3B001 (no such
    savepoint), not 25P01. It is still a violation: the batch stops, the
    violator is reported, later items are never called."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqcb")
        try:
            ids = await _seed_dlq_batch(engine, tid, "cb", 3)
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)
                    if entry.id == ids[1]:
                        await session.execute(text("COMMIT"))
                        await session.execute(text("BEGIN"))

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert called == [ids[0], ids[1]]
            assert any(
                str(ids[1]) in e and "must not commit or roll back" in e
                for e in result.errors
            )
            assert any(
                str(ids[2]) in e and "not replayed" in e for e in result.errors
            )
            # The failed RELEASE leaves a new aborted transaction, so no
            # recount is possible: item 1 is "outcome unknown", not "undone".
            assert (result.replayed, result.still_failing) == (0, 3)
            assert any(
                str(ids[0]) in e and "outcome unknown" in e
                for e in result.errors
            )
            assert not any("undone" in e for e in result.errors)
            state = await _dlq_state(engine, tid)
            assert state[ids[0]][1] is True  # committed by the raw COMMIT
            assert state[ids[2]][1] is False
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_caller_rollback_after_raw_violation(db_engine):
    """P2 (MED-D): [violator(raw COMMIT), good, good] and then the CALLER
    rolls back. After a raw violation no write may escape the caller's
    transaction: nothing is resolved and no retry count moved."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqp2")
        try:
            ids = await _seed_dlq_batch(engine, tid, "p2", 3)
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)
                    if entry.id == ids[0]:
                        await session.execute(text("COMMIT"))

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.rollback()  # the caller's own decision

            assert called == [ids[0]]
            assert (result.replayed, result.still_failing) == (0, 3)
            state = await _dlq_state(engine, tid)
            assert state == dict.fromkeys(ids, (0, False))
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_failed_resolve_does_not_lose_the_batch(
    db_engine, monkeypatch
):
    """R2-1: _mark_resolved for the MIDDLE item hits a SQL error (1/0). The
    resolve runs in its own savepoint, so the transaction is not aborted
    (25P02): items 1 and 3 stay durable after the caller's COMMIT, the failed
    item is reported and gets its retry count bumped, and the counts are
    true."""
    original = DeadLetterQueue._mark_resolved
    boom_id: list[UUID] = []

    async def flaky(self: Any, *, entry_id: UUID, resolution_note: str) -> int:
        if entry_id == boom_id[0]:
            await self.db.execute(text("SELECT 1/0"))
        return await original(
            self, entry_id=entry_id, resolution_note=resolution_note
        )

    monkeypatch.setattr(DeadLetterQueue, "_mark_resolved", flaky)
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqres")
        try:
            ids = await _seed_dlq_batch(engine, tid, "res", 3)
            boom_id.append(ids[1])
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    return None

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=ids, replay_fn=replay_fn
                )
                await session.commit()

            assert (result.replayed, result.still_failing) == (2, 1)
            assert len(result.errors) == 1 and str(ids[1]) in result.errors[0]
            state = await _dlq_state(engine, tid)
            assert state[ids[0]] == (0, True)
            assert state[ids[2]] == (0, True)
            assert state[ids[1]] == (1, False)  # bumped, not resolved
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_bump_never_rebinds_from_row_data_without_a_captured_tenant(
    db_engine, monkeypatch
):
    """R2-4: when no tenant GUC was captured (batch_tenant None) the bump
    must NOT re-bind the entry's own tenant (row data must never feed
    set_config). The session runs as the app role with NO GUC, but is handed
    entries it could not itself read (patched fetch): the bump matches 0
    rows, logs no_match, and the retry count stays 0."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqnorb")
        try:
            ids = await _seed_dlq_batch(engine, tid, "norb", 1)
            async with AsyncSession(engine) as admin:
                entries = await DeadLetterQueue(db=admin).list_by_error_class(
                    tenant_id=tid
                )
            assert [e.id for e in entries] == ids

            async def fake_fetch(self: Any, _ids: list[UUID]) -> Any:
                return entries

            monkeypatch.setattr(DeadLetterQueue, "_fetch_by_ids", fake_fetch)
            app_engine = _make_app_role_engine(db_engine)
            try:
                async with AsyncSession(app_engine) as session:

                    async def replay_fn(entry: Any) -> None:
                        raise RuntimeError("still bad")

                    with _capture_warning() as warnings:
                        result = await DeadLetterQueue(db=session).replay(
                            dlq_ids=ids, replay_fn=replay_fn
                        )
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert (result.replayed, result.still_failing) == (0, 1)
            assert any(
                "dlq_retry_bump_no_match" in r.getMessage() for r in warnings
            )
            assert (await _dlq_state(engine, tid))[ids[0]] == (0, False)
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_processes_items_in_dlq_ids_order(db_engine):
    """The processing order is the caller's dlq_ids order, not heap order:
    the stop-batch policy decides which items run based on position."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "dlqord")
        try:
            ids = await _seed_dlq_batch(engine, tid, "ord", 4)
            wanted = [ids[2], ids[0], ids[3], ids[1]]
            called: list[UUID] = []
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    called.append(entry.id)

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=wanted, replay_fn=replay_fn
                )
                await session.commit()
            assert called == wanted
            assert result.replayed == 4
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_replay_guc_less_session_with_two_tenants(db_engine):
    """MED-C: a GUC-less (admin, no tenant bound) session holding entries of
    two tenants must replay all of them. The old runtime assert crashed the
    whole call with AssertionError before any item ran."""
    async with _own_engine(db_engine) as engine:
        tid_a = await _seed_tenant(engine, "dlqmta")
        tid_b = await _seed_tenant(engine, "dlqmtb")
        try:
            ids_a = await _seed_dlq_batch(engine, tid_a, "mta", 1)
            ids_b = await _seed_dlq_batch(engine, tid_b, "mtb", 1)
            async with AsyncSession(engine) as session:

                async def replay_fn(entry: Any) -> None:
                    return None

                result = await DeadLetterQueue(db=session).replay(
                    dlq_ids=[*ids_a, *ids_b], replay_fn=replay_fn
                )
                await session.commit()
            assert (result.replayed, result.still_failing) == (2, 0)
            for tid in (tid_a, tid_b):
                assert all(r for _, r in (await _dlq_state(engine, tid)).values())
        finally:
            await _cleanup_tenant(engine, tid_a, _DLQ_CLEANUP)
            await _cleanup_tenant(engine, tid_b, _DLQ_CLEANUP)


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
    then raises: the commit drops the transaction-local tenant GUC, so the
    first bump UPDATE matches 0 rows under RLS. The bump must re-bind the
    batch's captured tenant and retry once, so the retry count lands. The
    batch then stops: item 2 is not replayed."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "bumprls")
        try:
            ids = await _seed_dlq_batch(engine, tid, "bump", 2)
            app_engine = _make_app_role_engine(db_engine)
            called: list[UUID] = []
            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )

                    async def replay_fn(entry: Any) -> None:
                        called.append(entry.id)
                        if entry.id == ids[0]:
                            await session.commit()
                            raise RuntimeError("still bad")

                    with _capture_warning() as warnings:
                        result = await DeadLetterQueue(db=session).replay(
                            dlq_ids=ids, replay_fn=replay_fn
                        )
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert called == [ids[0]]
            assert (result.replayed, result.still_failing) == (0, 2)
            # r.getMessage(): record.message is the raw format string.
            assert not any(
                "dlq_retry_bump_no_match" in r.getMessage() for r in warnings
            )
            state = await _dlq_state(engine, tid)
            assert state[ids[0]] == (1, False)  # the bump landed
            assert state[ids[1]] == (0, False)  # stopped: no write at all
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


async def test_dlq_retry_bump_rebind_does_not_outlive_the_item(db_engine):
    """The bump's GUC re-bind is scoped to the bookkeeping statement: after
    replay() returns, the session's tenant GUC is back to the post-violation
    (empty) state, not left bound to the batch tenant."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "bumpscope")
        try:
            ids = await _seed_dlq_batch(engine, tid, "bs", 2)
            app_engine = _make_app_role_engine(db_engine)
            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )
                    gucs_seen: list[str | None] = []

                    async def replay_fn(entry: Any) -> None:
                        conn = await session.connection()
                        gucs_seen.append(
                            (
                                await conn.execute(
                                    text("SELECT current_setting('app.tenant_id', true)")
                                )
                            ).scalar_one()
                        )
                        if entry.id == ids[0]:
                            await session.commit()
                            raise RuntimeError("still bad")

                    result = await DeadLetterQueue(db=session).replay(
                        dlq_ids=ids, replay_fn=replay_fn
                    )
                    guc_after = (
                        await session.execute(
                            text("SELECT current_setting('app.tenant_id', true)")
                        )
                    ).scalar_one()
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert gucs_seen == [str(tid)]  # item 2's replay_fn never ran
            assert (result.replayed, result.still_failing) == (0, 2)
            # The re-bind was restored: the session is not left bound.
            assert guc_after == ""
            state = await _dlq_state(engine, tid)
            assert state[ids[0]] == (1, False)
            assert state[ids[1]] == (0, False)
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


# ---------------------------------------------------------------------------
# CO-TXN-5-FU R2 MED-2: replay accounting under the production RLS posture
# ---------------------------------------------------------------------------


async def test_dlq_replay_recount_is_correct_under_app_role_rls_posture(db_engine):
    """Under the production posture (app role + transaction-local GUC) a
    violator's COMMIT drops the GUC. [good, violator, good]: item 1's
    resolution was COMMITTED (counts as replayed, never "undone"); the
    violator and the never-called item 3 are still failing."""
    async with _own_engine(db_engine) as engine:
        tid = await _seed_tenant(engine, "rlsreplay")
        try:
            ids = await _seed_dlq_batch(engine, tid, "rls", 3)
            app_engine = _make_app_role_engine(db_engine)
            called: list[UUID] = []
            try:
                async with AsyncSession(app_engine) as session:
                    await session.execute(
                        text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(tid)},
                    )

                    async def replay_fn(entry: Any) -> None:
                        called.append(entry.id)
                        if entry.id == ids[1]:
                            await session.commit()  # the contract violation

                    result = await DeadLetterQueue(db=session).replay(
                        dlq_ids=ids, replay_fn=replay_fn
                    )
                    await session.commit()
            finally:
                await app_engine.dispose()

            assert called == [ids[0], ids[1]]
            assert (result.replayed, result.still_failing) == (1, 2)
            assert not any("undone" in e for e in result.errors)
            assert any(
                str(ids[2]) in e and "not replayed" in e for e in result.errors
            )
            state = await _dlq_state(engine, tid)
            assert state[ids[0]][1] is True  # committed by the violator
            assert state[ids[1]][1] is False
            assert state[ids[2]][1] is False
        finally:
            await _cleanup_tenant(engine, tid, _DLQ_CLEANUP)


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
