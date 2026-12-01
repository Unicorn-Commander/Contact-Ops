"""Contract D P2: ``POST /api/v1/provisioning/workspaces`` creates or adopts an org tenant.

Ops-Center upserts a workspace keyed by its org UUID. Contact-Ops answers with
the org's TENANT id as ``workspace_id``:

  * the tenant is found or created by ``provision_org_workspace`` (migrations
    0054/0056/0057: by ``ops_center_org_id`` only, under a per-org advisory
    lock), never by name;
  * on the CREATE branch the owner Ops-Center names (``owner.subject``, their
    sign-in subject) is an ACTIVE ADMIN member, dated by the service token's
    ``iat`` (authority_at);
  * CO-OWNER-REPLAY-1: on the EXISTING-tenant branch the owner's membership is
    CREATE-ONLY: a row in ANY status (removed, demoted, suspended) stands
    untouched, because Ops-Center re-sends this POST with a fresh token on
    every plan change and a fresh ``iat`` must not undo a removal or demotion;
    only an owner with no row at all (an adopted tenant) is admitted;
  * the resumable storage and billing setup (0055 stamps) runs exactly as org
    onboarding runs it; while a step is unfinished the answer is 503
    SETUP_PENDING and a replay finishes it;
  * a replay returns the same tenant and creates nothing.

KIT-64-31: production's magic-unicorn-llc tenant is ALREADY stamped with its
Ops-Center org id, so a POST for that org must ADOPT it: same tenant id, no
new tenant, existing members and roles kept.

The real routes run against the real schema (scratch DB, rolled back). Every
identity, org id and secret here is invented.
"""

from __future__ import annotations

import time
import types
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.core.config import get_settings
from tests.test_provisioning_guard import SECRET, service_token

OWNER = "0e0e0e0e-0000-4000-8000-00000000000e"
UC_A = "a1a1a1a1-0000-4000-8000-0000000000a1"
UC_B = "b1b1b1b1-0000-4000-8000-0000000000b1"
UC_C = "c1c1c1c1-0000-4000-8000-0000000000c1"
ORG = "1921b231-0000-4000-8000-0000000000f1"
ORG_2 = "2a2a2a2a-0000-4000-8000-0000000000f2"
PRESTAMPED = "5e5e5e5e-0000-4000-8000-00000000005e"
BASE = "/api/v1/provisioning/workspaces"


def body(org_id: str = ORG, owner: str = OWNER, **extra: Any) -> dict[str, Any]:
    return {
        "org_id": org_id,
        "slug": "northwind-fixture",
        "display_name": "Northwind Fixture Co",
        "plan_tier": "team",
        "entitlements": ["contact_ops_access"],
        "owner": {"subject": owner, "email": "REMOVED"},
        **extra,
    }


