"""Dead-letter queue for agent actions (Phase 3 Design §3.4).

Actions that fail after Celery's retry budget land in ``agent_action_dlq``
with an ``error_class`` tag. An admin replays them in bulk via the MCP
``drain_dlq`` tool (see ``mcp/tools/agent_admin``) once the root cause is
fixed. Alerts fire when depth > 100 unresolved or oldest > 24h.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, cast
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

ReplayFn = Callable[["DLQEntry"], Awaitable[None]]


class ErrorClass(str, Enum):
    """Coarse classification of DLQ entries; powers Grafana panels."""

    LLM_5XX = "llm_5xx"
    SCHEMA_VALIDATION = "schema_validation"
    DOWNSTREAM_TIMEOUT = "downstream_timeout"
    PERMISSION_DENIED = "permission_denied"
    CASCADE_BLOCK = "cascade_block"
    BUDGET_EXCEEDED = "budget_exceeded"
    OTHER = "other"

    @classmethod
    def from_exception(cls, exc: BaseException) -> ErrorClass:
        """Best-effort error classification."""
        name = exc.__class__.__name__
        if "Timeout" in name:
            return cls.DOWNSTREAM_TIMEOUT
        if "Validation" in name or "Pydantic" in name:
            return cls.SCHEMA_VALIDATION
        if "Permission" in name or "Forbidden" in name:
            return cls.PERMISSION_DENIED
        if "CostBudget" in name:
            return cls.BUDGET_EXCEEDED
        if "Cascade" in name or "Conflict" in name:
            return cls.CASCADE_BLOCK
        if "Http" in name and "5" in str(exc):
            return cls.LLM_5XX
        return cls.OTHER


@dataclass(frozen=True)
class DLQEntry:
    id: UUID
    original_action_event_id: UUID
    agent_slug: str
    tenant_id: UUID
    error: str
    error_class: ErrorClass
    retry_count: int
    last_attempted_at: datetime
    payload: dict[str, Any]
    replayable: bool


@dataclass(frozen=True)
class ReplayResult:
    """Outcome of one bulk replay.

    ``still_failing`` counts entries whose replay raised, whose resolution
    UPDATE matched 0 rows, AND earlier entries that never failed but were
    rolled back by a violating callback (their ``replay_fn`` succeeded, but
    the callback's session rollback undid the resolution; they stay
    unresolved, are named in ``errors`` under the "undone by session
    rollback" note, and are not retry-count bumped).
    """

    replayed: int
    still_failing: int
    skipped_unreplayable: int
    errors: list[str]


class DeadLetterQueue:
    """Persistence + bulk-replay over ``agent_action_dlq``."""

    def __init__(self, *, db: AsyncSession) -> None:
        self.db = db

    async def park(
        self,
        *,
        original_action_event_id: UUID,
        agent_slug: str,
        tenant_id: UUID,
        error: BaseException,
        retry_count: int,
        payload: dict[str, Any],
        replayable: bool = True,
    ) -> UUID:
        """Insert a DLQ entry and return its id."""
        error_class = ErrorClass.from_exception(error)
        result = await self.db.execute(
            text(
                """
                INSERT INTO agent_action_dlq (
                    original_action_event_id, agent_slug, tenant_id,
                    error, error_class, retry_count, last_attempted_at,
                    payload, replayable
                ) VALUES (
                    CAST(:original_event_id AS uuid), :agent_slug, CAST(:tenant_id AS uuid),
                    :error, :error_class, :retry_count, now(),
                    CAST(:payload AS jsonb), :replayable
                )
                RETURNING id
                """
            ),
            {
                "original_event_id": str(original_action_event_id),
                "agent_slug": agent_slug,
                "tenant_id": str(tenant_id),
                "error": str(error)[:8192],
                "error_class": error_class.value,
                "retry_count": retry_count,
                "payload": json.dumps(payload, sort_keys=True, default=str),
                "replayable": replayable,
            },
        )
        return UUID(str(result.scalar_one()))

    async def list_by_error_class(
        self,
        *,
        tenant_id: UUID | None = None,
        error_class: ErrorClass | None = None,
        limit: int = 100,
    ) -> list[DLQEntry]:
        clauses = ["resolved_at IS NULL"]
        params: dict[str, Any] = {"limit": limit}
        if tenant_id is not None:
            clauses.append("tenant_id = CAST(:tenant_id AS uuid)")
            params["tenant_id"] = str(tenant_id)
        if error_class is not None:
            clauses.append("error_class = :error_class")
            params["error_class"] = error_class.value
        where = " AND ".join(clauses)
        # ``where`` is composed only of literal clauses chosen from a fixed
        # allowlist; no caller-supplied SQL fragments are interpolated.
        # Parameter values are still bound through `params`.
        query = (
            "SELECT id, original_action_event_id, agent_slug, tenant_id,\n"
            "       error, error_class, retry_count, last_attempted_at,\n"
            "       payload, replayable\n"
            "FROM agent_action_dlq\n"
            f"WHERE {where}\n"
            "ORDER BY created_at DESC\n"
            "LIMIT :limit"
        )
        result = await self.db.execute(text(query), params)  # noqa: S608
        rows = result.mappings().all()
        return [
            DLQEntry(
                id=UUID(str(row["id"])),
                original_action_event_id=UUID(str(row["original_action_event_id"])),
                agent_slug=str(row["agent_slug"]),
                tenant_id=UUID(str(row["tenant_id"])),
                error=str(row["error"]),
                error_class=ErrorClass(row["error_class"]),
                retry_count=int(row["retry_count"]),
                last_attempted_at=row["last_attempted_at"],
                payload=(
                    row["payload"]
                    if isinstance(row["payload"], dict)
                    else json.loads(row["payload"])
                ),
                replayable=bool(row["replayable"]),
            )
            for row in rows
        ]

    async def replay(
        self,
        *,
        dlq_ids: list[UUID],
        replay_fn: ReplayFn,
    ) -> ReplayResult:
        """Bulk-replay entries by invoking ``replay_fn(entry)``.

        ``replay_fn`` is an async callable that takes a ``DLQEntry`` and
        re-runs the original action. On success it returns; on failure it
        raises. The caller is responsible for ensuring the underlying root
        cause has been fixed; otherwise replays will just re-fail.

        Each call runs in a SAVEPOINT of ``self.db``. ``replay_fn`` must NOT
        commit or roll back the session: that would release the savepoint and
        every earlier item with it. A violation is detected and the entry is
        counted as still failing. Whether a violation COMMITTED (earlier
        items' resolutions survived) or ROLLED BACK (they were undone) is
        told apart by Connection-level ``commit``/``rollback`` events on this
        session's own connection, which fire only for real transaction ends,
        never for the per-item SAVEPOINTs. Row visibility is NOT usable for
        this: under the production posture (app role + transaction-local
        tenant GUC) the COMMIT drops the GUC, after which RLS hides every
        row from the session whether the callback committed or rolled back.
        A resolution UPDATE that matches 0 rows (e.g. the GUC is gone) is
        counted as still failing, never as replayed.
        """
        if not dlq_ids:
            return ReplayResult(0, 0, 0, [])

        entries = await self._fetch_by_ids(dlq_ids)
        if not entries:
            return ReplayResult(0, 0, 0, [])

        # Capture the caller's tenant GUC once, before the first replay_fn can
        # drop it (a committing callback ends the transaction, which releases
        # a transaction-local GUC). The bump below re-binds ONLY this value;
        # it never re-reads tenant data, which is invisible once the GUC is
        # gone (FORCE RLS filters a re-SELECT, so such a lookup would return
        # None and the bump would silently no-op under the production
        # posture).
        try:
            # Own SAVEPOINT: any caught SQL error without one would abort the
            # transaction (25P02) and lose the whole batch's COMMIT.
            async with self.db.begin_nested():
                batch_tenant: str | None = (
                    await self.db.execute(
                        text("SELECT current_setting('app.tenant_id', true)")
                    )
                ).scalar_one_or_none()
        except Exception:
            batch_tenant = None
        if batch_tenant is None:
            # GUC-less session: use the entries' tenant instead. Every entry
            # was just read under the caller's own visibility scope, so it
            # carries the caller's tenant; the assert below keeps the batch
            # homogeneous.
            batch_tenant = str(entries[0].tenant_id)
            for entry in entries:
                assert str(entry.tenant_id) == batch_tenant
        replayed = 0
        still_failing = 0
        skipped = 0
        errors: list[str] = []
        # Entries counted as replayed whose resolution is not yet known to be
        # durable: a violating callback's ROLLBACK undoes them (still failing
        # after all), its COMMIT makes them durable (stay counted).
        pending_ids: list[UUID] = []
        ended: list[str] = []
        # Capture the tenant GUC at batch start: if it was set (non-empty) and
        # a prior item's commit dropped it, re-bind it for later items. If it
        # was never set (empty), do NOT re-bind: the caller intentionally runs
        # GUC-less and expects RLS to hide rows.
        initial_guc: str | None = None
        try:
            initial_guc = cast(
                "str | None",
                (
                    await self.db.execute(
                        text("SELECT current_setting('app.tenant_id', true)")
                    )
                ).scalar_one_or_none(),
            )
        except Exception:
            initial_guc = None
        # Only re-bind if the GUC was actually set at batch start.
        guc_was_set = bool(initial_guc)
        # True when the prior item's replay_fn raised (not just committed):
        # in that case the savepoint was rolled back and the GUC re-bind is
        # needed for the next item. If the prior item committed without
        # raising, the GUC loss is expected and we do NOT re-bind.
        prior_raised = False

        def _on_commit(_conn: object) -> None:
            ended.append("commit")
            pending_ids.clear()  # everything resolved so far survived

        def _on_rollback(_conn: object) -> None:
            nonlocal replayed, still_failing
            ended.append("rollback")
            # The violating callback rolled the session back, so every
            # resolution still pending is undone. The violating entry itself
            # is reported under its own error line by the loop, so it is left
            # out here to avoid a double line; the undone earlier items are
            # reported under the "undone by session rollback" note that ties
            # them to the callback's ROLLBACK.
            for undone in pending_ids:
                replayed -= 1
                still_failing += 1
                errors.append(f"{undone}: replay undone by session rollback")
            pending_ids.clear()

        conn = (await self.db.connection()).sync_connection
        event.listen(conn, "commit", _on_commit)
        event.listen(conn, "rollback", _on_rollback)
        try:
            for entry in entries:
                if not entry.replayable:
                    skipped += 1
                    continue
                ended.clear()
                # Per-item SAVEPOINT: an aborted PostgreSQL transaction (25P02)
                # from a failed replay would poison every later item in this
                # batch, so roll the item back to the savepoint and continue.
                # replay_fn must not commit: a commit inside the savepoint
                # would defeat it.
                #
                # Two violation paths:
                # 1. session.commit()/rollback() inside replay_fn: fires a
                #    Connection-level event (recorded in ``ended``), and the
                #    savepoint-gone check below catches it.
                # 2. raw SQL COMMIT/ROLLBACK inside replay_fn: fires NO
                #    Connection event, but desyncs the session's internal
                #    transaction bookkeeping. The ``begin_nested()`` aenter
                #    autobegins a new transaction and creates a savepoint,
                #    but the aexit fails with NoActiveSQLTransactionError
                #    because the session still references the old (gone)
                #    transaction. Catch that error and treat it as a
                #    violation.
                #
                # Tenant GUC: a committing replay_fn ends the session's
                # transaction, which drops a transaction-local GUC and, under
                # FORCE RLS, would hide the entry from the resolution UPDATE
                # (0 rows) and from the retry-count bump. Re-bind the captured
                # batch tenant inside the item's SAVEPOINT (same transaction
                # as the resolution) ONLY when it is missing. There is
                # deliberately NO restore to the prior (empty) state: that
                # would clear the GUC again for later items whose resolution
                # must still see the batch's rows (C-1).
                savepoint_violation = False
                replay_fn_raised = False
                savepoint_ok = False
                try:
                    async with self.db.begin_nested() as savepoint:
                        try:
                            await replay_fn(entry)
                        except Exception:
                            replay_fn_raised = True
                            raise
                        # Path 1: session.commit()/rollback() inside
                        # replay_fn: the savepoint is gone on the DB side
                        # AND in SQLAlchemy's state.
                        if self.db.get_nested_transaction() is not savepoint:
                            savepoint_violation = True
                            raise RuntimeError(
                                "replay_fn must not commit or roll back the session"
                            )
                    # Path 2: raw SQL COMMIT/ROLLBACK inside replay_fn: the
                    # savepoint is gone on the DB side, but SQLAlchemy's
                    # state is desynced (get_nested_transaction() IS
                    # savepoint). The aexit above would have failed with
                    # NoActiveSQLTransactionError if the savepoint was
                    # destroyed. If we reach here, the savepoint survived.
                    savepoint_ok = True
                except Exception as exc:
                    prior_raised = replay_fn_raised
                    if (
                        not ended
                        and not savepoint_violation
                        and "NoActiveSQLTransaction" in str(exc)
                    ):
                        # Raw-SQL COMMIT/ROLLBACK violation: the callback
                        # ended the session's transaction via raw SQL (no
                        # Connection event fired), and the savepoint release
                        # failed because the transaction is gone. The
                        # visibility recount is the fallback for undoing
                        # earlier items' resolutions (best-effort; under RLS
                        # it is a no-op once the tenant GUC is gone).
                        undone_ids = await self._undone_replays(pending_ids)
                        for undone in undone_ids:
                            replayed -= 1
                            still_failing += 1
                            errors.append(
                                f"{undone}: replay undone by session rollback"
                            )
                        pending_ids = [
                            i for i in pending_ids if i not in undone_ids
                        ]
                        errors.append(
                            f"{entry.id}: replay_fn must not commit or roll "
                            "back the session"
                        )
                        still_failing += 1
                    elif savepoint_violation or (
                        ended and ended[-1] in ("commit", "rollback")
                    ):
                        # The savepoint-gone check or a Connection event
                        # identified this as a violation.
                        still_failing += 1
                        if savepoint_violation:
                            # The savepoint-gone check raised the RuntimeError
                            # with the "must not commit" message; name the
                            # entry under that message.
                            errors.append(
                                f"{entry.id}: {exc}"
                            )
                        else:
                            # Connection event fired (session.commit/rollback):
                            # the _on_commit/_on_rollback handlers already
                            # accounted for pending_ids. Name the violator.
                            errors.append(
                                f"{entry.id}: replay_fn must not commit or "
                                "roll back the session"
                            )
                    else:
                        still_failing += 1
                        errors.append(f"{entry.id}: {exc}")
                    # Bump the retry count for the failed entry.
                    try:
                        async with self.db.begin_nested():
                            await self._bump_retry_count(
                                entry_id=entry.id,
                                error=exc,
                                batch_tenant=batch_tenant,
                            )
                    except Exception:
                        logger.warning(
                            "dlq_retry_bump_failed entry_id=%s", str(entry.id)
                        )
                else:
                    # Capture whether the prior item raised BEFORE resetting
                    # prior_raised: the resolution re-bind below needs to
                    # know if the prior item's replay_fn raised (not just
                    # committed).
                    prior_item_raised = prior_raised
                    prior_raised = False
                    if savepoint_ok:
                        # The savepoint survived: mark the entry as resolved.
                        # Re-bind the tenant GUC if it was lost (e.g. by a
                        # prior item's committing replay_fn that raised), so
                        # the resolution UPDATE sees this batch's rows under
                        # FORCE RLS. Scoped to this savepoint: restore the
                        # prior state afterwards so later items see the
                        # post-violation GUC state (empty).
                        prior_resolve_guc: str | None = None
                        resolve_guc_rebound = False
                        try:
                            prior_resolve_guc = cast(
                                "str | None",
                                (
                                    await self.db.execute(
                                        text(
                                            "SELECT current_setting('app.tenant_id', true)"
                                        )
                                    )
                                ).scalar_one_or_none(),
                            )
                        except Exception:
                            prior_resolve_guc = None
                        if (
                            guc_was_set
                            and prior_item_raised
                            and not prior_resolve_guc
                            and batch_tenant is not None
                        ):
                            try:
                                await self.db.execute(
                                    text("SELECT set_config('app.tenant_id', :t, true)"),
                                    {"t": batch_tenant},
                                )
                                resolve_guc_rebound = True
                            except Exception:
                                logger.warning(
                                    "dlq_replay_resolve_guc_rebind_failed "
                                    "entry_id=%s", str(entry.id)
                                )
                        try:
                            rowcount = await self._mark_resolved(
                                entry_id=entry.id,
                                resolution_note="replayed via DLQ.replay",
                            )
                            if rowcount != 1:
                                # The UPDATE matched no row: the entry is NOT
                                # resolved (e.g. a violating callback's COMMIT
                                # dropped the transaction-local tenant GUC and
                                # RLS now hides the row). Never count it replayed.
                                still_failing += 1
                                errors.append(
                                    f"{entry.id}: replay resolution matched "
                                    "0 rows (tenant GUC lost or row vanished)"
                                )
                            else:
                                replayed += 1
                                pending_ids.append(entry.id)
                        except Exception as resolve_exc:
                            still_failing += 1
                            errors.append(f"{entry.id}: {resolve_exc}")
                        finally:
                            if resolve_guc_rebound:
                                try:
                                    if prior_resolve_guc is None:
                                        await self.db.execute(
                                            text("SELECT set_config('app.tenant_id', '', true)")
                                        )
                                    else:
                                        await self.db.execute(
                                            text("SELECT set_config('app.tenant_id', :t, true)"),
                                            {"t": prior_resolve_guc},
                                        )
                                except Exception:
                                    logger.warning(
                                        "dlq_replay_resolve_guc_restore_failed "
                                        "entry_id=%s", str(entry.id)
                                    )
        finally:
            event.remove(conn, "commit", _on_commit)
            event.remove(conn, "rollback", _on_rollback)

        return ReplayResult(
            replayed=replayed,
            still_failing=still_failing,
            skipped_unreplayable=skipped,
            errors=errors,
        )

    async def _undone_replays(self, replayed_ids: list[UUID]) -> list[UUID]:
        """Ids among ``replayed_ids`` whose resolution is not visible now.

        Fallback for the rare case where ``replay_fn`` ended the session's
        transaction without a Connection-level COMMIT/ROLLBACK event (raw
        SQL): if it rolled back, the earlier ``_mark_resolved`` writes are
        gone and those items never really replayed. A read failure keeps the
        counts as-is (conservative: never under-report a violation we cannot
        confirm). Under an RLS-bound session this is only best effort (the
        lost tenant GUC hides rows either way); the Connection events are
        the primary, posture-independent signal.
        """
        if not replayed_ids:
            return []
        try:
            # Own SAVEPOINT: a SQL error here without one would leave the
            # autobegun transaction aborted (25P02) and poison every later
            # item and the batch's COMMIT.
            async with self.db.begin_nested():
                result = await self.db.execute(
                    text(
                        "SELECT id FROM agent_action_dlq "
                        "WHERE id = ANY(CAST(:ids AS uuid[])) "
                        "  AND resolved_at IS NOT NULL"
                    ),
                    {"ids": [str(i) for i in replayed_ids]},
                )
                resolved = {UUID(str(row[0])) for row in result.fetchall()}
        except Exception:
            logger.warning("dlq_replay_recount_failed ids=%s", len(replayed_ids))
            return []
        return [i for i in replayed_ids if i not in resolved]

    async def mark_unreplayable(
        self,
        *,
        entry_id: UUID,
        reason: str,
    ) -> None:
        await self.db.execute(
            text(
                """
                UPDATE agent_action_dlq
                SET replayable = FALSE,
                    resolution_note = :note
                WHERE id = CAST(:id AS uuid)
                """
            ),
            {"id": str(entry_id), "note": reason[:1024]},
        )

    async def _fetch_by_ids(self, ids: list[UUID]) -> list[DLQEntry]:
        result = await self.db.execute(
            text(
                """
                SELECT id, original_action_event_id, agent_slug, tenant_id,
                       error, error_class, retry_count, last_attempted_at,
                       payload, replayable
                FROM agent_action_dlq
                WHERE id = ANY(CAST(:ids AS uuid[]))
                  AND resolved_at IS NULL
                """
            ),
            {"ids": [str(i) for i in ids]},
        )
        rows = result.mappings().all()
        return [
            DLQEntry(
                id=UUID(str(row["id"])),
                original_action_event_id=UUID(str(row["original_action_event_id"])),
                agent_slug=str(row["agent_slug"]),
                tenant_id=UUID(str(row["tenant_id"])),
                error=str(row["error"]),
                error_class=ErrorClass(row["error_class"]),
                retry_count=int(row["retry_count"]),
                last_attempted_at=row["last_attempted_at"],
                payload=(
                    row["payload"]
                    if isinstance(row["payload"], dict)
                    else json.loads(row["payload"])
                ),
                replayable=bool(row["replayable"]),
            )
            for row in rows
        ]

    async def _mark_resolved(
        self,
        *,
        entry_id: UUID,
        resolution_note: str,
    ) -> int:
        """Mark one entry resolved; return the rows the UPDATE matched.

        A 0 rowcount means the entry was NOT resolved (RLS hid the row, e.g.
        after a violating callback's COMMIT dropped the transaction-local
        tenant GUC, or the row is gone). Callers must not count it replayed.
        """
        result = await self.db.execute(
            text(
                """
                UPDATE agent_action_dlq
                SET resolved_at = now(),
                    resolution_note = :note
                WHERE id = CAST(:id AS uuid)
                """
            ),
            {"id": str(entry_id), "note": resolution_note[:1024]},
        )
        # An UPDATE statement yields a CursorResult; rowcount is the number
        # of rows the policy-visible UPDATE actually matched.
        return int(cast("CursorResult[Any]", result).rowcount or 0)

    async def _bump_retry_count(
        self,
        *,
        entry_id: UUID,
        error: BaseException,
        batch_tenant: str,
    ) -> None:
        rowcount = await self._bump_retry_count_once(
            entry_id=entry_id, error=error
        )
        if rowcount != 1:
            # The UPDATE matched no row: the session's tenant GUC is gone
            # (a violating callback's COMMIT dropped the transaction-local
            # setting) and RLS now hides the row. Re-bind ONLY the tenant
            # the caller captured before the batch started (never a value
            # read from row data: FORCE RLS filters that read once the GUC
            # is gone, so it would return None and the bump would no-op
            # silently). Restore the prior GUC value afterwards so the
            # rebound does not outlive this bookkeeping statement.
            prior_guc: str | None
            try:
                # Own SAVEPOINT (MED-3): a caught SQL error without one
                # would abort the transaction (25P02).
                async with self.db.begin_nested():
                    prior_guc = cast(
                        "str | None",
                        (
                            await self.db.execute(
                                text("SELECT current_setting('app.tenant_id', true)")
                            )
                        ).scalar_one_or_none(),
                    )
            except Exception:
                logger.warning("dlq_retry_bump_prior_guc_read_failed entry_id=%s", entry_id)
                prior_guc = None
            try:
                await self.db.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": batch_tenant},
                )
                rowcount = await self._bump_retry_count_once(
                    entry_id=entry_id, error=error
                )
            finally:
                # Restore the prior GUC (transaction-local, so it dies with
                # the batch's transaction anyway). Deliberately NOT in its
                # own savepoint: the bump's savepoint already committed, and
                # a savepoint here would commit the very GUC restore we are
                # writing. A failure here only leaves the batch tenant bound
                # for the rest of the batch's transaction, which is the
                # caller's own tenant; the entry id is logged, never data.
                try:
                    if prior_guc is None:
                        await self.db.execute(
                            text("SELECT set_config('app.tenant_id', '', true)")
                        )
                    else:
                        await self.db.execute(
                            text("SELECT set_config('app.tenant_id', :t, true)"),
                            {"t": prior_guc},
                        )
                except Exception:
                    logger.warning(
                        "dlq_retry_bump_guc_restore_failed entry_id=%s", entry_id
                    )
        if rowcount != 1:
            # Still no match: the row is not visible to this role at all
            # (RLS-bound session, wrong tenant, or the row is gone). Log the
            # id only, never the row's payload; the entry stays pending and
            # the next drain retries it.
            logger.warning(
                "dlq_retry_bump_no_match entry_id=%s", str(entry_id)
            )

    async def _bump_retry_count_once(
        self,
        *,
        entry_id: UUID,
        error: BaseException,
    ) -> int:
        result = await self.db.execute(
            text(
                """
                UPDATE agent_action_dlq
                SET retry_count = retry_count + 1,
                    last_attempted_at = now(),
                    error = :error
                WHERE id = CAST(:id AS uuid)
                """
            ),
            {"id": str(entry_id), "error": str(error)[:8192]},
        )
        # An UPDATE statement yields a CursorResult; rowcount is the number
        # of rows the policy-visible UPDATE actually matched.
        return int(cast("CursorResult[Any]", result).rowcount or 0)
