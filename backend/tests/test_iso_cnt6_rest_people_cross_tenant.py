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

No Postgres required: the data session is the in-memory fake from the harness.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from contact_ops.api import people
from contact_ops.mcp.tools import person_names as person_names_tools
from contact_ops.mcp.tools import register_all_tools
from contact_ops.models import Person, PersonName

register_all_tools()

from .test_legacy_etag_guard import _FakeDb  # noqa: E402
from .test_people_api_entitlement import _install_fakes, _SessionCM, _settings  # noqa: E402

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


def _app():
    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        request.state.jwt_claims = _make_request(TENANT_A).state.jwt_claims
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
