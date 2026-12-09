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

# SQLSTATE 25P01: no_active_sql_transaction. PostgreSQL raises it for a
# RELEASE/ROLLBACK TO SAVEPOINT issued after the transaction ended.
_NO_ACTIVE_SQL_TRANSACTION = "25P01"
# SQLSTATE 3B001: invalid_savepoint_specification. Raised when the savepoint
# is gone but a NEW transaction is open (raw ``COMMIT; BEGIN``).
_INVALID_SAVEPOINT = "3B001"


def _sqlstates(exc: BaseException) -> set[str]:
    """SQLSTATE codes carried by ``exc`` (checked by code, not text)."""
    orig = getattr(exc, "orig", None)
    codes: set[str] = set()
    for candidate in (exc, orig, getattr(orig, "__cause__", None), exc.__cause__):
        code = getattr(candidate, "sqlstate", None) or getattr(
            candidate, "pgcode", None
        )
        if code:
            codes.add(str(code))
    return codes


def _is_no_active_transaction(exc: BaseException) -> bool:
    """True when ``exc`` carries SQLSTATE 25P01."""
    return _NO_ACTIVE_SQL_TRANSACTION in _sqlstates(exc)


def _is_invalid_savepoint(exc: BaseException) -> bool:
    """True when ``exc`` carries SQLSTATE 3B001."""
    return _INVALID_SAVEPOINT in _sqlstates(exc)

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
        commit or roll back the session (``session.commit()``/``rollback()``
        or raw-SQL ``COMMIT``/``ROLLBACK``): that would release the savepoint
        and every earlier item with it.

        Stop-batch policy: the first such violation ends the batch.
        - The violator is reported "replay_fn must not commit or roll back
          the session" and counted still failing.
        - Every remaining replayable item is reported still failing and its
          ``replay_fn`` is never called.
        - No further resolution is written. The violator's retry count is
          bumped (re-binding the caller's captured tenant if the violation
          dropped the transaction-local GUC), except after a raw-SQL
          violation, where the session's transaction state is unknown and
          nothing more is written.

        Whether a violation COMMITTED (earlier items' resolutions survived)
        or ROLLED BACK (they were undone) is told apart by Connection-level
        ``commit``/``rollback`` events on this session's own connection,
        which fire only for real transaction ends, never for the per-item
        SAVEPOINTs. Raw SQL fires no event; there a GUC-less session uses a
        visibility recount, and an RLS-bound session (tenant GUC set) reports
        the earlier items "outcome unknown (raw-SQL transaction end)". A
        resolution UPDATE that matches 0 rows is counted as still failing,
        never as replayed. Items are processed in ``dlq_ids`` order.
        """
        if not dlq_ids:
            return ReplayResult(0, 0, 0, [])

        entries = await self._fetch_by_ids(dlq_ids)
        if not entries:
            return ReplayResult(0, 0, 0, [])

        # Capture the caller's tenant GUC once, before the first replay_fn can
        # drop it (a committing callback ends the transaction, which releases
        # a transaction-local GUC). The retry-count bump re-binds ONLY this
        # value; it never re-reads tenant data, which is invisible once the
        # GUC is gone (FORCE RLS filters a re-SELECT, so such a lookup would
        # return None and the bump would silently no-op under the production
        # posture). A GUC-less session (no tenant bound, empty or never set)
        # leaves this None; the bump then falls back to the tenant of the
        # entry it is bumping, a row this session already read under its own
        # visibility, so a cross-tenant admin batch needs no single tenant.
        batch_tenant: str | None = None
        try:
            # Own SAVEPOINT: any caught SQL error without one would abort the
            # transaction (25P02) and lose the whole batch's COMMIT.
            async with self.db.begin_nested():
                guc_value = (
                    await self.db.execute(
                        text("SELECT current_setting('app.tenant_id', true)")
                    )
                ).scalar_one_or_none()
            batch_tenant = str(guc_value) if guc_value else None
        except Exception:
            logger.warning("dlq_replay_batch_guc_read_failed")
            batch_tenant = None
        replayed = 0
        still_failing = 0
        skipped = 0
        errors: list[str] = []
        # Entries counted as replayed whose resolution is not yet known to be
        # durable: a violating callback's ROLLBACK undoes them (still failing
        # after all), its COMMIT makes them durable (stay counted).
        pending_ids: list[UUID] = []
        ended: list[str] = []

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
        # Stop-batch policy: the first replay_fn violation (session commit or
        # rollback, or raw-SQL COMMIT/ROLLBACK) ends the batch. Every later
        # item is reported still failing and its replay_fn is never called,
        # so no later item runs against a session whose transaction and
        # tenant GUC state the violator changed, and none is closed on the
        # strength of a replay that saw different rows than its siblings.
        stopped = False
        try:
            for entry in entries:
                if not entry.replayable:
                    skipped += 1
                    continue
                if stopped:
                    still_failing += 1
                    errors.append(
                        f"{entry.id}: not replayed, batch stopped after a "
                        "replay_fn violation"
                    )
                    continue
                ended.clear()
                # Per-item SAVEPOINT: an aborted PostgreSQL transaction (25P02)
                # from a failed replay would poison every later item in this
                # batch, so roll the item back to the savepoint and continue.
                #
                # Violation paths:
                # 1. session.commit()/rollback() inside replay_fn: fires a
                #    Connection-level event (recorded in ``ended``), and the
                #    savepoint-gone check below catches it.
                # 2. raw SQL COMMIT/ROLLBACK inside replay_fn: fires NO
                #    Connection event, but desyncs the session's internal
                #    transaction bookkeeping. The savepoint release then
                #    fails with SQLSTATE 25P01 (no active SQL transaction),
                #    which is treated as a violation.
                savepoint_violation = False
                savepoint_ok = False
                try:
                    async with self.db.begin_nested() as savepoint:
                        await replay_fn(entry)
                        # Path 1: the savepoint is gone on the DB side AND in
                        # SQLAlchemy's state.
                        if self.db.get_nested_transaction() is not savepoint:
                            savepoint_violation = True
                            raise RuntimeError(
                                "replay_fn must not commit or roll back the session"
                            )
                    savepoint_ok = True
                except Exception as exc:
                    raw_violation = (
                        not ended
                        and not savepoint_violation
                        and (
                            _is_no_active_transaction(exc)
                            or _is_invalid_savepoint(exc)
                        )
                    )
                    # 3B001: raw ``COMMIT; BEGIN`` left the server in a NEW
                    # (now aborted by the failed RELEASE) transaction, so no
                    # read is possible: earlier items' outcome is unknown.
                    recount_possible = not _is_invalid_savepoint(exc)
                    event_violation = bool(
                        ended and ended[-1] in ("commit", "rollback")
                    )
                    if raw_violation:
                        # The callback ended the session's transaction via raw
                        # SQL (no Connection event fired), so whether earlier
                        # items' resolutions survived is not known from
                        # events. Without a tenant GUC (batch_tenant None) the
                        # visibility recount is a reliable read of them. Under
                        # an RLS-bound session the GUC is gone after the
                        # transaction end, the recount would see 0 rows and
                        # report durable work as undone, so those items are
                        # reported "outcome unknown" instead.
                        if batch_tenant is None and recount_possible:
                            undone_ids = await self._undone_replays(pending_ids)
                            undone_note = "replay undone by session rollback"
                        else:
                            undone_ids = list(pending_ids)
                            undone_note = (
                                "replay outcome unknown (raw-SQL transaction end)"
                            )
                        for undone in undone_ids:
                            replayed -= 1
                            still_failing += 1
                            errors.append(f"{undone}: {undone_note}")
                        pending_ids = [i for i in pending_ids if i not in undone_ids]
                    if raw_violation or event_violation or savepoint_violation:
                        still_failing += 1
                        errors.append(
                            f"{entry.id}: replay_fn must not commit or roll "
                            "back the session"
                        )
                        stopped = True
                    else:
                        still_failing += 1
                        errors.append(f"{entry.id}: {exc}")
                    if raw_violation:
                        # The session's transaction bookkeeping is out of sync
                        # with the server: write nothing more. The violator's
                        # retry count is not bumped; the entry stays pending
                        # for the next drain.
                        continue
                    # Bump the retry count for the failed entry.
                    try:
                        async with self.db.begin_nested():
                            await self._bump_retry_count(
                                entry_id=entry.id,
                                error=exc,
                                rebind_tenant=batch_tenant or str(entry.tenant_id),
                            )
                    except Exception:
                        logger.warning(
                            "dlq_retry_bump_failed entry_id=%s", str(entry.id)
                        )
                else:
                    if savepoint_ok:
                        # The savepoint survived: mark the entry as resolved,
                        # in its OWN savepoint. A SQL error here (swallowed
                        # below) would otherwise leave the transaction
                        # aborted (25P02); the caller's COMMIT would then
                        # silently become a ROLLBACK and every earlier item
                        # would be lost while the result claims it replayed.
                        resolve_exc: Exception | None = None
                        rowcount = 0
                        try:
                            async with self.db.begin_nested():
                                rowcount = await self._mark_resolved(
                                    entry_id=entry.id,
                                    resolution_note="replayed via DLQ.replay",
                                )
                        except Exception as exc_resolve:
                            resolve_exc = exc_resolve
                        if resolve_exc is not None:
                            # Failed like any other item: record it and bump
                            # the retry count (own savepoint, as above).
                            still_failing += 1
                            errors.append(f"{entry.id}: {resolve_exc}")
                            try:
                                async with self.db.begin_nested():
                                    await self._bump_retry_count(
                                        entry_id=entry.id,
                                        error=resolve_exc,
                                        rebind_tenant=batch_tenant or str(entry.tenant_id),
                                    )
                            except Exception:
                                logger.warning(
                                    "dlq_retry_bump_failed entry_id=%s",
                                    str(entry.id),
                                )
                        elif rowcount != 1:
                            # The UPDATE matched no row: the entry is NOT
                            # resolved (RLS hides the row or it vanished).
                            # Never count it replayed.
                            still_failing += 1
                            errors.append(
                                f"{entry.id}: replay resolution matched "
                                "0 rows (tenant GUC lost or row vanished)"
                            )
                        else:
                            replayed += 1
                            pending_ids.append(entry.id)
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
        confirm). Only valid for a session WITHOUT a tenant GUC: under an
        RLS-bound session the GUC is gone after the transaction end, so this
        read sees 0 rows and would report durable work as undone; ``replay``
        does not call it there and reports "outcome unknown" instead.
        """
        if not replayed_ids:
            return []
        try:
            # Deliberately NO savepoint here: this only runs after a raw-SQL
            # COMMIT/ROLLBACK, when the server is outside any transaction
            # block (SAVEPOINT would fail with 25P01) while SQLAlchemy still
            # believes it is inside one. A plain read in that state cannot
            # leave an aborted transaction behind.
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
                ORDER BY array_position(CAST(:ids AS uuid[]), id)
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
        rebind_tenant: str,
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
                    {"t": rebind_tenant},
                )
                rowcount = await self._bump_retry_count_once(
                    entry_id=entry_id, error=error
                )
            finally:
                # Restore the prior GUC so the re-bind never outlives this
                # one bookkeeping statement. Each statement runs in its own
                # SAVEPOINT so a failed restore cannot abort the batch's
                # transaction (25P02); the SET itself is not undone by the
                # savepoint RELEASE. A failure here only leaves the caller's
                # own tenant bound for the rest of the transaction (it is
                # transaction-local); the entry id is logged, never data.
                try:
                    async with self.db.begin_nested():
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
