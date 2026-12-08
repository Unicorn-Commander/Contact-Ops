from __future__ import annotations

import json
import uuid

import pytest

from contact_ops.agents.graph_sync.falkordb_client import GraphQueryResult
from contact_ops.agents.graph_sync.worker import (
    GraphOutboxRow,
    process_outbox_row,
    promote_to_dlq,
)


class FakeDB:
    def __init__(self) -> None:
        self.statements: list[tuple[str, dict]] = []
        # Keep the executable text() objects so tests can inspect their
        # bindparam type declarations, not just the rendered SQL string.
        self.executables: list[tuple[object, dict]] = []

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
async def test_process_outbox_row_marks_sent() -> None:
    db = FakeDB()
    client = FakeClient()
    assert await process_outbox_row(db=db, client=client, row=_row())
    assert client.queries
    assert any("status = 'sent'" in statement for statement, _ in db.statements)


@pytest.mark.asyncio
async def test_process_outbox_row_promotes_after_five_failures() -> None:
    db = FakeDB()
    client = FakeClient(fail=True)
    assert not await process_outbox_row(db=db, client=client, row=_row(attempts=4))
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


async def test_failure_bookkeeping_has_a_single_implementation(monkeypatch) -> None:
    """process_outbox_row and the savepoint wrapper share _record_row_failure."""
    from contact_ops.agents.graph_sync import worker

    calls: list[Exception] = []

    async def spy(*, db, row, exc):  # type: ignore[no-untyped-def]
        calls.append(exc)

    monkeypatch.setattr(worker, "_record_row_failure", spy)
    assert not await process_outbox_row(
        db=FakeDB(), client=FakeClient(fail=True), row=_row()
    )
    assert len(calls) == 1
