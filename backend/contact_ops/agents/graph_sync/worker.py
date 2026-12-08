"""GraphSyncWorker drains graph_sync_outbox into tenant FalkorDB graphs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.agents import AgentClass, AgentContext, AgentDef, AgentResult, BaseAgent, TrustTier
from contact_ops.agents.graph_sync.cypher_writes import build_edge_event_write, build_write
from contact_ops.agents.graph_sync.falkordb_client import (
    FalkorDBGraphClient,
    TenantGraph,
    graph_name_for_slug,
)
from contact_ops.agents.graph_sync.retry_policy import MAX_ATTEMPTS, decide_retry
from contact_ops.agents.observability.metrics import (
    GRAPH_SYNC_DLQ_PROMOTION_FAILURES_TOTAL,
)
from contact_ops.agents.registry import register_agent

# The dedup merge tools and the voice-match resolver publish edge writes to
# ``event_outbox`` (NOT ``graph_sync_outbox``, which has no producer on this
# branch) under these two channels. ``drain_edge_events`` applies them.
EDGE_SYNC_CHANNELS: tuple[str, ...] = ("falkordb.edge.create", "graph.sync_edge")

# Extra drain cycles a row gets when its DLQ promotion keeps failing. Once
# ``attempts`` reaches this ceiling the row is left in the terminal 'dlq'
# state with no ``graph_sync_dlq`` entry: alertable (GRAPH_DEPLOY.md names the
# query and the ``graph_sync_dlq_promotion_exhausted`` error log), and no
# longer claimed, so a broken promotion cannot loop silently forever.
PROMOTION_CEILING = MAX_ATTEMPTS + 3

logger = structlog.get_logger(__name__)

GRAPH_SYNC_WORKER_DEF = AgentDef(
    slug="graph-sync-worker",
    name="Graph Sync Worker",
    version="1.0.0",
    agent_class=AgentClass.CONTINUOUS,
    description="Drains graph_sync_outbox into per-tenant FalkorDB graphs.",
    cost_budget_monthly_cents=500,
    initial_trust_tier=TrustTier.T2_TRUSTED,
    triggers=("continuous",),
    declared_capabilities=("graph_sync_outbox.claim", "falkordb.write"),
)


@dataclass(frozen=True)
class GraphOutboxRow:
    id: UUID
    entity_kind: str
    entity_id: UUID
    op: str
    payload: dict[str, Any]
    tenant_id: UUID
    graph_name: str
    attempts: int


class GraphSyncWorker(BaseAgent):
    async def _run(self, ctx: AgentContext) -> AgentResult:
        drained = await drain_pending_outbox(db=ctx.db)
        return AgentResult(
            proposals_emitted=0,
            proposals_auto_applied=0,
            decision_summary=f"graph sync drained {drained} outbox rows",
            extra={"rows_drained": drained},
        )


register_agent(GRAPH_SYNC_WORKER_DEF)


async def drain_pending_outbox(
    *,
    db: AsyncSession,
    client: FalkorDBGraphClient | None = None,
    batch_size: int = 100,
) -> int:
    own_client = client is None
    graph_client = client or FalkorDBGraphClient()
    try:
        rows = await claim_pending_rows(db=db, batch_size=batch_size)
        processed = 0
        for row in rows:
            if await _process_row_with_savepoint(
                db=db, client=graph_client, row=row
            ):
                processed += 1
        await db.commit()
        return processed
    finally:
        if own_client:
            await graph_client.close()


async def _record_row_failure(
    *,
    db: AsyncSession,
    row: GraphOutboxRow,
    exc: Exception,
) -> None:
    """Bump attempts / set last_error / status, promoting to the DLQ at the
    retry ceiling. Must run on a usable session (outside any SAVEPOINT that
    may have just been rolled back by a 25P02 abort).

    The attempts/status UPDATE and the DLQ promotion each run in their own
    SAVEPOINT: if the DLQ insert fails the attempts bump still lands, so the
    failure is recorded rather than retried silently forever. A failed DLQ
    promotion demotes the row back to 'pending' (appending the promotion
    error to last_error) so the next drain retries it: a row parked with
    status 'dlq' and no DLQ entry is retried by nothing and alerted by
    neither DLQ query. The demotion is BOUNDED: once attempts reaches
    PROMOTION_CEILING the row stays 'dlq' without an entry (terminal,
    alertable via GRAPH_DEPLOY.md's orphaned-dlq query and the
    graph_sync_dlq_promotion_exhausted error log) instead of cycling
    pending/dlq on every drain tick forever.
    """
    attempts = row.attempts + 1
    decision = decide_retry(attempts)
    async with db.begin_nested():
        await db.execute(
            text(
                """
                UPDATE graph_sync_outbox
                SET attempts = :attempts,
                    last_attempt_at = :now,
                    last_error = :error,
                    status = :status
                WHERE id = :id
                """
            ),
            {
                "id": row.id,
                "attempts": attempts,
                "now": datetime.now(UTC),
                "error": str(exc)[:2000],
                "status": decision.next_status,
            },
        )
    if decision.promote_to_dlq:
        try:
            async with db.begin_nested():
                await promote_to_dlq(db=db, row=row, error=str(exc), attempts=attempts)
        except Exception as promote_exc:
            logger.error(
                "graph_sync_dlq_promotion_failed",
                outbox_id=str(row.id),
                attempts=attempts,
                error=str(promote_exc),
            )
            GRAPH_SYNC_DLQ_PROMOTION_FAILURES_TOTAL.labels(stage="failed").inc()
            if attempts >= PROMOTION_CEILING:
                # Promotion has failed on every drain since the retry
                # ceiling: stop cycling. The bump savepoint already set
                # status='dlq'; leave it there. The row is now terminal and
                # alertable (GRAPH_DEPLOY.md: 'dlq' with no graph_sync_dlq
                # entry), and it is never claimed again.
                GRAPH_SYNC_DLQ_PROMOTION_FAILURES_TOTAL.labels(stage="exhausted").inc()
                logger.error(
                    "graph_sync_dlq_promotion_exhausted",
                    outbox_id=str(row.id),
                    attempts=attempts,
                    promotion_failures=attempts - MAX_ATTEMPTS + 1,
                    error=str(promote_exc),
                )
            else:
                # The DLQ insert failed: undo the 'dlq' status (its savepoint
                # committed before the promotion ran) so the next drain retries
                # the row instead of stranding it with no DLQ entry. Record the
                # promotion error too, so the row shows promotion is broken.
                try:
                    async with db.begin_nested():
                        await db.execute(
                            text(
                                """
                                UPDATE graph_sync_outbox
                                SET status = 'pending',
                                    last_error = left(
                                        coalesce(last_error, '') ||
                                        ' | dlq promotion failed: ' || :promotion_error,
                                        2000
                                    )
                                WHERE id = :id
                                """
                            ),
                            {
                                "id": row.id,
                                "promotion_error": str(promote_exc)[:500],
                            },
                        )
                except Exception as demote_exc:
                    # The row stays 'dlq' with no DLQ entry: the same terminal
                    # state the ceiling produces, caught by the orphaned-dlq
                    # alert in GRAPH_DEPLOY.md.
                    logger.error(
                        "graph_sync_dlq_demote_failed",
                        outbox_id=str(row.id),
                        error=str(demote_exc),
                    )
    logger.warning(
        "graph_sync_row_failed",
        outbox_id=str(row.id),
        attempts=attempts,
        error=str(exc),
    )


async def _process_row_with_savepoint(
    *,
    db: AsyncSession,
    client: FalkorDBGraphClient,
    row: GraphOutboxRow,
) -> bool:
    """Process one outbox row under its own SAVEPOINT; return True if sent.

    The graph write and the "sent" update run inside the savepoint. If either
    fails, only the savepoint rolls back (a SQL error leaves the transaction
    aborted, 25P02, until then) and the batch's later rows and final COMMIT
    are unaffected. The failure bookkeeping (attempts, last_error, retry/DLQ
    promotion) runs AFTER the rollback, in a savepoint of its own, and records
    the ORIGINAL error rather than the 25P02 that would follow it.
    """
    failure: Exception | None = None
    try:
        async with db.begin_nested():
            await _apply_row(db=db, client=client, row=row)
            await _mark_row_sent(db=db, row=row)
    except Exception as exc:
        failure = exc
    if failure is None:
        return True
    try:
        # _record_row_failure opens its own savepoints (attempts bump, then
        # DLQ promotion), so a failed promotion cannot undo the bump.
        await _record_row_failure(db=db, row=row, exc=failure)
    except Exception as bookkeeping_exc:
        # Bookkeeping itself failed (rolled back to its savepoint): the row
        # keeps whatever status its last committed write left (pending when
        # even the attempts bump failed), so later rows go on and the next
        # drain retries this one. A failed DLQ promotion never reaches here:
        # _record_row_failure handles it (demote to 'pending', or leave the
        # terminal 'dlq' state once the promotion ceiling is reached).
        logger.warning(
            "graph_sync_row_bookkeeping_failed",
            outbox_id=str(row.id),
            error_type=type(bookkeeping_exc).__name__,
        )
    return False


async def _resolve_tenant_graph(*, db: AsyncSession, tenant_id: UUID) -> TenantGraph | None:
    """Resolve a tenant's FalkorDB target graph. None if the tenant is gone.

    ``event_outbox`` rows carry only ``tenant_id`` (unlike ``graph_sync_outbox``
    which stores ``graph_name`` inline), so we look up the graph the same way the
    synchronous appliers do: ``tenants.graph_name`` or a slug-derived default.
    """
    from contact_ops.models import Tenant

    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        return None
    graph_name = tenant.graph_name or graph_name_for_slug(tenant.slug)
    return TenantGraph(
        tenant_id=tenant_id, graph_name=graph_name, graph_mode=tenant.graph_mode
    )


async def drain_edge_events(
    *,
    db: AsyncSession,
    client: FalkorDBGraphClient | None = None,
    batch_size: int = 100,
) -> int:
    """Drain the FalkorDB edge-sync channels of ``event_outbox`` into tenant graphs.

    The dedup merge tools (channel ``falkordb.edge.create``) and the voice-match
    resolver (channel ``graph.sync_edge``) publish edge operations to
    ``event_outbox`` — but nothing applied them, so those rows accumulated forever
    while the ``graph_sync_outbox`` drain (no producer on this branch) ran empty.
    This claims those rows through the existing :class:`EventOutbox` consumer,
    writes each edge into the row's tenant graph, and marks it processed.

    Idempotent: every write is a MERGE/DELETE, and a handler failure leaves
    ``processed_at`` NULL so the row is re-claimed on the next tick.
    """
    from contact_ops.agents.outbox import EventOutbox

    # claim_batch/mark_processed operate on the passed ``db``; EventOutbox only
    # uses its engine for the LISTEN/sweeper loops we do not run here. Reuse the
    # session's own bind so no extra engine is created.
    outbox = EventOutbox(engine=db.bind)  # type: ignore[arg-type]
    own_client = client is None
    graph_client = client or FalkorDBGraphClient()
    graph_cache: dict[UUID, TenantGraph | None] = {}
    processed = 0
    try:
        for channel in EDGE_SYNC_CHANNELS:
            messages = await outbox.claim_batch(
                db=db,
                channel=channel,
                consumer_id="graph-sync-worker",
                limit=batch_size,
                min_age_seconds=0,
            )
            for msg in messages:
                try:
                    # Per-message SAVEPOINT covering every statement for the
                    # message (tenant lookup included): a SQL error in one
                    # message aborts the transaction (25P02) and would poison
                    # every later message in the claimed batch; roll back to
                    # the savepoint and keep draining.
                    async with db.begin_nested():
                        if msg.tenant_id not in graph_cache:
                            graph_cache[msg.tenant_id] = await _resolve_tenant_graph(
                                db=db, tenant_id=msg.tenant_id
                            )
                        tenant_graph = graph_cache[msg.tenant_id]
                        if tenant_graph is None:
                            # Defensive branch, unreachable via tenant deletion
                            # today: event_outbox.tenant_id is NOT NULL
                            # REFERENCES tenants ON DELETE CASCADE, claim_batch
                            # holds a FOR UPDATE row lock the cascade must wait
                            # for, and the production drain runs as a BYPASSRLS
                            # admin that sees the tenant row. Reachable only if
                            # tenant resolution fails for a non-deletion reason
                            # (e.g. tenants-table RLS hiding the row in a
                            # non-admin session) or a future soft-delete/FK
                            # change. The edge is advisory, so consume it rather
                            # than wedge the channel behind a row that can never
                            # resolve.
                            await outbox.mark_processed(db=db, outbox_id=msg.id)
                            processed += 1
                            continue
                        blocked = (
                            channel == "falkordb.edge.create"
                            and await _blocked_cross_category_alias(db, msg.payload)
                        )
                        if blocked:
                            # Leave the two person nodes. A human merge sets
                            # human_authorized and is applied; an unmerge still deletes.
                            await outbox.mark_processed(db=db, outbox_id=msg.id)
                            processed += 1
                            continue
                        write = build_edge_event_write(channel, msg.payload)
                        await graph_client.query(tenant_graph, write.cypher, write.params)
                        await outbox.mark_processed(db=db, outbox_id=msg.id)
                        processed += 1
                except Exception as exc:  # noqa: BLE001 — leave NULL for re-claim
                    logger.warning(
                        "graph_edge_sync_failed",
                        channel=channel,
                        outbox_id=msg.id,
                        error=str(exc),
                    )
        await db.commit()
        return processed
    finally:
        if own_client:
            await graph_client.close()


async def _blocked_cross_category_alias(db: AsyncSession, payload: dict[str, Any]) -> bool:
    from contact_ops.services.contact_category import (
        pair_categories,
        should_skip_alias_collapse,
    )

    if not isinstance(payload, dict):
        return False
    op_type = str(payload.get("type") or "")
    entity = str(payload.get("entity") or "")
    human_authorized = payload.get("human_authorized") is True
    category_a = category_b = None
    survivor = payload.get("survivor_id")
    alias = payload.get("alias_id")
    if (
        entity == "person"
        and survivor
        and alias
        and not op_type.endswith("unmerge")
        and not human_authorized
    ):
        try:
            category_a, category_b = await pair_categories(
                db, UUID(str(survivor)), UUID(str(alias))
            )
        except (TypeError, ValueError):
            category_a = category_b = None
    return should_skip_alias_collapse(
        op_type=op_type,
        entity=entity,
        human_authorized=human_authorized,
        category_a=category_a,
        category_b=category_b,
    )


async def claim_pending_rows(*, db: AsyncSession, batch_size: int) -> list[GraphOutboxRow]:
    result = await db.execute(
        text(
            """
            SELECT id, entity_kind, entity_id, op, payload, tenant_id, graph_name, attempts
            FROM graph_sync_outbox
            WHERE status = 'pending'
              AND payload->>'projection' IS DISTINCT FROM 'current_affiliations_v1'
            ORDER BY created_at
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
            """
        ),
        {"batch_size": batch_size},
    )
    rows: list[GraphOutboxRow] = []
    for row in result.mappings():
        rows.append(
            GraphOutboxRow(
                id=row["id"],
                entity_kind=row["entity_kind"],
                entity_id=row["entity_id"],
                op=row["op"],
                payload=dict(row["payload"] or {}),
                tenant_id=row["tenant_id"],
                graph_name=row["graph_name"],
                attempts=int(row["attempts"] or 0),
            )
        )
    return rows


async def _apply_row(
    *,
    db: AsyncSession,
    client: FalkorDBGraphClient,
    row: GraphOutboxRow,
) -> None:
    """Apply one outbox row to the graph. Raises on any failure."""
    tenant_graph = TenantGraph(tenant_id=row.tenant_id, graph_name=row.graph_name)
    if row.payload.get("projection") == "current_affiliations_v1":
        from contact_ops.agents.graph_sync.current_projection import project_current

        try:
            await project_current(db, client, row)
        except Exception as exc:
            # Avoid putting source names or graph query params into logs/DLQ.
            raise RuntimeError(
                "current graph projection failed: " + type(exc).__name__
            ) from None
    else:
        write = build_write(row.entity_kind, row.op, row.payload)
        await client.query(tenant_graph, write.cypher, write.params)


async def _mark_row_sent(*, db: AsyncSession, row: GraphOutboxRow) -> None:
    await db.execute(
        text(
            """
            UPDATE graph_sync_outbox
            SET status = 'sent',
                attempts = attempts + 1,
                last_attempt_at = :now,
                last_error = NULL
            WHERE id = :id
            """
        ),
        {"id": row.id, "now": datetime.now(UTC)},
    )


async def promote_to_dlq(
    *,
    db: AsyncSession,
    row: GraphOutboxRow,
    error: str,
    attempts: int,
) -> None:
    await db.execute(
        text(
            """
            INSERT INTO graph_sync_dlq (
                outbox_id, tenant_id, graph_name, entity_kind, entity_id, op,
                payload, attempts, last_error
            )
            VALUES (
                :outbox_id, :tenant_id, :graph_name, :entity_kind, :entity_id, :op,
                :payload, :attempts, :last_error
            )
            ON CONFLICT (outbox_id) DO UPDATE
            SET attempts = EXCLUDED.attempts,
                last_error = EXCLUDED.last_error,
                promoted_at = now()
            """
        ).bindparams(bindparam("payload", type_=JSONB)),
        {
            "outbox_id": row.id,
            "tenant_id": row.tenant_id,
            "graph_name": row.graph_name,
            "entity_kind": row.entity_kind,
            "entity_id": row.entity_id,
            "op": row.op,
            "payload": row.payload,
            "attempts": attempts,
            "last_error": error[:2000],
        },
    )
