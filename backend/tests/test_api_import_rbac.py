"""CNT-SEC-1: REST import endpoints must enforce RBAC like their MCP twins.

The MCP tools propose_csv_records / propose_vcard_records require STAFF role +
person:write + person:bulk scopes (and proposal:auto-apply when auto_approve is
set). The REST /import/csv and /import/vcard endpoints previously had no RBAC
check, so any authenticated user could import contacts regardless of role or
scopes. These tests verify the REST surface rejects unauthorized callers with
403 before any file body is read.
"""

from __future__ import annotations

import io
import uuid
from types import SimpleNamespace

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from contact_ops.api import import_csv, import_vcard
from contact_ops.services.import_propose import ImportSummary

TENANT_ID = "00000000-0000-0000-0000-000000000001"

CSV_BODY = "First Name,Last Name,E-mail 1 - Value\nJane,Example,REMOVED\n"
VCARD_BODY = "BEGIN:VCARD\nVERSION:3.0\nFN:Jane Example\nEMAIL:REMOVED\nEND:VCARD\n"


def _claims(role: str = "STAFF", scopes: str = "person:write person:bulk") -> dict:
    return {
        "tenant_id": TENANT_ID,
        "sub": "u1",
        "uc_uid": "u1",
        "realm_access": {"roles": [role]},
        "scope": scopes,
    }


def _make_app(claims: dict, reached: list[str] | None = None) -> FastAPI:
    """Build a test app with a fake-identity middleware.

    ``reached``, when given, is appended to by stubbed import services so the
    test can prove the request passed RBAC and reached the service layer.
    """
    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.jwt_claims = claims
        request.state.actor_chain = {"sub": "u1"}
        request.state.human_authority = "u1"
        request.state.request_id = "r1"
        return await call_next(request)

    app.include_router(import_csv.router)
    app.include_router(import_vcard.router)

    if reached is not None:
        from contextlib import asynccontextmanager

        class _FakeSession:
            async def commit(self) -> None:
                return None

            async def rollback(self) -> None:
                return None

        def _fake_session_factory() -> Any:
            @asynccontextmanager
            async def _context():
                yield _FakeSession()

            return _context  # type: ignore[return-value]

        async def _fake_bind(_db: Any, _tenant_id: str, _uc_uid: str, _settings: Any) -> None:
            return None

        async def _fake_csv_import(*_args: Any, **kwargs: Any) -> Any:
            reached.append("csv")
            return ImportSummary(
                parsed_count=1,
                proposed_count=0,
                deduped_count=0,
                skipped_count=0,
                preview=[],
            )

        async def _fake_vcard_import(*_args: Any, **kwargs: Any) -> Any:
            reached.append("vcard")
            return ImportSummary(
                parsed_count=1,
                proposed_count=0,
                deduped_count=0,
                skipped_count=0,
                preview=[],
            )

        from contact_ops.core import database as _db_mod

        _originals: dict[str, Any] = {
            "csv.async_session_maker": import_csv.async_session_maker,
            "csv.audit_session_maker": import_csv.audit_session_maker,
            "csv.bind_session_context": import_csv.bind_session_context,
            "csv.propose_csv_import": import_csv.propose_csv_import,
            "vcard.async_session_maker": import_vcard.async_session_maker,
            "vcard.audit_session_maker": import_vcard.audit_session_maker,
            "vcard.bind_session_context": import_vcard.bind_session_context,
            "vcard.propose_vcard_import": import_vcard.propose_vcard_import,
            "db.async_session_maker": _db_mod.async_session_maker,
            "db.audit_session_maker": _db_mod.audit_session_maker,
            "db.bind_session_context": _db_mod.bind_session_context,
        }

        for module in (import_csv, import_vcard):
            module.async_session_maker = _fake_session_factory()
            module.audit_session_maker = _fake_session_factory()
            module.bind_session_context = _fake_bind  # type: ignore[assignment]
            module.propose_csv_import = _fake_csv_import  # type: ignore[assignment]
            module.propose_vcard_import = _fake_vcard_import  # type: ignore[assignment]
        _db_mod.async_session_maker = _fake_session_factory()
        _db_mod.audit_session_maker = _fake_session_factory()
        _db_mod.bind_session_context = _fake_bind  # type: ignore[assignment]

        for module in (import_csv, import_vcard):
            module._rbac_test_restore = _originals  # type: ignore[attr-defined]
    return app


def _restore_import_modules() -> None:
    """Restore module-level imports patched by _make_app(reached=...)."""
    from contact_ops.core import database as _db_mod

    saved: dict[str, Any] = getattr(import_csv, "_rbac_test_restore", None)
    if saved is None:
        return
    import_csv.async_session_maker = saved["csv.async_session_maker"]
    import_csv.audit_session_maker = saved["csv.audit_session_maker"]
    import_csv.bind_session_context = saved["csv.bind_session_context"]
    import_csv.propose_csv_import = saved["csv.propose_csv_import"]
    import_vcard.async_session_maker = saved["vcard.async_session_maker"]
    import_vcard.audit_session_maker = saved["vcard.audit_session_maker"]
    import_vcard.bind_session_context = saved["vcard.bind_session_context"]
    import_vcard.propose_vcard_import = saved["vcard.propose_vcard_import"]
    _db_mod.async_session_maker = saved["db.async_session_maker"]
    _db_mod.audit_session_maker = saved["db.audit_session_maker"]
    _db_mod.bind_session_context = saved["db.bind_session_context"]
    del import_csv._rbac_test_restore  # type: ignore[attr-defined]
    del import_vcard._rbac_test_restore  # type: ignore[attr-defined]


