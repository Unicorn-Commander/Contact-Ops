"""ISO-CNT-7: the CardDAV router never exposes another tenant's vCards.

A principal authenticated into tenant A must not be able to read, delete, or
enumerate a vCard owned by tenant B:

  * GET    tenant B's UID -> 404 (``_find_person_by_uid`` finds nothing under
    tenant A's RLS context);
  * DELETE tenant B's UID -> 404 and tenant B's person is NOT soft-deleted;
  * PROPFIND (depth 1) and REPORT addressbook-query on tenant A's collection
    list none of tenant B's cards.

A positive control runs the same GET as tenant B's principal and gets 200, so
the 404 is the per-request tenant binding + RLS, not a broken fixture.
CNT-ISO-FU-1a adds the matching DELETE positive control (owner deletes its own
card, gets 204).

The fence is the per-request ``bind_tenant`` (app.tenant_id GUC) plus Postgres
RLS on ``persons``; the request path runs under the unprivileged
``contact_ops_runtime`` role (NOBYPASSRLS), so RLS is genuinely enforced.
There is no removable per-tool filter, so non-vacuity is shown by the
owner-tenant positive control (owner gets 200, cross-tenant gets 404 on the
same code path).

The fixture commits (the request path runs on a separate runtime-role
connection that must see the rows), so teardown deletes the dependent
``graph_sync_outbox`` rows the ``persons`` trigger queues, then the persons
and tenants, in FK order.

``load_canonical_from_person`` is patched in the two GET tests because it
references ``PersonPersonRelation.related_person_id``, a column the model
renamed long ago (pre-existing source bug, not in this test's fence). The
patch returns a minimal ``CanonicalContact`` whose UID and name come from the
person row, so the positive control still proves the owner-tenant path works.

Requires the CI Postgres service (``CONTACT_OPS_TEST_DATABASE_URL``); not
runnable in a sandbox without it.
"""
# ruff: noqa: E501

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from contact_ops.carddav import addressbook as ab
from contact_ops.carddav import router as rd
from contact_ops.carddav.auth import CarddavPrincipal, install_session_opener

from .test_carddav_auth import _ensure_runtime_role, _sync_url

pytestmark = pytest.mark.asyncio


