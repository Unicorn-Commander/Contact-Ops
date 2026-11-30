"""ISO-CNT-6: the REST /api/people/* surface refuses a second tenant's person_id.

Reuses the ``test_api_people_routes.py`` ASGI + fake-session harness, but points
it at a real cross-tenant shape: the JWT carries tenant A's ``tenant_id`` while
the path names a person (and a child name row) owned by tenant B. GET, PATCH and
DELETE must all answer 404 (the handler's ``load_person`` gate maps
PERSON_NOT_FOUND -> 404 in ``api/people.py``) and tenant B's row is never read
for mutation or written.

The fence is ``load_person`` (``canonical_owner_tenant_id == ctx.tenant_id``)
reached through ``list_person_names`` / ``_load_name``. Removing that gate makes
the GET return 200 and the PATCH/DELETE reach the mutation path (see REPORT.md).

CNT-ISO-FU-1a adds a positive control per refused door: tenant A running the
same GET / PATCH / DELETE on its OWN person and name row succeeds, so a 404
cannot pass because the route is simply broken.

The fake-session harness needs no Postgres; the CNT-ISO-FU-1c real-store
check uses the testcontainers/CI Postgres (not runnable without it).
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from contact_ops.api import people
from contact_ops.mcp.tools import person_names as person_names_tools
from contact_ops.mcp.tools import register_all_tools
from contact_ops.models import Person, PersonName

register_all_tools()

from .test_legacy_etag_guard import _FakeDb  # noqa: E402
from .test_people_api_entitlement import (  # noqa: E402
    _install_fakes,
    _noop_bind,
    _SessionCM,
    _settings,
)

TENANT_A = uuid.uuid4()
TENANT_B = uuid.uuid4()
_SCOPES = "name:write name:read person:write"


def _person_b() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        canonical_owner_tenant_id=TENANT_B,
        merge_status=None,
        merged_into_id=None,
        display_name="Foreign Person",
        category="prospect",
    )


def _name_row(person_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        person_id=person_id,
        name_type=SimpleNamespace(value="nickname"),
        value="Original",
        given_name=None,
        family_name=None,
        is_primary=False,
    )


def _make_request(tenant_id: uuid.UUID, role: str = "STAFF", scopes: str = _SCOPES):
    return SimpleNamespace(
        state=SimpleNamespace(
            jwt_claims={
                "tenant_id": str(tenant_id),
                "sub": "u-a",
                "uc_uid": "u-a",
                "realm_access": {"roles": [role]},
                "scope": scopes,
            },
            actor_chain={"sub": "u-a"},
            human_authority="u-a",
            request_id="iso-cnt-6",
        ),
        headers={},
    )


def _app(tenant_id: uuid.UUID | None = None):
    app = FastAPI()
    claims = _make_request(tenant_id or TENANT_A).state.jwt_claims

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.jwt_claims = claims
        request.state.actor_chain = {"sub": "u-a"}
        request.state.human_authority = "u-a"
        request.state.request_id = "iso-cnt-6"
        return await call_next(request)

    app.include_router(people.router)
    return app


@pytest.mark.asyncio
async def test_get_names_foreign_person_404(monkeypatch):
    person = _person_b()
    db = _FakeDb({PersonName: _name_row(person.id), Person: person})
    _install_fakes(monkeypatch, db=db, settings=_settings())

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.get(f"/api/people/{person.id}/names")
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_patch_delete_name_foreign_person_404(monkeypatch, method):
    person = _person_b()
    name = _name_row(person.id)
    before_value = name.value
    db = _FakeDb({PersonName: name, Person: person})
    _install_fakes(monkeypatch, db=db, settings=_settings())

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.request(
            method,
            f"/api/people/{person.id}/names/{name.id}",
            json={"value": "Hijacked"} if method == "PATCH" else None,
        )
    assert response.status_code == 404, response.text
    # Tenant B's name row is unchanged (the fake session never reached a write).
    assert name.value == before_value


# ── CNT-ISO-FU-1a: positive controls on the SAME door as each 404 ───────────
#
# The three refusals above must be the tenant fence, not a broken route:
# tenant A running the identical GET / PATCH / DELETE on its OWN person and
# name row succeeds.


class _WriteTrackingDb(_FakeDb):
    """``_FakeDb`` plus the session calls the success path makes.

    The cross-tenant 404s short-circuit inside ``load_person`` before any of
    these are reached; the owner-side positive controls run the full handler,
    which refreshes, deletes and commits. Writes mutate the shared row map so
    the assertions below observe them.
    """

    async def refresh(self, _obj: object, **_kw: object) -> None:
        return None

    async def delete(self, obj: object) -> None:
        for model, row in list(self._rows.items()):
            if row is obj:
                del self._rows[model]

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _person_a():
    return SimpleNamespace(
        id=uuid.uuid4(),
        canonical_owner_tenant_id=TENANT_A,
        merge_status=None,
        merged_into_id=None,
        display_name="Own Person",
        category="prospect",
        nicknames=["Original"],
    )


@pytest.mark.asyncio
async def test_get_names_own_person_200_positive_control(monkeypatch):
    person = _person_a()
    db = _WriteTrackingDb({Person: person})
    _install_fakes(monkeypatch, db=db, settings=_settings())

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.get(f"/api/people/{person.id}/names")
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_patch_own_name_200_positive_control(monkeypatch):
    person = _person_a()
    name = _name_row(person.id)
    db = _WriteTrackingDb({PersonName: name, Person: person})
    _install_fakes(monkeypatch, db=db, settings=_settings())
    monkeypatch.setattr(
        person_names_tools, "emit_action_event",
        AsyncMock(return_value=uuid.uuid4()),
    )

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.patch(
            f"/api/people/{person.id}/names/{name.id}", json={"value": "Renamed"}
        )
    assert response.status_code == 200, response.text
    assert name.value == "Renamed"


@pytest.mark.asyncio
async def test_delete_own_name_200_positive_control(monkeypatch):
    person = _person_a()
    name = _name_row(person.id)
    db = _WriteTrackingDb({PersonName: name, Person: person})
    _install_fakes(monkeypatch, db=db, settings=_settings())
    monkeypatch.setattr(
        person_names_tools, "emit_action_event",
        AsyncMock(return_value=uuid.uuid4()),
    )

    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        response = await client.delete(f"/api/people/{person.id}/names/{name.id}")
    assert response.status_code == 200, response.text
    assert PersonName not in db._rows  # the fake store saw the delete


# ── CNT-ISO-FU-1c: the "B unchanged" check reads the real store ─────────────


@pytest.fixture
def _db_ready(postgres_container):
    """Force the migration container up and leave a current event loop set.

    ``postgres_container`` runs Alembic through ``asyncio.run``, which clears
    the thread's current event loop on exit. When this file is run on its own
    the fake-session tests never touch the container, so this test would be
    the first to pay for it and pytest-asyncio's session-loop wrapper would
    find no current loop. Restore one (a no-op when the loop is intact).
    """
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    return postgres_container


@asynccontextmanager
async def _share_session(db):
    """``async_session_maker`` stand-in that yields the caller's real session."""
    yield db


