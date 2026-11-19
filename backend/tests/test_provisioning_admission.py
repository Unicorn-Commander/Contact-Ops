# ruff: noqa: F811 (shared fixtures are imported from the P1-P4 and GATE-198 suites)
"""Contract D P5: members are admitted server-side from Ops-Center's answer.

Ops-Center pushes no member-add. While ``PROVISIONING_ENABLED`` is on and
``OPS_CENTER_ENTITLEMENTS_URL`` is set, the first request of each NEW person
token (its ``iat`` later than the last one handled for that person, GATE-327 B)
reads Ops-Center's entitlements answer WITH THAT PERSON'S OWN TOKEN, once per
org tenant here (``?org_id=``), and for every org whose answer names the org,
carries a role and lists ``contact_ops_access``, creates or refreshes an ACTIVE
membership of that org's tenant: Ops-Center owner/admin -> admin, else member.
The write is dated by the time of the read (``authority_at``), so:

  * a read taken before a provisioning DELETE never undoes it (GATE-327 A);
  * an Ops-Center demotion reaches Contact-Ops on the next token (B);
  * a ``suspended`` / ``revoked`` row (a Contact-Ops admin's decision) is
    never lifted;
  * a negative or missing answer removes nothing; a failed read admits
    nothing and keeps every current role.

The request is then authorized by the ACTIVE membership row, as before.

The real JWT middleware runs against the real schema (scratch DB, rolled
back); Ops-Center is an in-process mock transport. Every identity, org id and
token here is invented.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_ops_center_org_claim_gate import (
    _service_token,
    gate,
    rsa_keypair,
)
from tests.test_provisioning_guard import service_token
from tests.test_provisioning_members import _member_path, _row, _set
from tests.test_provisioning_workspaces import (
    ORG,
    ORG_2,
    OWNER,
    PRESTAMPED,
    UC_A,
    UC_B,
    _prestamp,
    body,
    prov,
)

OC_HOST = "ops-center.example.com"
URL = f"https://{OC_HOST}/api/v1/entitlements"
NEWCOMER = "d1d1d1d1-0000-4000-8000-0000000000d1"
ORG_3 = "3c3c3c3c-0000-4000-8000-0000000000f3"


class FakeOpsCenter:
    """Answers per (bearer, org_id); records every call."""

    def __init__(self) -> None:
        self.answers: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str | None]] = []
        self.fail: Exception | None = None
        self.status = 200

    def member(self, org_id: str, role: str = "member", *, access: bool = True) -> None:
        self.answers[org_id] = {
            "org_id": org_id,
            "org_name": "Fixture Org",
            "tier": "team",
            "role": role,
            "entitlements": ["contact_ops_access"] if access else ["meeting_ops_access"],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        bearer = request.headers.get("authorization", "")
        org_id = request.url.params.get("org_id")
        self.calls.append((bearer, org_id))
        if self.fail is not None:
            raise self.fail
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "fictional outage"})
        answer = self.answers.get(org_id or "")
        if answer is None:
            return httpx.Response(200, json={"org_id": None, "role": None, "entitlements": []})
        return httpx.Response(200, json=answer)


@pytest.fixture
def adm(gate, prov, monkeypatch):
    """The real JWT middleware, org claim DORMANT, provisioning ON, Ops-Center faked."""
    from contact_ops.services import control_plane_admission

    s = gate.settings
    monkeypatch.setattr(s, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ROLE_CLAIM", "", raising=False)
    monkeypatch.setattr(s, "PROVISIONING_ENABLED", True, raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ENTITLEMENTS_URL", URL, raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ALLOWED_HOSTS", [OC_HOST], raising=False)
    fake = FakeOpsCenter()
    monkeypatch.setattr(
        control_plane_admission, "_TRANSPORT", httpx.MockTransport(fake.handler)
    )
    monkeypatch.setattr(control_plane_admission, "async_session_maker", _factory(gate.db))
    gate.oc = fake
    gate.prov = prov
    return gate


def _factory(session: AsyncSession) -> Callable[[], Any]:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _ctx() -> Any:
        await session.commit()
        yield session

    return _ctx


async def _org_tenant(g: Any, org_id: str, owner: str = OWNER) -> str:
    resp = await g.prov.request("POST", json=body(org_id, owner=owner))
    assert resp.status_code == 200, resp.text
    return str(resp.json()["workspace_id"])


def _tok(g: Any, sub: str, tenant_id: str = "", *, age: int = 30, **extra: Any) -> str:
    """A person access token issued ``age`` seconds ago."""
    from jose import jwt

    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub, "iss": "https://auth.example.com/realms/uchub",
        "aud": "contact-ops-app", "azp": "contact-ops-app", "typ": "Bearer",
        "iat": now - age, "nbf": now - age, "exp": now + 300,
        "tenant_id": tenant_id or None, **extra,
    }
    claims = {k: v for k, v in claims.items() if v is not None}
    return str(
        jwt.encode(claims, g.keys_pem, algorithm="RS256", headers={"kid": "fictional-test-key"})
    )


@pytest.fixture
def tok(adm, rsa_keypair):
    adm.keys_pem = rsa_keypair["private_pem"]
    return lambda sub, tenant_id="", **kw: _tok(adm, sub, tenant_id, **kw)


async def _sign_in(g: Any, token: str) -> Any:
    """A tenant-less first request: the onboard call a new sign-in makes."""
    return await g.call(token, path="/api/auth/onboard", method="POST", body={})


async def _rows(db: AsyncSession, uc_uid: str) -> dict[str, tuple[str, str]]:
    rows = await db.execute(
        text(
            "SELECT tenant_id::text, role, status FROM user_tenant_membership "
            "WHERE user_uc_uid = :u"
        ),
        {"u": uc_uid},
    )
    return {r[0]: (r[1], r[2]) for r in rows}


# ---------------------------------------------------------------------------
# admission
# ---------------------------------------------------------------------------


async def test_an_ops_center_member_of_one_org_joins_only_that_tenant(adm, tok):
    x = await _org_tenant(adm, ORG)
    y = await _org_tenant(adm, ORG_2)
    adm.oc.member(ORG)
    token = tok(NEWCOMER)
    assert (await _sign_in(adm, token)).status_code == 200
    assert await _rows(adm.db, NEWCOMER) == {x: ("member", "active")}
    assert y not in await _rows(adm.db, NEWCOMER)
    # The person's OWN token went to Ops-Center, once per org tenant here.
    assert {c[0] for c in adm.oc.calls} == {f"Bearer {token}"}
    assert sorted(c[1] for c in adm.oc.calls) == sorted([ORG, ORG_2])
    events = (
        await adm.db.execute(
            text(
                "SELECT event_type, payload FROM action_event "
                "WHERE aggregate_id = CAST(:t AS uuid) AND human_authority = CAST(:u AS uuid)"
            ),
            {"t": x, "u": NEWCOMER},
        )
    ).all()
    assert [e[0] for e in events] == ["tenant.membership_added"]
    assert events[0][1]["ops_center_org_id"] == ORG


async def test_a_person_in_two_orgs_joins_both_with_their_own_roles(adm, tok):
    x = await _org_tenant(adm, ORG)
    y = await _org_tenant(adm, ORG_2)
    adm.oc.member(ORG, role="owner")
    adm.oc.member(ORG_2, role="billing_admin")
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {x: ("admin", "active"), y: ("member", "active")}


async def test_an_org_without_contact_ops_access_admits_nobody(adm, tok):
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG, access=False)
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {}


async def test_an_answer_naming_another_org_admits_nobody(adm, tok):
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    adm.oc.answers[ORG] = {**adm.oc.answers[ORG], "org_id": ORG_3}
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {}


async def test_an_org_with_no_tenant_here_creates_nothing(adm, tok):
    adm.oc.member(ORG_3)
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {}
    found = (
        await adm.db.execute(
            text("SELECT count(*) FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
            {"o": ORG_3},
        )
    ).scalar()
    assert found == 0


@pytest.mark.parametrize(
    "outage",
    [
        pytest.param({"fail": httpx.ConnectError("fictional: unreachable")}, id="unreachable"),
        pytest.param({"fail": httpx.ReadTimeout("fictional: timeout")}, id="timeout"),
        pytest.param({"status": 503}, id="503"),
    ],
)
async def test_ops_center_down_changes_nothing(adm, tok, outage):
    x = await _org_tenant(adm, ORG)
    # A successful read would admit the newcomer and demote the owner.
    adm.oc.member(ORG, role="member")
    for name, value in outage.items():
        setattr(adm.oc, name, value)
    resp = await _sign_in(adm, tok(NEWCOMER))
    assert resp.status_code == 200
    assert await _rows(adm.db, NEWCOMER) == {}
    assert (await adm.call(tok(OWNER, x))).status_code == 200
    assert (await _rows(adm.db, OWNER))[x] == ("admin", "active")
    assert len(adm.oc.calls) == 2


async def test_the_admitted_row_authorizes_the_same_request(adm, tok):
    """A page token naming the org tenant passes on its very first request."""
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    resp = await adm.call(tok(NEWCOMER, x))
    assert resp.status_code == 200
    assert adm.seen[-1]["uc_uid"] == NEWCOMER


async def test_without_an_answer_a_page_token_is_still_refused(adm, tok):
    x = await _org_tenant(adm, ORG)
    resp = await adm.call(tok(NEWCOMER, x))
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# once per new token; demotion within one token lifetime (GATE-327 B)
# ---------------------------------------------------------------------------


async def test_one_read_per_new_token(adm, tok):
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    token = tok(NEWCOMER, age=30)
    for _ in range(3):
        await _sign_in(adm, token)
    assert len(adm.oc.calls) == 1
    await _sign_in(adm, tok(NEWCOMER, age=10))
    assert len(adm.oc.calls) == 2
    # An OLDER token than the last one handled is not a new token.
    await _sign_in(adm, tok(NEWCOMER, age=60))
    assert len(adm.oc.calls) == 2


async def test_an_ops_center_demotion_reaches_the_next_token(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG, role="admin")
    await _sign_in(adm, tok(NEWCOMER, age=30))
    assert (await _rows(adm.db, NEWCOMER))[x] == ("admin", "active")

    adm.oc.member(ORG, role="member")
    resp = await adm.call(tok(NEWCOMER, x, age=10))
    assert resp.status_code == 200
    assert (await _rows(adm.db, NEWCOMER))[x] == ("member", "active")
    # This very request already ran with the demoted role.
    assert "ADMIN" not in adm.seen[-1].get("realm_access", {}).get("roles", [])


async def test_a_failed_read_keeps_the_current_role(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG, role="admin")
    await _sign_in(adm, tok(NEWCOMER, age=30))
    adm.oc.fail = httpx.ConnectError("fictional: unreachable")
    await adm.call(tok(NEWCOMER, x, age=10))
    assert (await _rows(adm.db, NEWCOMER))[x] == ("admin", "active")


async def test_a_negative_answer_removes_nothing(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    await _sign_in(adm, tok(NEWCOMER, age=30))
    adm.oc.answers.clear()
    await adm.call(tok(NEWCOMER, x, age=10))
    assert (await _rows(adm.db, NEWCOMER))[x] == ("member", "active")


# ---------------------------------------------------------------------------
# GATE-327 (A): never undo a removal or lift an admin's decision
# ---------------------------------------------------------------------------


async def test_a_read_before_a_provisioning_removal_does_not_undo_it(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    await _sign_in(adm, tok(NEWCOMER, age=30))
    # Ops-Center removed the person; its DELETE token was minted after the
    # next sign-in read (Ops-Center's clock a little ahead of this host's).
    removal = await adm.prov.request(
        "DELETE", _member_path(NEWCOMER, x), token=service_token(iat=int(time.time()) + 60)
    )
    assert removal.json()["status"] == "removed"
    await _sign_in(adm, tok(NEWCOMER, age=10))
    assert (await _rows(adm.db, NEWCOMER))[x] == ("member", "removed")


async def test_a_read_after_the_removal_readmits(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    await _sign_in(adm, tok(NEWCOMER, age=30))
    # The admission above was read a while ago; Ops-Center removed the person
    # after it, and re-added them before the next sign-in read.
    from datetime import UTC, datetime, timedelta

    await _set(adm.db, NEWCOMER, x, authority_at=datetime.now(UTC) - timedelta(minutes=2))
    removed = await adm.prov.request(
        "DELETE", _member_path(NEWCOMER, x), token=service_token(iat=int(time.time()) - 60)
    )
    assert removed.json()["changed"] is True
    assert (await _rows(adm.db, NEWCOMER))[x][1] == "removed"
    await _sign_in(adm, tok(NEWCOMER, age=10))
    assert (await _rows(adm.db, NEWCOMER))[x] == ("member", "active")


@pytest.mark.parametrize("admin_status", ["suspended", "revoked"])
async def test_an_admin_decision_is_never_lifted(adm, tok, admin_status):
    await _prestamp(adm.db)
    await _set(adm.db, UC_B, PRESTAMPED, status=admin_status)
    adm.oc.member(ORG, role="owner")
    await _sign_in(adm, tok(UC_B))
    assert (await _rows(adm.db, UC_B))[PRESTAMPED] == ("member", admin_status)


async def test_the_last_admin_is_not_demoted_by_an_answer(adm, tok):
    await _prestamp(adm.db)
    adm.oc.member(ORG, role="member")
    await _sign_in(adm, tok(UC_A))
    assert (await _rows(adm.db, UC_A))[PRESTAMPED] == ("admin", "active")


async def test_a_suspended_org_tenant_admits_nobody(adm, tok):
    x = await _org_tenant(adm, ORG)
    await adm.prov.request("PATCH", f"/api/v1/provisioning/workspaces/{x}",
                           json={"state": "suspended"})
    adm.oc.member(ORG)
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {}
    assert adm.oc.calls == []


# ---------------------------------------------------------------------------
# dormancy and token kinds
# ---------------------------------------------------------------------------


async def test_nothing_is_read_while_provisioning_is_off(adm, tok, monkeypatch):
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    monkeypatch.setattr(adm.settings, "PROVISIONING_ENABLED", False, raising=False)
    await _sign_in(adm, tok(NEWCOMER))
    assert adm.oc.calls == [] and await _rows(adm.db, NEWCOMER) == {}


async def test_nothing_is_read_without_the_entitlements_url(adm, tok, monkeypatch):
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    monkeypatch.setattr(adm.settings, "OPS_CENTER_ENTITLEMENTS_URL", "", raising=False)
    await _sign_in(adm, tok(NEWCOMER))
    assert adm.oc.calls == [] and await _rows(adm.db, NEWCOMER) == {}


# R2-1: the person's own bearer goes ONLY to an allow-listed Ops-Center host,
# over https (plain http only to a single-label internal service name). Any
# other URL fails closed: no request is built, so no bearer leaves the process.
@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://elsewhere.example.net/api/v1/entitlements", [OC_HOST]),
        (URL, []),
        (f"http://{OC_HOST}/api/v1/entitlements", [OC_HOST]),
        ("http://10.0.0.7/api/v1/entitlements", ["10.0.0.7"]),
        (f"https://user@{OC_HOST}/api/v1/entitlements", [OC_HOST]),
        (f"https://{OC_HOST}.elsewhere.example.net/api/v1/entitlements", [OC_HOST]),
        ("ftp://ops-center/api/v1/entitlements", ["ops-center"]),
    ],
    ids=["host-not-listed", "empty-list", "http-public", "http-ip", "userinfo", "suffix", "ftp"],
)
async def test_a_url_off_the_allow_list_sends_nothing(adm, tok, monkeypatch, url, allowed):
    from contact_ops.services import control_plane_admission

    logged: list[tuple[str, dict[str, Any]]] = []

    class _Log:
        def __getattr__(self, _level: str) -> Any:
            return lambda event, **kw: logged.append((event, kw))

    monkeypatch.setattr(control_plane_admission, "logger", _Log())
    monkeypatch.setattr(control_plane_admission, "_url_refusal_logged", False, raising=False)
    sent: list[httpx.Request] = []
    monkeypatch.setattr(
        control_plane_admission,
        "_TRANSPORT",
        httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={})),
    )
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    monkeypatch.setattr(adm.settings, "OPS_CENTER_ENTITLEMENTS_URL", url, raising=False)
    monkeypatch.setattr(adm.settings, "OPS_CENTER_ALLOWED_HOSTS", allowed, raising=False)
    await _sign_in(adm, tok(NEWCOMER))
    await _sign_in(adm, tok(NEWCOMER, age=10))
    assert sent == [] and adm.oc.calls == []
    assert await _rows(adm.db, NEWCOMER) == {}
    refusals = [kw for event, kw in logged if event == "control_plane_admission_url_refused"]
    assert len(refusals) == 1, logged
    assert "user@" not in json.dumps(refusals) and "Bearer" not in json.dumps(refusals)


async def test_an_allow_listed_https_host_admits(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG, "admin")
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {x: ("admin", "active")}
    assert [org for _bearer, org in adm.oc.calls] == [ORG]


async def test_plain_http_to_an_internal_service_name_admits(adm, tok, monkeypatch):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    monkeypatch.setattr(
        adm.settings,
        "OPS_CENTER_ENTITLEMENTS_URL",
        "http://ops-center-backend:8084/api/v1/entitlements",
        raising=False,
    )
    monkeypatch.setattr(
        adm.settings, "OPS_CENTER_ALLOWED_HOSTS", ["ops-center-backend"], raising=False
    )
    await _sign_in(adm, tok(NEWCOMER))
    assert await _rows(adm.db, NEWCOMER) == {x: ("member", "active")}


async def test_a_refused_url_is_named_once_at_boot(monkeypatch):
    from contact_ops import main
    from contact_ops.core.config import Settings
    from contact_ops.services import control_plane_admission

    logged: list[str] = []

    class _Log:
        def __getattr__(self, _level: str) -> Any:
            return lambda event, **_kw: logged.append(event)

    monkeypatch.setattr(control_plane_admission, "logger", _Log())
    monkeypatch.setattr(control_plane_admission, "_url_refusal_logged", False)
    s = Settings(PROVISIONING_ENABLED=True, OPS_CENTER_ENTITLEMENTS_URL=URL)
    assert control_plane_admission.entitlements_url_refused(s)
    assert control_plane_admission.entitlements_url_refused(s)
    assert logged == ["control_plane_admission_url_refused"]
    assert main.entitlements_url_refused is control_plane_admission.entitlements_url_refused


def test_the_allow_list_setting_reads_a_comma_list():
    from contact_ops.core.config import Settings

    s = Settings(OPS_CENTER_ALLOWED_HOSTS=" Ops-Center-Backend , ops-center.example.com ,")
    assert s.OPS_CENTER_ALLOWED_HOSTS == ["ops-center-backend", "ops-center.example.com"]
    assert Settings(OPS_CENTER_ALLOWED_HOSTS="").OPS_CENTER_ALLOWED_HOSTS == []


async def test_a_service_account_token_is_never_admitted(adm, tok):
    x = await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    assert (await adm.call(_service_token(adm, x))).status_code == 200
    assert adm.oc.calls == []


async def test_an_undated_token_reads_nothing(adm, tok):
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    await _sign_in(adm, tok(NEWCOMER, iat=None))
    assert adm.oc.calls == []


async def test_no_answer_content_or_token_is_logged(adm, tok, monkeypatch):
    from contact_ops.services import control_plane_admission

    logged: list[str] = []

    class _Log:
        def __getattr__(self, _name: str) -> Any:
            return lambda event, **kw: logged.append(json.dumps([event, kw], default=str))

    monkeypatch.setattr(control_plane_admission, "logger", _Log())
    await _org_tenant(adm, ORG)
    adm.oc.member(ORG)
    adm.oc.answers[ORG]["org_name"] = "fictional-answer-body-marker"
    token = tok(NEWCOMER)
    await _sign_in(adm, token)
    assert logged
    assert not any(token in line or "fictional-answer-body-marker" in line for line in logged)


def test_fixture_ids_are_uuids():
    assert uuid.UUID(NEWCOMER) and uuid.UUID(ORG_3)


async def test_admission_runs_under_rls_as_the_app_role(adm, tok, monkeypatch):
    """The superuser fixture bypasses RLS; this run is the production posture."""
    from contextlib import asynccontextmanager

    from contact_ops.services import control_plane_admission

    x = await _org_tenant(adm, ORG)
    y = await _org_tenant(adm, ORG_2)
    adm.oc.member(ORG, role="admin")
    adm.oc.member(ORG_2)
    db = adm.db

    @asynccontextmanager
    async def _as_app() -> Any:
        await db.commit()
        await db.execute(text("SET LOCAL ROLE contact_ops_app"))
        yield db

    monkeypatch.setattr(control_plane_admission, "async_session_maker", _as_app)
    try:
        await _sign_in(adm, tok(NEWCOMER))
    finally:
        await db.execute(text("RESET ROLE"))
    assert await _rows(db, NEWCOMER) == {x: ("admin", "active"), y: ("member", "active")}
    claimed = (
        await db.execute(
            text("SELECT count(*) FROM provisioning_admission WHERE user_uc_uid = :u"),
            {"u": NEWCOMER},
        )
    ).scalar()
    assert claimed == 1


async def test_the_app_role_sees_only_its_own_admission_row(adm, tok):
    db = adm.db
    await db.execute(
        text(
            "INSERT INTO provisioning_admission (user_uc_uid, token_iat) "
            "VALUES (:a, now()), (:b, now())"
        ),
        {"a": UC_A, "b": UC_B},
    )
    await db.execute(text("SET LOCAL ROLE contact_ops_app"))
    try:
        await db.execute(text("SELECT set_config('app.uc_uid', :u, true)"), {"u": UC_A})
        seen = (await db.execute(text("SELECT user_uc_uid FROM provisioning_admission"))).all()
    finally:
        await db.execute(text("RESET ROLE"))
    assert [r[0] for r in seen] == [UC_A]