async def _post_csv(client: AsyncClient, auto_approve: str = "false"):
    files = {"file": ("contacts.csv", io.BytesIO(CSV_BODY.encode()), "text/csv")}
    data = {"dry_run": "true", "auto_approve": auto_approve}
    return await client.post("/import/csv", files=files, data=data)


async def _post_vcard(client: AsyncClient, auto_approve: str = "false"):
    files = {"file": ("contacts.vcf", io.BytesIO(VCARD_BODY.encode()), "text/vcard")}
    data = {"dry_run": "true", "auto_approve": auto_approve}
    return await client.post("/import/vcard", files=files, data=data)


# --- CLIENT role rejected ---


@pytest.mark.asyncio
async def test_csv_client_role_rejected_403() -> None:
    app = _make_app(_claims(role="CLIENT"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_csv(client)
    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_vcard_client_role_rejected_403() -> None:
    app = _make_app(_claims(role="CLIENT"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_vcard(client)
    assert response.status_code == 403, response.text


# --- STAFF with missing scopes rejected ---


@pytest.mark.asyncio
async def test_csv_staff_missing_scopes_rejected_403() -> None:
    app = _make_app(_claims(role="STAFF", scopes=""))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_csv(client)
    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_vcard_staff_missing_scopes_rejected_403() -> None:
    app = _make_app(_claims(role="STAFF", scopes=""))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_vcard(client)
    assert response.status_code == 403, response.text


# --- STAFF with partial scopes rejected ---


@pytest.mark.asyncio
async def test_csv_staff_missing_bulk_scope_rejected_403() -> None:
    app = _make_app(_claims(role="STAFF", scopes="person:write"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_csv(client)
    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_vcard_staff_missing_bulk_scope_rejected_403() -> None:
    app = _make_app(_claims(role="STAFF", scopes="person:write"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_vcard(client)
    assert response.status_code == 403, response.text


# --- auto_approve without proposal:auto-apply scope rejected ---


@pytest.mark.asyncio
async def test_csv_auto_approve_missing_scope_rejected_403() -> None:
    app = _make_app(_claims(role="STAFF", scopes="person:write person:bulk"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_csv(client, auto_approve="true")
    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_vcard_auto_approve_missing_scope_rejected_403() -> None:
    app = _make_app(_claims(role="STAFF", scopes="person:write person:bulk"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await _post_vcard(client, auto_approve="true")
    assert response.status_code == 403, response.text


# --- auto_approve with proposal:auto-apply scope passes RBAC ---


def _make_reach_app(endpoint: str) -> tuple[FastAPI, list[str]]:
    """App whose import service records that it was reached (RBAC passed)."""
    reached: list[str] = []
    return _make_app(
        _claims(role="STAFF", scopes="person:write person:bulk proposal:auto-apply"),
        reached,
    ), reached


@pytest.mark.asyncio
async def test_csv_auto_approve_with_scope_passes_rbac() -> None:
    """RBAC passes and the import service is reached (no 403, no DB needed)."""
    app, reached = _make_reach_app("csv")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await _post_csv(client, auto_approve="true")
        assert response.status_code == 200, response.text
        assert reached == ["csv"]
    finally:
        _restore_import_modules()


@pytest.mark.asyncio
async def test_vcard_auto_approve_with_scope_passes_rbac() -> None:
    """RBAC passes and the import service is reached (no 403, no DB needed)."""
    app, reached = _make_reach_app("vcard")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await _post_vcard(client, auto_approve="true")
        assert response.status_code == 200, response.text
        assert reached == ["vcard"]
    finally:
        _restore_import_modules()


# --- STAFF with all scopes passes RBAC (dry_run, no auto_approve) ---


@pytest.mark.asyncio
async def test_csv_staff_with_all_scopes_passes_rbac() -> None:
    """RBAC passes and the import service is reached (no 403, no DB needed)."""
    reached: list[str] = []
    app = _make_app(_claims(role="STAFF", scopes="person:write person:bulk"), reached)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await _post_csv(client)
        assert response.status_code == 200, response.text
        assert reached == ["csv"]
    finally:
        _restore_import_modules()


@pytest.mark.asyncio
async def test_vcard_staff_with_all_scopes_passes_rbac() -> None:
    """RBAC passes and the import service is reached (no 403, no DB needed)."""
    reached: list[str] = []
    app = _make_app(_claims(role="STAFF", scopes="person:write person:bulk"), reached)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await _post_vcard(client)
        assert response.status_code == 200, response.text
        assert reached == ["vcard"]
    finally:
        _restore_import_modules()


# --- unauthenticated rejected ---


@pytest.mark.asyncio
async def test_csv_unauthenticated_rejected_401() -> None:
    app = FastAPI()

    @app.middleware("http")
    async def no_identity(request, call_next):
        return await call_next(request)

    app.include_router(import_csv.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        files = {"file": ("contacts.csv", io.BytesIO(CSV_BODY.encode()), "text/csv")}
        response = await client.post("/import/csv", files=files)
    assert response.status_code == 401, response.text