@pytest.mark.asyncio
async def test_patch_delete_foreign_name_leaves_real_row_unchanged(
    monkeypatch, _db_ready
) -> None:
    """The refusal must leave tenant B's row untouched IN THE DATABASE.

    The fake-session tests above can only prove the fake was not mutated.
    Here the same ASGI routes run against a real Postgres row (the request's
    data session is a real session on one rolled-back transaction; the fence
    under test is the ``load_person`` gate, which is role-independent), and
    afterwards the row is re-read with raw SQL: the PATCH did not rewrite it
    and the DELETE did not remove it.

    Uses ``postgres_container`` directly rather than ``db_session``: this
    file's fake-session tests leave the pytest-asyncio current loop in a
    state where a later async-fixture test can fail depending on run order,
    so the DB-backed case keeps its own engine and only needs the sync
    container fixture.
    """
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    person_a, person_b = uuid.uuid4(), uuid.uuid4()
    name_id = uuid.uuid4()

    engine = create_async_engine(_db_ready, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            db = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
            try:
                for tid, slug in ((tenant_a, f"iso6a-{tenant_a.hex[:8]}"),
                                  (tenant_b, f"iso6b-{tenant_b.hex[:8]}")):
                    await db.execute(
                        text(
                            "INSERT INTO tenants (id, slug, kind, display_name, "
                            "owner_user_id, qdrant_namespace, garage_bucket_prefix) "
                            "VALUES (:id, :slug, 'brand', :slug, :id, :ns, :bkt)"
                        ),
                        {"id": tid, "slug": slug, "ns": f"{slug}-ns", "bkt": f"{slug}-bkt"},
                    )
                for pid, tid, label in ((person_a, tenant_a, "A"), (person_b, tenant_b, "B")):
                    await db.execute(
                        text(
                            "INSERT INTO persons (id, display_name, canonical_owner_tenant_id) "
                            "VALUES (:id, :label, :tid)"
                        ),
                        {"id": pid, "label": label, "tid": tid},
                    )
                await db.execute(
                    text(
                        "INSERT INTO person_names (id, person_id, name_type, value) "
                        "VALUES (:id, :pid, 'nickname', 'Original')"
                    ),
                    {"id": name_id, "pid": person_b},
                )
                await db.flush()

                monkeypatch.setattr(people, "async_session_maker", lambda: _share_session(db))
                monkeypatch.setattr(people, "audit_session_maker", lambda: _SessionCM(_FakeDb({})))
                monkeypatch.setattr(people, "bind_session_context", _noop_bind)
                monkeypatch.setattr(people, "get_settings", lambda: _settings())
                monkeypatch.setattr(
                    person_names_tools, "emit_action_event", AsyncMock(return_value=uuid.uuid4())
                )

                async with AsyncClient(
                    transport=ASGITransport(app=_app(tenant_a)), base_url="http://test"
                ) as client:
                    patch = await client.patch(
                        f"/api/people/{person_b}/names/{name_id}", json={"value": "Hijacked"}
                    )
                    assert patch.status_code == 404, patch.text
                    delete = await client.delete(f"/api/people/{person_b}/names/{name_id}")
                    assert delete.status_code == 404, delete.text

                # Re-read the real row from the database, not from any fake object.
                db.expunge_all()
                row = (
                    await db.execute(
                        text("SELECT value FROM person_names WHERE id = :id"), {"id": name_id}
                    )
                ).first()
                assert row is not None, "DELETE removed tenant B's row"
                assert row[0] == "Original", "PATCH rewrote tenant B's row"
            finally:
                await db.close()
                await trans.rollback()
    finally:
        await engine.dispose()