def _session_factory(session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _ctx() -> AsyncGenerator[AsyncSession, None]:
        # Each route session starts on what the test already wrote, like a
        # fresh request after a commit.
        await session.commit()
        yield session

    return cast(Any, _ctx)


@pytest.fixture
def prov(db_session, monkeypatch):
    from contact_ops.api import auth as auth_mod
    from contact_ops.api import provisioning
    from contact_ops.main import app

    s = get_settings()
    monkeypatch.setattr(s, "PROVISIONING_ENABLED", True, raising=False)
    monkeypatch.setattr(s, "PROVISIONING_JWT_SECRET", SECRET, raising=False)
    monkeypatch.setattr(s, "GARAGE_AUTO_PROVISION", False, raising=False)
    factory = _session_factory(db_session)
    monkeypatch.setattr(provisioning, "async_session_maker", factory)
    monkeypatch.setattr(auth_mod, "async_session_maker", factory)

    billing: dict[str, Any] = {"result": True, "calls": 0}

    async def _billing(**_kwargs: Any) -> bool | None:
        billing["calls"] += 1
        return cast(bool | None, billing["result"])

    monkeypatch.setattr("contact_ops.billing.plan_admin.provision_lago_customer", _billing)

    async def request(
        method: str,
        path: str = BASE,
        *,
        json: Any = None,
        token: str | None = None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        all_headers = {"Authorization": f"Bearer {token or service_token()}"}
        all_headers.update(headers or {})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(
                method, path, json=json, headers=all_headers, params=params
            )

    return types.SimpleNamespace(request=request, db=db_session, billing=billing)


async def _tenants_for(db: AsyncSession, org_id: str) -> list[str]:
    rows = await db.execute(
        text("SELECT id::text FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
        {"o": org_id},
    )
    return [r[0] for r in rows]


async def _members(db: AsyncSession, tenant_id: str) -> dict[str, tuple[str, str]]:
    rows = await db.execute(
        text(
            "SELECT user_uc_uid, role, status FROM user_tenant_membership "
            "WHERE tenant_id = CAST(:t AS uuid)"
        ),
        {"t": tenant_id},
    )
    return {r[0]: (r[1], r[2]) for r in rows}


async def _events(db: AsyncSession, tenant_id: str) -> list[dict[str, Any]]:
    rows = await db.execute(
        text(
            "SELECT event_type, payload, actor, actor_type::text AS actor_type "
            "FROM action_event WHERE aggregate_id = CAST(:t AS uuid) "
            "AND event_type LIKE 'tenant.membership_%' ORDER BY event_id"
        ),
        {"t": tenant_id},
    )
    return [dict(r) for r in rows.mappings()]


async def _prestamp(db: AsyncSession) -> None:
    """The KIT-64-29 shape: an existing tenant already carrying the org id."""
    await db.execute(
        text(
            """
            INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                hipaa_mode, qdrant_namespace, garage_bucket_prefix, ops_center_org_id)
            VALUES (CAST(:id AS uuid), 'magic-unicorn-fixture', 'brand',
                'Magic Unicorn Fixture LLC', CAST(:owner AS uuid), false,
                'contact_ops__magic_unicorn_fixture', 'contact-ops-magic-unicorn-fixture',
                CAST(:org AS uuid))
            """
        ),
        {"id": PRESTAMPED, "owner": UC_A, "org": ORG},
    )
    for uc_uid, role in ((UC_A, "admin"), (UC_B, "member"), (UC_C, "viewer")):
        await db.execute(
            text(
                "INSERT INTO user_tenant_membership "
                "(user_uc_uid, tenant_id, role, status, is_default, added_by) "
                "VALUES (:u, CAST(:t AS uuid), :r, 'active', true, 'fixture')"
            ),
            {"u": uc_uid, "t": PRESTAMPED, "r": role},
        )
    await db.commit()


async def test_post_creates_the_org_tenant_with_the_owner_as_admin(prov):
    iat = int(time.time()) - 5
    resp = await prov.request("POST", json=body(), token=service_token(iat=iat))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    tenants = await _tenants_for(prov.db, ORG)
    assert tenants == [data["workspace_id"]]
    assert data["status"] == "active"
    assert data["created"] is True

    row = (
        await prov.db.execute(
            text(
                "SELECT kind::text, display_name, owner_user_id::text FROM tenants "
                "WHERE id = CAST(:t AS uuid)"
            ),
            {"t": tenants[0]},
        )
    ).one()
    assert tuple(row) == ("organization", "Northwind Fixture Co", OWNER)
    member = (
        await prov.db.execute(
            text(
                "SELECT role, status, authority_at FROM user_tenant_membership "
                "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
            ),
            {"u": OWNER, "t": tenants[0]},
        )
    ).one()
    assert member[0] == "admin" and member[1] == "active"
    assert member[2] == datetime.fromtimestamp(iat, tz=UTC)


async def test_post_replay_returns_the_same_tenant_and_creates_nothing(prov):
    first = await prov.request("POST", json=body())
    second = await prov.request("POST", json=body(display_name="Renamed In Ops-Center"))
    assert first.status_code == second.status_code == 200
    assert first.json()["workspace_id"] == second.json()["workspace_id"]
    assert second.json()["created"] is False
    tenant = first.json()["workspace_id"]
    assert await _tenants_for(prov.db, ORG) == [tenant]
    assert await _members(prov.db, tenant) == {OWNER: ("admin", "active")}
    added = [e for e in await _events(prov.db, tenant) if e["event_type"].endswith("added")]
    assert len(added) == 1
    assert added[0]["actor_type"] == "external_system"
    assert added[0]["actor"]["sub"] == "ops-center"


async def test_post_adopts_a_prestamped_tenant_and_keeps_its_people(prov):
    """KIT-64-31: the production tenant already carries the org id."""
    await _prestamp(prov.db)
    count_before = (await prov.db.execute(text("SELECT count(*) FROM tenants"))).scalar()
    before = await _members(prov.db, PRESTAMPED)

    resp = await prov.request("POST", json=body(owner=UC_A))
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == PRESTAMPED
    assert resp.json()["created"] is False
    assert (await prov.db.execute(text("SELECT count(*) FROM tenants"))).scalar() == count_before
    assert await _tenants_for(prov.db, ORG) == [PRESTAMPED]
    assert await _members(prov.db, PRESTAMPED) == before
    slug = (
        await prov.db.execute(
            text("SELECT slug FROM tenants WHERE id = CAST(:t AS uuid)"), {"t": PRESTAMPED}
        )
    ).scalar()
    assert slug == "magic-unicorn-fixture"


async def test_adoption_with_a_new_owner_adds_only_that_owner(prov):
    await _prestamp(prov.db)
    before = await _members(prov.db, PRESTAMPED)
    resp = await prov.request("POST", json=body(owner=OWNER))
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == PRESTAMPED
    after = await _members(prov.db, PRESTAMPED)
    assert after == {**before, OWNER: ("admin", "active")}


async def test_an_existing_member_owner_is_not_repromoted_by_a_resend(prov):
    """CO-OWNER-REPLAY-1: the existing-tenant path is create-only."""
    await _prestamp(prov.db)
    resp = await prov.request("POST", json=body(owner=UC_B))
    assert resp.status_code == 200, resp.text
    after = await _members(prov.db, PRESTAMPED)
    assert after[UC_B] == ("member", "active")
    assert after[UC_A] == ("admin", "active") and after[UC_C] == ("viewer", "active")


async def test_a_removed_owner_stays_removed_on_a_repeat_post(prov):
    """CO-OWNER-REPLAY-1 (a): a re-send with a later iat does not resurrect."""
    await _prestamp(prov.db)
    await prov.db.execute(
        text(
            "UPDATE user_tenant_membership "
            "SET status = 'removed', authority_at = now() - interval '1 hour' "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": UC_A, "t": PRESTAMPED},
    )
    await prov.db.commit()
    events_before = await _events(prov.db, PRESTAMPED)

    resp = await prov.request("POST", json=body(owner=UC_A), token=service_token())
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == PRESTAMPED
    assert (await _members(prov.db, PRESTAMPED))[UC_A] == ("admin", "removed")
    assert await _events(prov.db, PRESTAMPED) == events_before


async def test_a_demoted_owner_stays_a_member_on_a_repeat_post(prov):
    """CO-OWNER-REPLAY-1 (b): a re-send with a later iat does not re-promote."""
    await _prestamp(prov.db)
    await prov.db.execute(
        text(
            "UPDATE user_tenant_membership "
            "SET role = 'member', authority_at = now() - interval '1 hour' "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": UC_A, "t": PRESTAMPED},
    )
    await prov.db.commit()
    events_before = await _events(prov.db, PRESTAMPED)

    resp = await prov.request("POST", json=body(owner=UC_A), token=service_token())
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == PRESTAMPED
    assert (await _members(prov.db, PRESTAMPED))[UC_A] == ("member", "active")
    assert await _events(prov.db, PRESTAMPED) == events_before


async def test_a_repeat_post_for_an_untouched_owner_changes_nothing(prov):
    """CO-OWNER-REPLAY-1 (c): the plain replay stays a 200 no-op."""
    first = await prov.request(
        "POST", json=body(), token=service_token(iat=int(time.time()) - 60)
    )
    assert first.status_code == 200, first.text
    tenant = first.json()["workspace_id"]
    members_before = await _members(prov.db, tenant)
    events_before = await _events(prov.db, tenant)

    second = await prov.request("POST", json=body())
    assert second.status_code == 200, second.text
    assert second.json()["workspace_id"] == tenant
    assert second.json()["created"] is False
    assert await _members(prov.db, tenant) == members_before
    assert await _events(prov.db, tenant) == events_before


async def test_an_adopted_tenant_admits_an_owner_with_no_row(prov):
    """CO-OWNER-REPLAY-1 (d): no row at all still admits the owner as admin."""
    await _prestamp(prov.db)
    resp = await prov.request("POST", json=body(owner=OWNER), token=service_token())
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == PRESTAMPED
    assert (await _members(prov.db, PRESTAMPED))[OWNER] == ("admin", "active")
    added = [
        e for e in await _events(prov.db, PRESTAMPED)
        if e["event_type"] == "tenant.membership_added"
    ]
    assert len(added) == 1


@pytest.mark.parametrize("admin_status", ["suspended", "revoked"])
async def test_an_owner_ended_here_by_an_admin_stays_ended(prov, admin_status):
    await _prestamp(prov.db)
    await prov.db.execute(
        text(
            "UPDATE user_tenant_membership SET status = :s "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"s": admin_status, "u": UC_B, "t": PRESTAMPED},
    )
    await prov.db.commit()
    resp = await prov.request("POST", json=body(owner=UC_B))
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == PRESTAMPED
    assert (await _members(prov.db, PRESTAMPED))[UC_B] == ("member", admin_status)


async def test_two_orgs_get_two_tenants(prov):
    a = await prov.request("POST", json=body(ORG))
    b = await prov.request("POST", json=body(ORG_2))
    assert a.json()["workspace_id"] != b.json()["workspace_id"]


async def test_matching_idempotency_key_passes_and_another_is_400(prov):
    ok = await prov.request(
        "POST", json=body(), headers={"Idempotency-Key": f"{ORG}:contact-ops"}
    )
    assert ok.status_code == 200, ok.text
    bad = await prov.request(
        "POST", json=body(), headers={"Idempotency-Key": f"{ORG_2}:contact-ops"}
    )
    assert bad.status_code == 400


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(body(org_id="not-a-uuid"), id="org-not-uuid"),
        pytest.param({k: v for k, v in body().items() if k != "owner"}, id="no-owner"),
        pytest.param(body(owner=""), id="empty-subject"),
        pytest.param([], id="not-an-object"),
    ],
)
async def test_invalid_bodies_are_422_and_create_nothing(prov, payload):
    resp = await prov.request("POST", json=payload)
    assert resp.status_code == 422
    assert await _tenants_for(prov.db, ORG) == []


async def test_a_new_org_with_a_non_uuid_owner_subject_is_422(prov):
    resp = await prov.request("POST", json=body(owner="REMOVED"))
    assert resp.status_code == 422
    assert await _tenants_for(prov.db, ORG) == []


async def test_a_retired_org_tenant_is_409_not_replaced(prov):
    await _prestamp(prov.db)
    await prov.db.execute(
        text("UPDATE tenants SET deprecated_at = now() WHERE id = CAST(:t AS uuid)"),
        {"t": PRESTAMPED},
    )
    await prov.db.commit()
    resp = await prov.request("POST", json=body(owner=UC_A))
    assert resp.status_code == 409
    assert await _tenants_for(prov.db, ORG) == [PRESTAMPED]


async def test_unfinished_setup_is_503_and_the_replay_finishes_it(prov):
    prov.billing["result"] = False
    pending = await prov.request("POST", json=body())
    assert pending.status_code == 503
    detail = pending.json()["detail"]
    assert detail["code"] == "SETUP_PENDING" and detail["pending_steps"] == ["billing"]
    tenant = (await _tenants_for(prov.db, ORG))[0]
    assert detail["workspace_id"] == tenant
    stamp = text("SELECT org_billing_ready_at IS NOT NULL FROM tenants WHERE id = CAST(:t AS uuid)")
    assert (await prov.db.execute(stamp, {"t": tenant})).scalar() is False

    prov.billing["result"] = True
    done = await prov.request("POST", json=body())
    assert done.status_code == 200, done.text
    assert done.json()["workspace_id"] == tenant
    assert (await prov.db.execute(stamp, {"t": tenant})).scalar() is True


async def test_finished_setup_is_not_run_again(prov):
    await prov.request("POST", json=body())
    calls = prov.billing["calls"]
    await prov.request("POST", json=body())
    assert prov.billing["calls"] == calls


async def test_post_is_404_with_the_flag_off_even_for_a_bad_body(prov, monkeypatch):
    monkeypatch.setattr(get_settings(), "PROVISIONING_ENABLED", False, raising=False)
    resp = await prov.request("POST", json={"org_id": "nope"})
    assert resp.status_code == 404
    assert await _tenants_for(prov.db, ORG) == []


async def test_post_without_a_service_token_is_401_before_the_body_is_read(prov):
    resp = await prov.request("POST", json={"org_id": "nope"}, token="not-a-jwt")  # noqa: S106
    assert resp.status_code == 401


def test_owner_uuid_fixture_is_valid():
    assert uuid.UUID(OWNER) and uuid.UUID(ORG)


async def test_post_runs_under_rls_as_the_app_role(prov, monkeypatch):
    """The superuser fixture bypasses RLS; this run is the production posture."""
    from contact_ops.api import auth as auth_mod
    from contact_ops.api import provisioning

    db = prov.db

    @asynccontextmanager
    async def _as_app() -> AsyncGenerator[AsyncSession, None]:
        await db.commit()
        await db.execute(text("SET LOCAL ROLE contact_ops_app"))
        yield db

    monkeypatch.setattr(provisioning, "async_session_maker", _as_app)
    monkeypatch.setattr(auth_mod, "async_session_maker", _as_app)
    await _prestamp(db)
    try:
        created = await prov.request("POST", json=body(ORG_2))
        adopted = await prov.request("POST", json=body(owner=OWNER))
    finally:
        await db.execute(text("RESET ROLE"))
    assert created.status_code == 200, created.text
    assert adopted.status_code == 200, adopted.text
    assert adopted.json()["workspace_id"] == PRESTAMPED
    new_tenant = created.json()["workspace_id"]
    assert await _members(db, new_tenant) == {OWNER: ("admin", "active")}
    assert (await _members(db, PRESTAMPED))[OWNER] == ("admin", "active")
    assert [e["event_type"] for e in await _events(db, PRESTAMPED)] == [
        "tenant.membership_added"
    ]
    stamped = (
        await db.execute(
            text(
                "SELECT org_billing_ready_at IS NOT NULL FROM tenants WHERE id = CAST(:t AS uuid)"
            ),
            {"t": new_tenant},
        )
    ).scalar()
    assert stamped is True


# ===========================================================================
# P3: GET /workspaces?org_id= (find) and GET /workspaces/{id} (check)
# ===========================================================================


async def _personal_tenant(db: AsyncSession) -> str:
    tenant = str(
        (
            await db.execute(
                text("SELECT provision_personal_workspace(:u, :n, :e)"),
                {"u": UC_C, "n": "fixture", "e": "REMOVED"},
            )
        ).scalar()
    )
    await db.commit()
    return tenant


async def test_find_by_org_id_returns_the_org_tenant(prov):
    await _prestamp(prov.db)
    resp = await prov.request("GET", params={"org_id": ORG})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"workspace_id": PRESTAMPED, "status": "active"}


async def test_find_for_an_org_without_a_tenant_is_404(prov):
    await _prestamp(prov.db)
    resp = await prov.request("GET", params={"org_id": ORG_2})
    assert resp.status_code == 404


@pytest.mark.parametrize("params", [{}, {"org_id": "not-a-uuid"}])
async def test_find_needs_a_uuid_org_id(prov, params):
    resp = await prov.request("GET", params=params)
    assert resp.status_code == 422


async def test_check_returns_the_workspace_and_its_state(prov):
    created = await prov.request("POST", json=body())
    tenant = created.json()["workspace_id"]
    resp = await prov.request("GET", f"{BASE}/{tenant}")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"workspace_id": tenant, "status": "active"}


@pytest.mark.parametrize("workspace_id", [str(uuid.uuid4()), "not-a-uuid"])
async def test_check_of_an_unknown_workspace_is_404(prov, workspace_id):
    resp = await prov.request("GET", f"{BASE}/{workspace_id}")
    assert resp.status_code == 404


async def test_a_personal_tenant_is_never_a_workspace(prov):
    personal = await _personal_tenant(prov.db)
    assert (await prov.request("GET", f"{BASE}/{personal}")).status_code == 404


async def test_a_tenant_without_an_org_is_never_a_workspace(prov):
    await _prestamp(prov.db)
    await prov.db.execute(
        text("UPDATE tenants SET ops_center_org_id = NULL WHERE id = CAST(:t AS uuid)"),
        {"t": PRESTAMPED},
    )
    await prov.db.commit()
    assert (await prov.request("GET", f"{BASE}/{PRESTAMPED}")).status_code == 404
    assert (await prov.request("GET", params={"org_id": ORG})).status_code == 404


async def test_a_retired_org_tenant_checks_as_archived_and_is_not_found(prov):
    await _prestamp(prov.db)
    await prov.db.execute(
        text("UPDATE tenants SET deprecated_at = now() WHERE id = CAST(:t AS uuid)"),
        {"t": PRESTAMPED},
    )
    await prov.db.commit()
    check = await prov.request("GET", f"{BASE}/{PRESTAMPED}")
    assert check.status_code == 200
    assert check.json() == {"workspace_id": PRESTAMPED, "status": "archived"}
    assert (await prov.request("GET", params={"org_id": ORG})).status_code == 404


@pytest.mark.parametrize("path", [BASE, f"{BASE}/{PRESTAMPED}"])
async def test_reads_are_404_with_the_flag_off_and_401_without_the_token(
    prov, monkeypatch, path
):
    await _prestamp(prov.db)
    params = {"org_id": ORG} if path == BASE else None
    bad = await prov.request("GET", path, params=params, token="not-a-jwt")  # noqa: S106
    assert bad.status_code == 401
    monkeypatch.setattr(get_settings(), "PROVISIONING_ENABLED", False, raising=False)
    assert (await prov.request("GET", path, params=params)).status_code == 404
