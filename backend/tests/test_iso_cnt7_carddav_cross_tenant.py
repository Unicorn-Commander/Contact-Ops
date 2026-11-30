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

The fence is the per-request ``bind_tenant`` (app.tenant_id GUC) plus Postgres
RLS on ``persons``; the request path runs under the unprivileged
``contact_ops_runtime`` role (NOBYPASSRLS), so RLS is genuinely enforced. There
is no removable per-tool filter, so non-vacuity is shown by the owner-tenant
positive control (owner gets 200, cross-tenant gets 404 on the same code path).

Requires the testcontainers/CI Postgres (Docker); not runnable without it.
"""
# ruff: noqa: E501

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from contact_ops.carddav import router as rd
from contact_ops.carddav.auth import CarddavPrincipal, install_session_opener

from .test_carddav_auth import _ensure_runtime_role, _runtime_async_url, _sync_url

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

    eng = create_engine_sync(_sync_url(postgres_container))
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

    engine = create_async_engine(_runtime_async_url(postgres_container), poolclass=NullPool)
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False,
                               autocommit=False, autoflush=False)

    @asynccontextmanager
    async def _opener() -> AsyncIterator[AsyncSession]:
        session = maker()
        try:
            yield session
        finally:
            await session.close()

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
        cleanup = create_engine_sync(_sync_url(postgres_container))
        with cleanup.begin() as conn:
            conn.execute(
                text("DELETE FROM persons WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(person_a), str(person_b)]},
            )
            conn.execute(
                text("DELETE FROM tenants WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(tenant_a), str(tenant_b)]},
            )
        cleanup.dispose()


async def _merge_status(engine, tenant_id: uuid.UUID, person_id: uuid.UUID) -> str | None:
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)})
        return await session.scalar(
            text("SELECT merge_status FROM persons WHERE id = CAST(:p AS uuid)"), {"p": str(person_id)}
        )


async def test_get_foreign_vcard_404(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-a", s["tenant_a"], s["slug_a"])))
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


async def test_propfind_and_report_hide_foreign_cards(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-a", s["tenant_a"], s["slug_a"])))

    propfind = await rd.propfind_addressbook(
        "u-a", s["slug_a"], _FakeRequest(b"", {"depth": "1"})  # type: ignore[arg-type]
    )
    assert s["uid_b"] not in propfind.body.decode("utf-8")

    query_body = (
        b'<?xml version="1.0"?><c:addressbook-query '
        b'xmlns:c="urn:ietf:params:xml:ns:carddav" xmlns="DAV:">'
        b"<prop><getetag/></prop></c:addressbook-query>"
    )
    report = await rd.report_addressbook("u-a", s["slug_a"], _FakeRequest(query_body))  # type: ignore[arg-type]
    assert s["uid_b"] not in report.body.decode("utf-8")


async def test_owner_can_read_own_card_positive_control(monkeypatch: pytest.MonkeyPatch, carddav_two_tenants: dict) -> None:  # noqa: E501
    s = carddav_two_tenants
    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve(_principal("u-b", s["tenant_b"], s["slug_b"])))
    response = await rd.get_vcard("u-b", s["slug_b"], f"{s['uid_b']}.vcf", _FakeRequest())  # type: ignore[arg-type]
    assert response.status_code == 200
    assert s["uid_b"] in response.body.decode("utf-8")
