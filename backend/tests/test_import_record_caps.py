"""CNT-SC-4: imports over 10 000 rows/cards are refused before any row is written."""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from contact_ops.api import import_csv as import_csv_api
from contact_ops.api import import_vcard as import_vcard_api
from contact_ops.main import app
from contact_ops.mcp.registry import MCPContext
from contact_ops.services import import_propose
from contact_ops.services.csv_import import (
    MAX_CSV_RECORDS,
    CSVImportTooManyRecordsError,
    propose_csv_import,
)
from contact_ops.services.vcard_import import (
    MAX_VCARD_RECORDS,
    VCardImportTooManyRecordsError,
    propose_vcard_import,
)

TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

GOOGLE_HEADER = "First Name,Last Name,E-mail 1 - Value,Labels\n"
VCARD_BLOCK = "BEGIN:VCARD\nVERSION:3.0\nFN:{name}\nEMAIL:{email}\nEND:VCARD\n"


def _ctx() -> MCPContext:
    return MCPContext(
        tenant_id=TENANT_ID,
        user_id="user-1",
        actor_chain={"sub": "user-1"},
        human_authority="user-1",
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test-request",
        claims={
            "sub": "user-1",
            "tenant_id": str(TENANT_ID),
            "realm_access": {"roles": ["STAFF"]},
            "scope": "person:write person:bulk",
        },
    )


def _google_csv(rows: int) -> str:
    body = "".join(
        f"Person{i},Fictional,person{i}@example.com,Friends\n" for i in range(rows)
    )
    return GOOGLE_HEADER + body


def _vcard_text(cards: int) -> str:
    return "".join(
        VCARD_BLOCK.format(name=f"Person{i} Fictional", email=f"person{i}@example.com")
        for i in range(cards)
    )


