from __future__ import annotations

import json
import uuid

import pytest

from contact_ops.agents.graph_sync.falkordb_client import GraphQueryResult
from contact_ops.agents.graph_sync.worker import (
    GraphOutboxRow,
    _process_row_with_savepoint,
    promote_to_dlq,
)


class _FakeSavepoint:
    def __init__(self, db: FakeDB) -> None:
        self.db = db

    async def __aenter__(self) -> _FakeSavepoint:
        self.db.savepoints_opened += 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:  # type: ignore[no-untyped-def]
        if exc_type is not None:
            self.db.savepoints_rolled_back += 1
        return False


class FakeDB:
    def __init__(self) -> None:
        self.savepoints_opened = 0
        self.savepoints_rolled_back = 0
        self.statements: list[tuple[str, dict]] = []
        # Keep the executable text() objects so tests can inspect their
        # bindparam type declarations, not just the rendered SQL string.
        self.executables: list[tuple[object, dict]] = []

    def begin_nested(self) -> _FakeSavepoint:
        return _FakeSavepoint(self)

    async def execute(self, statement, params=None):  # type: ignore[no-untyped-def]
        self.statements.append((str(statement), params or {}))
        self.executables.append((statement, params or {}))


class FakeClient:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.queries: list[tuple[str, dict]] = []

    async def query(self, tenant_graph, cypher, params):  # type: ignore[no-untyped-def]
        if self.fail:
            raise RuntimeError("falkor down")
        self.queries.append((cypher, params))
        return GraphQueryResult(header=[], rows=[], statistics=[])


def _row(attempts: int = 0) -> GraphOutboxRow:
    return GraphOutboxRow(
        id=uuid.uuid4(),
        entity_kind="person",
        entity_id=uuid.uuid4(),
        op="upsert",
        payload={
            "id": str(uuid.uuid4()),
            "tenant_id": str(uuid.uuid4()),
            "display_name": "Aaron",
            "given_name": "Aaron",
            "family_name": None,
            "primary_email": None,
            "primary_phone": None,
            "linkedin_url": None,
            "updated_at": "2026-05-23T00:00:00Z",
            "confidence": 1.0,
            "provenance_event_id": None,
        },
        tenant_id=uuid.uuid4(),
        graph_name="contact_ops__aaron_personal",
        attempts=attempts,
    )


def _bound(params: dict, db: FakeDB, column: str) -> dict:
    """Apply the worker's own bindparam type declarations to the params dict.

    This mirrors what SQLAlchemy does on a real connection: a parameter with an
    explicit type (e.g. JSONB) has its Python value passed through the type's
    bind processor, while an untyped parameter is bound as-is.
    """
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

    executable, _ = next(
        (stmt, p) for stmt, p in db.executables if "INSERT INTO graph_sync_dlq" in str(stmt)
    )
    compiled = executable.compile(dialect=PGDialect_asyncpg())
    bound: dict[str, object] = {}
    for name, value in params.items():
        bind = compiled.binds.get(name)
        processor = bind.type.bind_processor(PGDialect_asyncpg()) if bind is not None else None
        bound[name] = processor(value) if processor is not None else value
    return bound


@pytest.mark.asyncio
async def test_savepoint_wrapper_marks_sent() -> None:
    db = FakeDB()
    client = FakeClient()
    assert await _process_row_with_savepoint(db=db, client=client, row=_row())
    assert db.savepoints_opened == 1 and db.savepoints_rolled_back == 0
    assert client.queries
    assert any("status = 'sent'" in statement for statement, _ in db.statements)


@pytest.mark.asyncio
async def test_savepoint_wrapper_promotes_after_five_failures() -> None:
    db = FakeDB()
    client = FakeClient(fail=True)
    assert not await _process_row_with_savepoint(
        db=db, client=client, row=_row(attempts=4)
    )
    # the apply savepoint rolled back; bookkeeping ran in its own savepoints
    assert db.savepoints_rolled_back == 1
    assert any("INSERT INTO graph_sync_dlq" in statement for statement, _ in db.statements)


@pytest.mark.asyncio
async def test_promote_to_dlq_binds_payload_as_jsonb_not_python_dict() -> None:
    """The DLQ payload column is jsonb; asyncpg must receive a str, not a dict.

    Binds the raw dict and asyncpg raises
    DataError("'dict' object has no attribute 'encode')` before the INSERT
    reaches Postgres, so the failure handler itself aborts and the row can
    never be retried or promoted. This test needs no database: it compiles the
    emitted statement with the asyncpg dialect and checks the value the driver
    would receive.
    """
    row = _row()
    db = FakeDB()
    await promote_to_dlq(db=db, row=row, error="current graph projection failed", attempts=5)
    statement, params = next(
        (s, p) for s, p in db.statements if "INSERT INTO graph_sync_dlq" in s
    )
    # Rebind through the worker's own text() object (str() would lose the
    # bindparam declarations) so JSONB binding applies before the check.
    bound = _bound(params, db, "payload")
    assert isinstance(bound["payload"], str)
    assert json.loads(bound["payload"]) == row.payload


@pytest.mark.asyncio
async def test_failure_bookkeeping_has_a_single_implementation(monkeypatch) -> None:
    """The savepoint wrapper delegates failure bookkeeping to _record_row_failure."""
    from contact_ops.agents.graph_sync import worker

    calls: list[Exception] = []

    async def spy(*, db, row, exc):  # type: ignore[no-untyped-def]
        calls.append(exc)

    monkeypatch.setattr(worker, "_record_row_failure", spy)
    assert not await _process_row_with_savepoint(
        db=FakeDB(), client=FakeClient(fail=True), row=_row()
    )
    assert len(calls) == 1 and "falkor down" in str(calls[0])


@pytest.mark.asyncio
async def test_dlq_promotion_failure_keeps_attempts_bump() -> None:
    """LOW-1 + CO-TXN-5-FU L1: a failing DLQ insert rolls back only its own
    savepoint, and the row is demoted back to 'pending' so the next drain
    retries it instead of stranding it with status 'dlq' and no DLQ entry."""

    class DlqFailingDB(FakeDB):
        async def execute(self, statement, params=None):  # type: ignore[no-untyped-def]
            if "INSERT INTO graph_sync_dlq" in str(statement):
                raise RuntimeError("dlq insert failed")
            await super().execute(statement, params)

    db = DlqFailingDB()
    assert not await _process_row_with_savepoint(
        db=db, client=FakeClient(fail=True), row=_row(attempts=4)
    )
    updates = [p for s, p in db.statements if "UPDATE graph_sync_outbox" in s]
    assert updates and updates[0]["attempts"] == 5
    # apply savepoint + promotion savepoint rolled back; the bump savepoint
    # and the demotion savepoint (status back to 'pending') did not
    assert db.savepoints_opened == 4 and db.savepoints_rolled_back == 2
    demotes = [
        (s, p)
        for s, p in db.statements
        if "UPDATE graph_sync_outbox" in s and "status = 'pending'" in s
    ]
    assert len(demotes) == 1 and demotes[0][1]["id"] == updates[0]["id"]