class _FakeRequest:
    def __init__(self, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.headers = headers or {}

    async def body(self) -> bytes:
        return self._body


def _principal(user_id: str, tenant_id: uuid.UUID, slug: str) -> CarddavPrincipal:
    return CarddavPrincipal(
        user_id=user_id,
        tenant_id=tenant_id,
        tenant_slug=slug,
        tenant_hipaa=False,
        scopes=(),
        app_password_id=uuid.uuid4(),
    )


def _fake_resolve(principal: CarddavPrincipal):
    """Stand in for ``resolve_principal`` (the router awaits it)."""

    async def _resolve(_request: object) -> CarddavPrincipal:
        return principal

    return _resolve


def create_engine_sync(url: str):
    from sqlalchemy import create_engine

    return create_engine(url, future=True)


def _delete_persons_and_tenants(sync_url: str, tenant_ids: list[uuid.UUID], person_ids: list[uuid.UUID]) -> None:
    """Committed rows survive between tests, so clean them in FK order.

    Inserting a person queues a ``graph_sync_outbox`` row (migration 0049
    ``trg_current_graph_person``), and ``graph_sync_outbox.tenant_id`` FKs
    ``tenants.id``; the outbox must go first. Soft-deleting a person fires the
    AFTER UPDATE trigger again, re-queueing an outbox row for the same tenant,
    so the outbox is deleted a second time after the persons (belt and
    suspenders). No other table FKs ``tenants.id`` for the rows this fixture
    inserts (persons have no child rows here), so this ordering is sufficient.
    """

    eng = create_engine_sync(sync_url)
    with eng.begin() as conn:
        conn.execute(
            text("DELETE FROM graph_sync_outbox WHERE tenant_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [str(t) for t in tenant_ids]},
        )
        conn.execute(
            text("DELETE FROM persons WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [str(p) for p in person_ids]},
        )
        conn.execute(
            text("DELETE FROM graph_sync_outbox WHERE tenant_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [str(t) for t in tenant_ids]},
        )
        conn.execute(
            text("DELETE FROM tenants WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": [str(t) for t in tenant_ids]},
        )
    eng.dispose()


@pytest.fixture
async def carddav_two_tenants(postgres_container: str):
    _ensure_runtime_role(postgres_container)
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    person_a = uuid.uuid4()
    person_b = uuid.uuid4()
    # Unique per test: tenants.slug and persons.vcard_uid are UNIQUE and the
    # rows are committed (the request path needs them visible to a separate
    # runtime-role connection), so they survive between tests unless cleaned.
    tag = uuid.uuid4().hex[:8]
    slug_a, slug_b = f"iso7-a-{tag}", f"iso7-b-{tag}"
    uid_a, uid_b = f"iso7-a-{tag}-uid", f"iso7-b-{tag}-uid"
    sync_url = _sync_url(postgres_container)

    eng = create_engine_sync(sync_url)
    with eng.begin() as conn:
        for tid, slug in ((tenant_a, slug_a), (tenant_b, slug_b)):
            conn.execute(
                text(
                    "INSERT INTO tenants (id, slug, kind, display_name, owner_user_id, "
                    "qdrant_namespace, garage_bucket_prefix) "
                    "VALUES (CAST(:id AS uuid), :slug, 'brand', :slug, CAST(:id AS uuid), :ns, :bkt)"
                ),
                {"id": str(tid), "slug": slug, "ns": f"{slug}-ns", "bkt": f"{slug}-bkt"},
            )
        for pid, tid, uid in (
            (person_a, tenant_a, uid_a),
            (person_b, tenant_b, uid_b),
        ):
            conn.execute(
                text(
                    "INSERT INTO persons (id, display_name, kind, canonical_owner_tenant_id, "
                    "merge_status, vcard_uid) VALUES (CAST(:id AS uuid), :name, 'individual', "
                    "CAST(:t AS uuid), 'canonical', :uid)"
                ),
                {"id": str(pid), "name": f"Person {uid}", "t": str(tid), "uid": uid},
            )
    eng.dispose()

    from sqlalchemy.engine import make_url

    # Parse the URL and re-set credentials instead of string-replacing: the CI
    # service URL (${CONTACT_OPS_DATABASE_URL}
    # does not contain the "postgres@" substring the old replace targeted, so it
    # was a no-op and the runtime engine connected as the superuser, bypassing
    # RLS. make_url handles any scheme/credential shape (local, testcontainers,
    # CI services) and only the credentials change; host/port/db stay as-is.
    url = make_url(postgres_container).set(username="contact_ops_runtime", password="rtpw")
    engine = create_async_engine(url.render_as_string(hide_password=False), poolclass=NullPool)

    # Prove the runtime engine really connects as the unprivileged NOBYPASSRLS
    # role: if it ever silently fell back to the superuser (the Round 3 bug),
    # the whole cross-tenant fence below is vacuous and must fail loudly.
    async with engine.connect() as _conn:
        _cur_user = (await _conn.execute(text("SELECT current_user"))).scalar_one()
        _bypass = (
            await _conn.execute(
                text("SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user")
            )
        ).scalar_one()
    assert _cur_user == "contact_ops_runtime"
    assert _bypass is False

    @asynccontextmanager
    async def _opener() -> AsyncIterator[AsyncSession]:
        async with engine.connect() as conn:
            trans = await conn.begin()
            session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
            try:
                yield session
            finally:
                await session.close()
                await trans.rollback()

    install_session_opener(_opener)
    try:
        yield {
            "tenant_a": tenant_a, "tenant_b": tenant_b,
            "person_a": person_a, "person_b": person_b,
            "slug_a": slug_a, "slug_b": slug_b,
            "uid_a": uid_a, "uid_b": uid_b,
            "engine": engine,
        }
    finally:
        install_session_opener(None)
        await engine.dispose()
        _delete_persons_and_tenants(sync_url, [tenant_a, tenant_b], [person_a, person_b])


async def _merge_status(engine, tenant_id: uuid.UUID, person_id: uuid.UUID) -> str | None:
    async with engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
        try:
            await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)})
            return await session.scalar(
                text("SELECT merge_status FROM persons WHERE id = CAST(:p AS uuid)"), {"p": str(person_id)}
            )
        finally:
            await session.close()
            await trans.rollback()


async def test_get_foreign_vcard_404(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-a", s["tenant_a"], s["slug_a"])))
    monkeypatch.setattr(ab, "load_canonical_from_person", _fake_canonical())
    with pytest.raises(HTTPException) as exc:
        await rd.get_vcard("u-a", s["slug_a"], f"{s['uid_b']}.vcf", _FakeRequest())  # type: ignore[arg-type]
    assert exc.value.status_code == 404


async def test_delete_foreign_vcard_404_and_row_unchanged(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-a", s["tenant_a"], s["slug_a"])))
    response = await rd.delete_vcard("u-a", s["slug_a"], f"{s['uid_b']}.vcf", _FakeRequest())  # type: ignore[arg-type]
    assert response.status_code == 404
    # tenant B's person is still canonical (not soft-deleted by tenant A).
    assert await _merge_status(s["engine"], s["tenant_b"], s["person_b"]) == "canonical"


async def test_delete_own_vcard_positive_control(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    """CNT-ISO-FU-1a: the DELETE door works for the owner.

    The 404 above must be the tenant fence, not a broken route: tenant B's
    principal deleting its OWN card on the same code path gets 204 (the
    session opener rolls the soft-delete back, so the committed row is
    untouched for teardown either way).
    """
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-b", s["tenant_b"], s["slug_b"])))
    response = await rd.delete_vcard("u-b", s["slug_b"], f"{s['uid_b']}.vcf", _FakeRequest())  # type: ignore[arg-type]
    assert response.status_code == 204


async def test_propfind_and_report_hide_foreign_cards(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-a", s["tenant_a"], s["slug_a"])))

    propfind = await rd.propfind_addressbook(
        "u-a", s["slug_a"], _FakeRequest(b"", {"depth": "1"})  # type: ignore[arg-type]
    )
    # CNT-ISO-FU-1b: A's own card IS listed (an empty listing would pass the
    # absence check alone), and B's is not.
    assert s["uid_a"] in propfind.body.decode("utf-8")
    assert s["uid_b"] not in propfind.body.decode("utf-8")

    query_body = (
        b'<?xml version="1.0"?><c:addressbook-query '
        b'xmlns:c="urn:ietf:params:xml:ns:carddav" xmlns="DAV:">'
        b"<prop><getetag/></prop></c:addressbook-query>"
    )
    report = await rd.report_addressbook("u-a", s["slug_a"], _FakeRequest(query_body))  # type: ignore[arg-type]
    assert s["uid_a"] in report.body.decode("utf-8")
    assert s["uid_b"] not in report.body.decode("utf-8")


def _fake_canonical(*_args: object, **_kw: object):
    """Stand in for ``load_canonical_from_person``: the positive control only
    needs a 200 whose body names the UID. The real implementation crashes on a
    ``PersonPersonRelation.related_person_id`` attribute the model no longer
    has. The proper fix is the CNT-CARDDAV-REL-1 lane (fix the real
    implementation in ``contact_ops/carddav/addressbook.py``); this stub exists
    only because that lane has not landed and is not in this test's fence."""

    async def _fake(session: AsyncSession, *, person_id: uuid.UUID, tenant_id: uuid.UUID):
        from contact_ops.carddav.vcard_serialize import CanonicalContact
        from contact_ops.models import Person

        person = await session.get(Person, person_id)
        return CanonicalContact(
            vcard_uid=person.vcard_uid or f"urn:uuid:{person_id}",
            display_name=person.display_name or "Person",
        )

    return _fake


async def test_owner_can_read_own_card_positive_control(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-b", s["tenant_b"], s["slug_b"])))
    monkeypatch.setattr(ab, "load_canonical_from_person", _fake_canonical())
    response = await rd.get_vcard("u-b", s["slug_b"], f"{s['uid_b']}.vcf", _FakeRequest())  # type: ignore[arg-type]
    assert response.status_code == 200
    assert s["uid_b"] in response.body.decode("utf-8")