def _install_noop_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    from contact_ops.services import agents

    async def _noop_pipeline(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(agents, "run_dedup_agent", _noop_pipeline)
    monkeypatch.setattr(agents, "run_quality_filter", _noop_pipeline)
    monkeypatch.setattr(agents, "run_confidence_approver", _noop_pipeline)


def _rest_client_with_import_role(
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    """A TestClient whose standalone identity carries the import role + scopes.

    Mirrors the identity grant in tests/test_import_vcard.py so the REST
    endpoint's RBAC passes and the test reaches the record-count cap. The
    session maker is left alone: the over-cap file is refused during parse,
    before the endpoint touches the database, so no real write happens.
    """
    from contact_ops.core.config import get_settings
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    original = JWTValidationMiddleware._standalone_claims

    def _claims_with_import_role(self: Any) -> dict:
        claims = original(self)
        claims["realm_access"] = {"roles": ["STAFF"]}
        claims["scope"] = "person:write person:bulk"
        return claims

    monkeypatch.setattr(
        JWTValidationMiddleware, "_standalone_claims", _claims_with_import_role
    )
    monkeypatch.setattr(get_settings(), "STANDALONE_MODE", True)
    return TestClient(app)


class _FakeSession:
    """A stand-in for AsyncSession that never touches a database.

    The over-cap import is refused during parse, before the endpoint writes
    anything, so execute/commit/rollback are all no-ops. The point of the fake
    is to let the endpoint's `async with` open, run the (raising) parse, and
    roll back, without a real Postgres connection.
    """

    async def execute(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


def _session_factory() -> Any:
    def _context() -> _FakeSession:
        return _FakeSession()

    return _context


def test_rest_csv_over_the_cap_is_413(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _rest_client_with_import_role(monkeypatch)
    _patch_sessions(monkeypatch)
    response = client.post(
        "/import/csv",
        files={"file": ("huge.csv", _google_csv(MAX_CSV_RECORDS + 1).encode(), "text/csv")},
        data={"dry_run": "true"},
    )
    assert response.status_code == 413
    assert "10000" in response.json()["detail"]


def test_rest_vcard_over_the_cap_is_413(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _rest_client_with_import_role(monkeypatch)
    _patch_sessions(monkeypatch)
    response = client.post(
        "/import/vcard",
        files={"file": ("huge.vcf", _vcard_text(MAX_VCARD_RECORDS + 1).encode(), "text/vcard")},
        data={"dry_run": "true"},
    )
    assert response.status_code == 413
    assert "10000" in response.json()["detail"]


def _patch_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _session_factory()
    monkeypatch.setattr(import_csv_api, "async_session_maker", factory)
    monkeypatch.setattr(import_csv_api, "audit_session_maker", factory)
    monkeypatch.setattr(import_vcard_api, "async_session_maker", factory)
    monkeypatch.setattr(import_vcard_api, "audit_session_maker", factory)


def _fake_emit_bound(emitted: list[str]) -> Any:
    async def _fake_emit(**kwargs: Any) -> uuid.UUID:
        emitted.append(kwargs["record"].display_name)
        return uuid.uuid4()

    return _fake_emit


async def _empty_index(_ctx: Any) -> tuple[dict[str, uuid.UUID], dict[str, uuid.UUID]]:
    return {}, {}


@pytest.mark.asyncio
async def test_csv_at_the_cap_imports_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_CSV_RECORDS == 10_000
    assert MAX_CSV_RECORDS == MAX_VCARD_RECORDS
    emitted: list[str] = []
    _install_noop_pipeline(monkeypatch)
    monkeypatch.setattr(import_propose, "emit_person_create_proposal", _fake_emit_bound(emitted))
    monkeypatch.setattr(import_propose, "_load_existing_index", _empty_index)

    result = await propose_csv_import(ctx=_ctx(), csv_text=_google_csv(MAX_CSV_RECORDS))

    assert result.parsed_count == MAX_CSV_RECORDS
    assert result.proposed_count == MAX_CSV_RECORDS
    assert len(emitted) == MAX_CSV_RECORDS


@pytest.mark.asyncio
async def test_csv_just_over_the_cap_is_refused_before_any_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_CSV_RECORDS == 10_000
    emitted: list[str] = []
    _install_noop_pipeline(monkeypatch)
    monkeypatch.setattr(import_propose, "emit_person_create_proposal", _fake_emit_bound(emitted))
    monkeypatch.setattr(import_propose, "_load_existing_index", _empty_index)

    with pytest.raises(CSVImportTooManyRecordsError):
        await propose_csv_import(ctx=_ctx(), csv_text=_google_csv(MAX_CSV_RECORDS + 1))

    assert emitted == []


@pytest.mark.asyncio
async def test_vcard_at_the_cap_imports_every_card(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_VCARD_RECORDS == 10_000
    emitted: list[str] = []
    _install_noop_pipeline(monkeypatch)
    monkeypatch.setattr(import_propose, "emit_person_create_proposal", _fake_emit_bound(emitted))
    monkeypatch.setattr(import_propose, "_load_existing_index", _empty_index)

    result = await propose_vcard_import(ctx=_ctx(), vcard_text=_vcard_text(MAX_VCARD_RECORDS))

    assert result.parsed_count == MAX_VCARD_RECORDS
    assert result.proposed_count == MAX_VCARD_RECORDS
    assert len(emitted) == MAX_VCARD_RECORDS


@pytest.mark.asyncio
async def test_vcard_just_over_the_cap_is_refused_before_any_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert MAX_VCARD_RECORDS == 10_000
    emitted: list[str] = []
    _install_noop_pipeline(monkeypatch)
    monkeypatch.setattr(import_propose, "emit_person_create_proposal", _fake_emit_bound(emitted))
    monkeypatch.setattr(import_propose, "_load_existing_index", _empty_index)

    with pytest.raises(VCardImportTooManyRecordsError):
        await propose_vcard_import(ctx=_ctx(), vcard_text=_vcard_text(MAX_VCARD_RECORDS + 1))

    assert emitted == []
