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

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from contact_ops.api import import_csv, import_vcard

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


def _make_app(claims: dict) -> FastAPI:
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
    return app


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


@pytest.mark.asyncio
async def test_csv_auto_approve_with_scope_passes_rbac() -> None:
    """RBAC passes; the import itself will fail (no DB) but not with 403.

    In an environment without Postgres, the DB connection attempt raises
    ConnectionRefusedError which propagates as a 500. That is fine: it
    proves RBAC was not the blocker.
    """
    app = _make_app(
        _claims(role="STAFF", scopes="person:write person:bulk proposal:auto-apply")
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(Exception) as exc_info:
            await _post_csv(client, auto_approve="true")
    # Must NOT be a 403 RBAC rejection.
    assert not hasattr(exc_info.value, "status_code") or exc_info.value.status_code != 403


@pytest.mark.asyncio
async def test_vcard_auto_approve_with_scope_passes_rbac() -> None:
    app = _make_app(
        _claims(role="STAFF", scopes="person:write person:bulk proposal:auto-apply")
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(Exception) as exc_info:
            await _post_vcard(client, auto_approve="true")
    assert not hasattr(exc_info.value, "status_code") or exc_info.value.status_code != 403


# --- STAFF with all scopes passes RBAC (dry_run, no auto_approve) ---


@pytest.mark.asyncio
async def test_csv_staff_with_all_scopes_passes_rbac() -> None:
    app = _make_app(_claims(role="STAFF", scopes="person:write person:bulk"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(Exception) as exc_info:
            await _post_csv(client)
    assert not hasattr(exc_info.value, "status_code") or exc_info.value.status_code != 403


@pytest.mark.asyncio
async def test_vcard_staff_with_all_scopes_passes_rbac() -> None:
    app = _make_app(_claims(role="STAFF", scopes="person:write person:bulk"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(Exception) as exc_info:
            await _post_vcard(client)
    assert not hasattr(exc_info.value, "status_code") or exc_info.value.status_code != 403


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
