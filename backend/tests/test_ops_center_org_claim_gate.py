"""GATE-198 (b): the Ops-Center org claim is checked on EVERY org-tenant request.

Before this, removing the org claim from a person's token only stopped NEW
joins: their active ``user_tenant_membership`` row stayed, so someone who left
the Ops-Center org kept reading and writing its contacts. Now, while
``OPS_CENTER_ORG_ID_CLAIM`` is set, a human access token of the page or app
clients that names an ORG tenant (``tenants.ops_center_org_id IS NOT NULL``)
must carry that claim with exactly the tenant's org id:

  * claim matches: the request runs as before;
  * claim names ANOTHER org: 403 NOT_A_MEMBER, and the membership is ended
    (``status = 'ended_claim'``, with the time and reason);
  * claim ABSENT (or malformed): 403 only, the row is left alone, because a
    misconfigured Keycloak mapper must never revoke a whole org;
  * an ``ended_claim`` member with a valid claim re-joins through onboarding
    (migration 0056), while an admin's ``suspended`` / ``revoked`` stands.

Every person token is checked, whatever its azp and with or without an
``act`` chain; a token shape that cannot be classified fails closed. Personal
tenants, service-account tokens (told apart by token facts only, GATE-299),
the onboard and switch paths, and every request while the claim name is unset
are unchanged.

The real middleware runs against the real schema (scratch DB, rolled back);
only the JWKS fetch and the audit write are replaced. Every identity and org
id here is invented.
"""

from __future__ import annotations

import json
import time
import types
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from contact_ops.core.config import get_settings
from contact_ops.middleware import jwt_validation
from tests.test_mcp_oauth_discovery import make_rsa_keypair

ISSUER = "https://auth.example.com/realms/uchub"
UC_A = "a1a1a1a1-0000-4000-8000-0000000000a1"
UC_A2 = "a2a2a2a2-0000-4000-8000-0000000000a2"
UC_P = "c1c1c1c1-0000-4000-8000-0000000000c1"
ORG_A = "0a0a0a0a-1111-4111-8111-0000000000aa"
ORG_B = "0b0b0b0b-2222-4222-8222-0000000000bb"
CLAIM = "ops_center_org_id"
ROLE_CLAIM = "ops_center_role"


@pytest.fixture(scope="module")
def rsa_keypair() -> dict[str, Any]:
    return make_rsa_keypair()


def _token(private_pem: str, sub: str, tenant_id: str, **extra: Any) -> str:
    from jose import jwt

    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub,
        "iss": ISSUER,
        "aud": "contact-ops-app",
        "azp": "contact-ops-app",
        "typ": "Bearer",
        "iat": now - 30,
        "nbf": now - 30,
        "exp": now + 300,
        "tenant_id": tenant_id,
        **extra,
    }
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": "fictional-test-key"})


def _session_factory(session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _ctx() -> AsyncGenerator[AsyncSession, None]:
        # Each middleware session starts on what the test already wrote, like a
        # fresh request after a commit; its own rollback undoes only its work.
        await session.commit()
        yield session

    return cast(Any, _ctx)


@pytest.fixture
def gate(db_session, monkeypatch, rsa_keypair):
    s = get_settings()
    monkeypatch.setattr(s, "STANDALONE_MODE", False, raising=False)
    monkeypatch.setattr(s, "KEYCLOAK_ISSUER", ISSUER, raising=False)
    monkeypatch.setattr(s, "KEYCLOAK_AUDIENCE", "contact-ops-mcp", raising=False)
    monkeypatch.setattr(s, "KEYCLOAK_PAGE_CLIENT_IDS", ["contact-ops-app"], raising=False)
    monkeypatch.setattr(s, "MEMBERSHIP_GATE_ENFORCED", False, raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ORG_ID_CLAIM", CLAIM, raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ROLE_CLAIM", ROLE_CLAIM, raising=False)
    monkeypatch.setattr(jwt_validation, "async_session_maker", _session_factory(db_session))
    monkeypatch.setattr(jwt_validation, "verify_brigade_jwt", lambda _token: None)
    getattr(jwt_validation, "_ORG_CLAIM_ABSENT_LOGGED", {}).clear()

    async def events() -> list[dict[str, Any]]:
        """The real membership action_event rows this test wrote (rolled back after)."""
        rows = (await db_session.execute(text(
            "SELECT event_type, payload, actor, aggregate_id::text AS tenant "
            "FROM action_event WHERE event_type LIKE 'tenant.membership_%' "
            "ORDER BY event_type"
        ))).mappings().all()
        return [dict(r) for r in rows]

    async def _refresh(mw: jwt_validation.JWTValidationMiddleware) -> None:
        mw._jwks = {"keys": [rsa_keypair["jwk"]]}
        mw._jwks_expires = time.time() + 300

    monkeypatch.setattr(jwt_validation.JWTValidationMiddleware, "_refresh_jwks", _refresh)
    mw = jwt_validation.JWTValidationMiddleware(app=None, settings=s)

    seen: list[dict[str, Any]] = []

    async def call(
        token: str, *, path: str = "/api/persons", method: str = "GET",
        body: dict[str, Any] | None = None,
    ) -> Response:
        raw = json.dumps(body).encode() if body is not None else b""
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-type", b"application/json"),
            ],
        }

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": raw, "more_body": False}

        async def call_next(request: Request) -> Response:
            seen.append(request.state.jwt_claims)
            return Response("ok", status_code=200)

        return await mw.dispatch(Request(scope, receive), call_next)

    def tok(sub: str, tenant_id: str, **extra: Any) -> str:
        return _token(rsa_keypair["private_pem"], sub, tenant_id, **extra)

    return types.SimpleNamespace(
        db=db_session, call=call, tok=tok, events=events, settings=s, seen=seen
    )


async def _org(db: AsyncSession, uc_uid: str, org_id: str) -> str:
    row = (await db.execute(
        text("SELECT tenant_id FROM provision_org_workspace(:u, CAST(:o AS uuid), 'Fixture Org')"),
        {"u": uc_uid, "o": org_id},
    )).first()
    assert row is not None
    return str(row[0])


async def _member(db: AsyncSession, uc_uid: str, tenant_id: str) -> tuple[Any, ...] | None:
    row = (await db.execute(
        text(
            "SELECT status, role, claim_ended_at IS NOT NULL, claim_ended_reason "
            "FROM user_tenant_membership WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": tenant_id},
    )).first()
    return tuple(row) if row is not None else None


def _refused(resp: Response) -> bool:
    return resp.status_code == 403 and json.loads(bytes(resp.body))["detail"] == "NOT_A_MEMBER"


# ---------------------------------------------------------------------------
# the rule
# ---------------------------------------------------------------------------


async def test_member_with_matching_claim_works(gate):
    t = await _org(gate.db, UC_A, ORG_A)
    resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A}))
    assert resp.status_code == 200
    assert (await _member(gate.db, UC_A, t))[0] == "active"


async def test_claim_naming_another_org_is_refused_and_ends_the_membership(gate):
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    resp = await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B}))
    assert _refused(resp)
    status, role, ended, reason = await _member(gate.db, UC_A2, t)
    assert (status, role, ended) == ("ended_claim", "member", True)
    assert reason == "ops_center_org_claim_mismatch"
    [event] = await gate.events()
    assert (event["event_type"], event["tenant"]) == ("tenant.membership_ended", t)
    assert event["payload"]["status"] == "ended_claim"
    assert event["actor"]["sub"] == UC_A2
    # The other member is untouched.
    assert (await _member(gate.db, UC_A, t))[0] == "active"


async def test_absent_claim_is_refused_and_the_row_is_unchanged(gate):
    t = await _org(gate.db, UC_A, ORG_A)
    before = await _member(gate.db, UC_A, t)
    resp = await gate.call(gate.tok(UC_A, t))
    assert _refused(resp)
    assert await _member(gate.db, UC_A, t) == before
    assert await gate.events() == []


async def test_malformed_claim_is_treated_as_absent(gate):
    """A mapper emitting a name instead of an id must not end every membership."""
    t = await _org(gate.db, UC_A, ORG_A)
    before = await _member(gate.db, UC_A, t)
    assert _refused(await gate.call(gate.tok(UC_A, t, **{CLAIM: "Northwind Fixture Co"})))
    assert await _member(gate.db, UC_A, t) == before


async def test_absent_claim_warns_once_per_user_per_hour(gate, monkeypatch):
    events: list[tuple[str, dict[str, Any]]] = []

    class _Log:
        def warning(self, event: str, **kw: Any) -> None:
            events.append((event, kw))

        def __getattr__(self, _name: str) -> Any:
            return lambda *_a, **_k: None

    monkeypatch.setattr(jwt_validation, "logger", _Log())
    t = await _org(gate.db, UC_A, ORG_A)
    token = gate.tok(UC_A, t)
    for _ in range(3):
        assert _refused(await gate.call(token))
    absent = [kw for e, kw in events if e == "ops_center_org_claim_absent"]
    assert len(absent) == 1
    assert token not in json.dumps(absent)
    assert absent[0]["uc_uid"] == UC_A and absent[0]["tenant_id"] == t


@pytest.fixture
def onboard(gate, monkeypatch):
    """The real POST /api/auth/onboard handler on the gate's session, with the
    Keycloak write, storage/billing setup and the audit write replaced."""
    from contact_ops.api import auth as auth_mod

    monkeypatch.setattr(gate.settings, "KEYCLOAK_SWITCH_CLIENT_SECRET", "fixture-secret",
                        raising=False)
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_NAME_CLAIM", "", raising=False)
    monkeypatch.setattr(auth_mod, "async_session_maker", _session_factory(gate.db))

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(auth_mod, "_set_keycloak_tenant_attributes", _noop)
    monkeypatch.setattr(auth_mod, "_emit_onboard_audit_event", _noop)
    monkeypatch.setattr(auth_mod, "_org_setup_storage", lambda *_a, **_k: _true())
    monkeypatch.setattr(auth_mod, "_org_setup_billing", lambda *_a, **_k: _true())

    async def call(sub: str, *, iat: Any, setup_check: bool = False, **extra: Any) -> int:
        from fastapi import HTTPException

        claims = {"sub": sub, "uc_uid": sub, "iss": ISSUER, "iat": iat, **extra}
        claims = {k: v for k, v in claims.items() if v is not None}
        req = types.SimpleNamespace(state=types.SimpleNamespace(jwt_claims=claims), headers={})
        try:
            await auth_mod.onboard(cast(Any, req), setup_check=setup_check)
        except HTTPException as exc:
            return exc.status_code
        return 200

    return call


async def _true() -> bool:
    return True


async def test_ended_claim_member_rejoins_through_onboarding(gate, onboard):
    """R4-1: a token issued AFTER the end re-joins through onboarding."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"

    fresh = int(time.time()) + 1
    assert await onboard(UC_A2, iat=fresh, tenant_id=t, **{CLAIM: ORG_A}) == 200
    assert (await _member(gate.db, UC_A2, t))[0] == "active"
    assert (await gate.call(gate.tok(UC_A2, t, iat=fresh, **{CLAIM: ORG_A}))).status_code == 200


async def test_old_token_cannot_reactivate_through_onboarding(gate, onboard):
    """R4-1 (codex 65cb48a1 P1): a newer B-claim token ended A; the OLD A token,
    still unexpired, can neither re-join through the page's setup check nor
    through a full onboard, and the row stays ended_claim. Only a token issued
    after the end (fresh Ops-Center authority) re-joins."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    old_iat = int(time.time()) - 60
    old_a = gate.tok(UC_A2, t, iat=old_iat, **{CLAIM: ORG_A})
    assert (await gate.call(old_a)).status_code == 200

    assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    ended = await _member(gate.db, UC_A2, t)
    assert ended[0] == "ended_claim"

    for setup_check in (True, False):
        for claimed in (t, None):
            assert await onboard(
                UC_A2, iat=old_iat, setup_check=setup_check, tenant_id=claimed,
                **{CLAIM: ORG_A, ROLE_CLAIM: "owner"},
            ) == 403
            assert await _member(gate.db, UC_A2, t) == ended
    # No iat at all is no proof of fresh authority either.
    assert await onboard(UC_A2, iat=None, tenant_id=t, **{CLAIM: ORG_A}) == 403
    assert await _member(gate.db, UC_A2, t) == ended
    assert _refused(await gate.call(old_a))

    fresh = int(time.time()) + 1
    assert await onboard(UC_A2, iat=fresh, setup_check=True, tenant_id=t,
                         **{CLAIM: ORG_A}) == 200
    assert (await _member(gate.db, UC_A2, t))[:2] == ("active", "member")
    assert (await gate.call(gate.tok(UC_A2, t, iat=fresh, **{CLAIM: ORG_A}))).status_code == 200


async def test_replayed_old_other_org_token_cannot_end_a_fresh_rejoin(gate, onboard):
    """R5-1 (codex 36690208 P1): a B-claim token ends A; a NEWER A token
    re-joins; replaying the OLD, still-valid B token is refused on REST and MCP
    but does NOT end A again: it lost to the re-join's authority_at. A B token
    issued after the re-join still ends it."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    now = int(time.time())
    old_b = gate.tok(UC_A2, t, iat=now - 30, **{CLAIM: ORG_B})
    assert _refused(await gate.call(old_b))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"
    assert await _authority_at(gate.db, UC_A2, t) == now - 30

    assert await onboard(UC_A2, iat=now - 20, tenant_id=t, **{CLAIM: ORG_A}) == 200
    rejoined = await _member(gate.db, UC_A2, t)
    assert rejoined[0] == "active"
    assert await _authority_at(gate.db, UC_A2, t) == now - 20
    events = await gate.events()

    for _ in range(2):
        assert _refused(await gate.call(old_b))
        assert _refused(await gate.call(old_b, path="/mcp", method="POST", body=LIST_PEOPLE))
    assert await _member(gate.db, UC_A2, t) == rejoined
    assert await _authority_at(gate.db, UC_A2, t) == now - 20
    assert await gate.events() == events
    assert (await gate.call(gate.tok(UC_A2, t, iat=now - 20, **{CLAIM: ORG_A}))
            ).status_code == 200

    assert _refused(await gate.call(gate.tok(UC_A2, t, iat=now - 10, **{CLAIM: ORG_B})))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"
    assert await _authority_at(gate.db, UC_A2, t) == now - 10


@pytest.mark.parametrize("iat", [None, "1700000000", True], ids=["absent", "string", "bool"])
async def test_other_org_token_without_a_numeric_iat_refuses_without_ending(gate, iat):
    """Ending is an authority write: no numeric iat, no write (403 all the same)."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    before = await _member(gate.db, UC_A2, t)
    assert _refused(await gate.call(gate.tok(UC_A2, t, iat=iat, **{CLAIM: ORG_B})))
    assert await _member(gate.db, UC_A2, t) == before
    assert await gate.events() == []


@pytest.mark.parametrize("admin_status", ["suspended", "revoked"])
async def test_admin_suspended_member_with_valid_claim_stays_refused(gate, admin_status):
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    await gate.db.execute(
        text(
            "UPDATE user_tenant_membership SET status = :s "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"s": admin_status, "u": UC_A2, "t": t},
    )
    row = (await gate.db.execute(
        text("SELECT tenant_id FROM provision_org_workspace(:u, CAST(:o AS uuid), '')"),
        {"u": UC_A2, "o": ORG_A},
    )).first()
    assert row is None, "an admin's decision stands against a valid claim"
    assert (await _member(gate.db, UC_A2, t))[0] == admin_status
    # A mismatching claim never overwrites an admin status either.
    assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    assert (await _member(gate.db, UC_A2, t))[0] == admin_status


async def test_dormant_while_the_claim_name_is_unset(gate, monkeypatch):
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    assert (await gate.call(gate.tok(UC_A, t))).status_code == 200
    assert (await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B}))).status_code == 200
    assert (await _member(gate.db, UC_A2, t))[0] == "active"


async def test_personal_tenant_token_is_unaffected(gate):
    personal = str((await gate.db.execute(
        text("SELECT provision_personal_workspace(:u, 'fixture', 'REMOVED')"),
        {"u": UC_P},
    )).scalar())
    assert (await gate.call(gate.tok(UC_P, personal))).status_code == 200
    assert (await gate.call(gate.tok(UC_P, personal, **{CLAIM: ORG_B}))).status_code == 200
    assert (await _member(gate.db, UC_P, personal))[0] == "active"


# ---------------------------------------------------------------------------
# which tokens are checked: every person token; service accounts by facts only
# ---------------------------------------------------------------------------


async def test_agent_service_token_is_not_checked(gate):
    """An agent's own client-credentials token (R2-1's facts) stays exempt."""
    t = await _org(gate.db, UC_A, ORG_A)
    token = _service_token(gate, t, act={"sub": "agent:fixture"})
    assert (await gate.call(token)).status_code == 200


async def test_token_acting_for_a_person_is_checked(gate):
    """R2-3: an exchanged token (sub = the person, act = the agent) is the person's."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    ok = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="contact-ops-mcp", sid="s1",
                  act={"sub": "agent:fixture"}, **{CLAIM: ORG_A})
    assert (await gate.call(ok)).status_code == 200
    gone = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="contact-ops-mcp", sid="s2",
                    act={"sub": "agent:fixture"}, **{CLAIM: ORG_B})
    assert _refused(await gate.call(gone))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"


async def test_unlisted_client_human_token_is_checked(gate, monkeypatch):
    """R2-3: azp outside the allow-list is only warned about while not enforced,
    so the org check must still run for it."""
    monkeypatch.setattr(gate.settings, "TENANT_CLAIM_AZP_ENFORCE", False, raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    ok = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="fixture-unlisted", **{CLAIM: ORG_A})
    assert (await gate.call(ok)).status_code == 200
    assert _refused(await gate.call(
        gate.tok(UC_A, t, aud="contact-ops-mcp", azp="fixture-unlisted")
    ))
    gone = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="fixture-unlisted", **{CLAIM: ORG_B})
    assert _refused(await gate.call(gone))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"


async def test_person_session_through_a_service_client_is_checked(gate, monkeypatch):
    monkeypatch.setattr(gate.settings, "OPS_CENTER_SERVICE_CLIENT_IDS",
                        ["fixture-sync"], raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    person = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="fixture-sync",
                      sid="fixture-session")
    assert _refused(await gate.call(person))


@pytest.mark.parametrize(
    "extra",
    [
        {"typ": None},  # untyped: cannot tell an access token from anything else
        {"client_id": "contact-ops-mcp"},  # client-credentials marker, facts fail
        {"clientId": "fixture-other"},
    ],
)
async def test_unclassifiable_token_fails_closed_without_touching_rows(gate, extra):
    """R2-3: a shape that is neither a person's nor a service account's refuses,
    even with the right org claim, and never ends a membership."""
    t = await _org(gate.db, UC_A, ORG_A)
    before = await _member(gate.db, UC_A, t)
    for org in (ORG_A, ORG_B):
        token = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                         **{CLAIM: org, **extra})
        assert _refused(await gate.call(token))
    assert await _member(gate.db, UC_A, t) == before


async def test_every_token_shape_is_dormant_while_the_claim_name_is_unset(gate, monkeypatch):
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    for extra in (
        {"azp": "fixture-unlisted"},
        {"act": {"sub": "agent:fixture"}},
        {"typ": None},
        {"client_id": "contact-ops-mcp"},
    ):
        token = gate.tok(UC_A, t, **{"aud": "contact-ops-mcp", "azp": "contact-ops-mcp",
                                     CLAIM: ORG_B, **extra})
        assert (await gate.call(token)).status_code == 200
    assert (await _member(gate.db, UC_A, t))[0] == "active"


def _service_token(gate: Any, tenant_id: str, **extra: Any) -> str:
    """A Keycloak client-credentials token: the facts only Keycloak sets."""
    claims: dict[str, Any] = {
        "aud": "contact-ops-mcp",
        "azp": "contact-ops-mcp",
        "client_id": "contact-ops-mcp",
        "preferred_username": "service-account-contact-ops-mcp",
        **extra,
    }
    return gate.tok(UC_A, tenant_id, **claims)


async def test_service_account_token_is_not_checked(gate):
    t = await _org(gate.db, UC_A, ORG_A)
    assert (await gate.call(_service_token(gate, t))).status_code == 200
    # Keycloak's older claim name for the same fact.
    legacy = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                      clientId="contact-ops-mcp",
                      preferred_username="service-account-contact-ops-mcp")
    assert (await gate.call(legacy)).status_code == 200


async def test_person_with_a_service_account_username_is_still_checked(gate):
    """GATE-299: a person can self-register the e-mail "service-account-x@...".

    The username is chosen by the person, so it identifies nothing: with an
    org claim naming another org the request is refused and the row ended.
    """
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    for azp in ("contact-ops-app", "contact-ops-mcp"):
        token = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp=azp, sid="fixture-session",
                         preferred_username="REMOVED",
                         **{CLAIM: ORG_B})
        assert _refused(await gate.call(token))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"


@pytest.mark.parametrize(
    "extra",
    [
        {"sid": "fixture-session"},  # a sign-in session: not client credentials
        {"session_state": "fixture-session"},
        {"client_id": "contact-ops-app"},  # azp != client_id
        {"preferred_username": "service-account-other"},  # username != client
        {"preferred_username": "REMOVED"},
    ],
)
async def test_service_account_facts_must_all_hold(gate, extra):
    t = await _org(gate.db, UC_A, ORG_A)
    assert _refused(await gate.call(_service_token(gate, t, **extra)))
    assert (await _member(gate.db, UC_A, t))[0] == "active"


SYNC_SERVICE = {
    "aud": "contact-ops-mcp",
    "azp": "fixture-sync",
    "client_id": "fixture-sync",
    "preferred_username": "service-account-fixture-sync",
}


async def test_service_client_list_only_narrows(gate, monkeypatch):
    """R3-2: the list never exempts by azp alone. A listed client's token is
    exempt only with every service fact; an unlisted client's service token
    is checked once the list is set."""
    monkeypatch.setattr(gate.settings, "OPS_CENTER_SERVICE_CLIENT_IDS",
                        ["fixture-sync"], raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    assert (await gate.call(gate.tok(UC_A, t, **SYNC_SERVICE))).status_code == 200
    assert _refused(await gate.call(_service_token(gate, t)))
    assert (await _member(gate.db, UC_A, t))[0] == "active"


async def test_sessionless_person_token_from_a_listed_client_is_checked(gate, monkeypatch):
    """R3-2: a session-less token from a listed azp with no service facts is a
    person's: with a claim naming another org it is refused and ends the row."""
    monkeypatch.setattr(gate.settings, "OPS_CENTER_SERVICE_CLIENT_IDS",
                        ["fixture-sync"], raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    assert _refused(await gate.call(gate.tok(UC_A, t, aud="contact-ops-mcp",
                                             azp="fixture-sync")))
    assert (await _member(gate.db, UC_A, t))[0] == "active"
    gone = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="fixture-sync", **{CLAIM: ORG_B})
    assert _refused(await gate.call(gone))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"


@pytest.mark.parametrize("session", [{}, {"sid": "fixture-session"}])
async def test_delegated_person_token_through_a_listed_client_is_checked(
    gate, monkeypatch, session
):
    """R3-2: a token exchanged through a listed service client to act for a
    person (sub = the person, ``act`` = the agent) has no service facts, so
    it is the person's and is checked in full."""
    monkeypatch.setattr(gate.settings, "OPS_CENTER_SERVICE_CLIENT_IDS",
                        ["fixture-sync"], raising=False)
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    via = {"aud": "contact-ops-mcp", "azp": "fixture-sync",
           "act": {"sub": "service-account-fixture-sync"}, **session}
    assert _refused(await gate.call(gate.tok(UC_A, t, **via)))
    assert (await gate.call(gate.tok(UC_A, t, **via, **{CLAIM: ORG_A}))).status_code == 200
    assert _refused(await gate.call(gate.tok(UC_A2, t, **via, **{CLAIM: ORG_B})))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"


async def test_mcp_client_human_token_is_checked(gate):
    t = await _org(gate.db, UC_A, ORG_A)
    token = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="contact-ops-mcp")
    assert _refused(await gate.call(token))


async def test_onboard_and_switch_paths_authorize_themselves(gate):
    t = await _org(gate.db, UC_A, ORG_A)
    token = gate.tok(UC_A, t, **{CLAIM: ORG_B})
    for path in (jwt_validation.ONBOARD_PATH, jwt_validation.SWITCH_WORKSPACE_PATH):
        assert (await gate.call(token, path=path, method="POST")).status_code == 200
    assert (await _member(gate.db, UC_A, t))[0] == "active"


async def test_lookup_failure_refuses_with_503(gate, monkeypatch):
    @asynccontextmanager
    async def _broken() -> AsyncGenerator[Any, None]:
        raise RuntimeError("fixture outage")
        yield  # pragma: no cover

    t = await _org(gate.db, UC_A, ORG_A)
    monkeypatch.setattr(jwt_validation, "async_session_maker", _broken)
    resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A}))
    assert resp.status_code == 503


async def test_ended_claim_write_is_scoped_by_rls_as_the_app_role(gate):
    """The end-membership write runs as the RLS-subject app role, tenant-bound."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    await gate.db.execute(text("SET LOCAL ROLE contact_ops_app"))
    try:
        assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    finally:
        await gate.db.execute(text("RESET ROLE"))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"


# ---------------------------------------------------------------------------
# R2-5: the ended row and its event commit together, or neither does
# ---------------------------------------------------------------------------


async def _failing_event(db: AsyncSession, **_kwargs: Any) -> None:
    """Make the event insert fail inside the real transaction."""
    await db.execute(text("SELECT 1 / 0"))


async def test_event_failure_leaves_the_membership_active_and_a_retry_repairs(
    gate, monkeypatch
):
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    token = gate.tok(UC_A2, t, **{CLAIM: ORG_B})

    real = jwt_validation._insert_membership_event
    monkeypatch.setattr(jwt_validation, "_insert_membership_event", _failing_event)
    assert _refused(await gate.call(token)), "the request is refused all the same"
    assert (await _member(gate.db, UC_A2, t))[:3] == ("active", "member", False)
    assert await gate.events() == []

    monkeypatch.setattr(jwt_validation, "_insert_membership_event", real)
    assert _refused(await gate.call(token))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"
    assert [e["event_type"] for e in await gate.events()] == ["tenant.membership_ended"]


async def test_role_event_failure_keeps_the_old_role_and_refuses(gate, monkeypatch):
    """A demotion that cannot be recorded is not applied, and the request does
    not run on the stale role either (503, fail closed)."""
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    monkeypatch.setattr(jwt_validation, "_insert_membership_event", _failing_event)
    resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A, ROLE_CLAIM: "member"}))
    assert resp.status_code == 503
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    assert await gate.events() == []


# ===========================================================================
# GATE-198 (c): the tenant role follows the Ops-Center role on every request
# ===========================================================================


async def _org_as(db: AsyncSession, uc_uid: str, org_id: str, role: str) -> str:
    row = (await db.execute(
        text("SELECT tenant_id FROM provision_org_workspace(:u, CAST(:o AS uuid), '', :r)"),
        {"u": uc_uid, "o": org_id, "r": role},
    )).first()
    assert row is not None
    return str(row[0])


async def _authority_at(db: AsyncSession, uc_uid: str, tenant_id: str) -> Any:
    return (await db.execute(
        text(
            "SELECT extract(epoch FROM authority_at)::bigint FROM user_tenant_membership "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": tenant_id},
    )).scalar()


async def test_role_change_in_the_claim_is_reflected_on_the_next_request(gate):
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    now = int(time.time())
    up = await gate.call(gate.tok(UC_A, t, iat=now - 20, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"}))
    assert up.status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    assert await _authority_at(gate.db, UC_A, t) == now - 20
    assert [e["payload"]["role"] for e in await gate.events()] == ["admin"]

    down = await gate.call(gate.tok(UC_A, t, iat=now - 10,
                                    **{CLAIM: ORG_A, ROLE_CLAIM: "member"}))
    assert down.status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "member")
    assert await _authority_at(gate.db, UC_A, t) == now - 10
    events = await gate.events()
    assert [e["event_type"] for e in events] == ["tenant.membership_role_changed"] * 2
    assert sorted(e["payload"]["role"] for e in events) == ["admin", "member"]


async def test_replayed_older_owner_token_cannot_reverse_a_demotion(gate):
    """R4-2 (codex 65cb48a1 P2): owner token, then a NEWER member token demotes,
    then the OLD owner token is replayed: the row stays member and the request
    runs as STAFF (the row's current role), never ADMIN. Nothing is written."""
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    now = int(time.time())
    owner = gate.tok(UC_A, t, iat=now - 20, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    member = gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "member"})
    assert (await gate.call(owner)).status_code == 200
    assert _effective_role(gate) == "ADMIN"
    assert (await gate.call(member)).status_code == 200
    assert _effective_role(gate) == "STAFF"
    after_demotion = await _member(gate.db, UC_A, t)
    assert after_demotion[:2] == ("active", "member")
    events = await gate.events()

    for _ in range(2):
        assert (await gate.call(owner)).status_code == 200
        assert _effective_role(gate) == "STAFF"
        assert (await gate.call(owner, path="/mcp", method="POST", body=LIST_PEOPLE)
                ).status_code == 200
        assert _effective_role(gate) == "STAFF"
    assert await _member(gate.db, UC_A, t) == after_demotion
    assert await _authority_at(gate.db, UC_A, t) == now - 10
    assert await gate.events() == events


async def test_same_role_confirmation_stamps_authority_so_an_older_demotion_loses(gate):
    """R5-2 (codex 36690208 P2): owner t1, member t2, owner t3. t3 names the
    row's current role, yet it is newer authority: it stamps authority_at = t3
    (no role change, no event). Replaying t2 then does NOT demote."""
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    now = int(time.time())
    owner_t1 = gate.tok(UC_A, t, iat=now - 30, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    member_t2 = gate.tok(UC_A, t, iat=now - 20, **{CLAIM: ORG_A, ROLE_CLAIM: "member"})
    owner_t3 = gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    assert (await gate.call(owner_t1)).status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    events = await gate.events()

    assert (await gate.call(owner_t3)).status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    assert await _authority_at(gate.db, UC_A, t) == now - 10
    assert await gate.events() == events

    for path, body in (("/api/persons", None), ("/mcp", LIST_PEOPLE)):
        resp = await gate.call(member_t2, path=path, method="POST" if body else "GET",
                               body=body)
        assert resp.status_code == 200
        assert _effective_role(gate) == "ADMIN"
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    assert await _authority_at(gate.db, UC_A, t) == now - 10
    assert await gate.events() == events


async def test_unstamped_0056_row_is_stamped_by_a_confirmation(gate):
    """R5-2: a row joined before 0057 (the 4-arg DEFINER) has NULL
    authority_at. The first dated token acts on it; a same-role token stamps
    it, after which an older demoting token loses."""
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    assert await _authority_at(gate.db, UC_A, t) is None
    now = int(time.time())
    assert (await gate.call(
        gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "admin"})
    )).status_code == 200
    assert await _authority_at(gate.db, UC_A, t) == now - 10
    assert (await gate.call(
        gate.tok(UC_A, t, iat=now - 20, **{CLAIM: ORG_A, ROLE_CLAIM: "member"})
    )).status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    assert _effective_role(gate) == "ADMIN"
    assert await gate.events() == []


async def test_confirmation_writes_once_per_newer_token_not_per_request(gate):
    """The same-role stamp is one conditional UPDATE per NEWER token: the row
    version (xmin) moves on the first request with t2 and never again for t2,
    nor for an older, same-second, undated or role-less token."""
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    now = int(time.time())

    async def version() -> str:
        return str((await gate.db.execute(
            text(
                "SELECT xmin::text FROM user_tenant_membership "
                "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
            ),
            {"u": UC_A, "t": t},
        )).scalar())

    start = await version()
    t2 = gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "admin"})
    assert (await gate.call(t2)).status_code == 200
    stamped = await version()
    assert stamped != start
    for token in (
        t2,
        t2,
        gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "admin"}),
        gate.tok(UC_A, t, iat=now - 20, **{CLAIM: ORG_A, ROLE_CLAIM: "admin"}),
        gate.tok(UC_A, t, iat=None, **{CLAIM: ORG_A, ROLE_CLAIM: "admin"}),
        gate.tok(UC_A, t, iat=now - 5, **{CLAIM: ORG_A}),
    ):
        assert (await gate.call(token)).status_code == 200
        assert await version() == stamped
    assert await _authority_at(gate.db, UC_A, t) == now - 10


async def test_older_member_token_cannot_reverse_a_promotion(gate):
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    now = int(time.time())
    old_member = gate.tok(UC_A, t, iat=now - 20, **{CLAIM: ORG_A, ROLE_CLAIM: "member"})
    assert (await gate.call(
        gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    )).status_code == 200
    assert (await gate.call(old_member)).status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")
    assert _effective_role(gate) == "ADMIN"


@pytest.mark.parametrize("iat", [None, "1700000000", True], ids=["absent", "string", "bool"])
async def test_role_claim_without_a_numeric_iat_changes_nothing(gate, iat):
    """No iat is no proof of when Ops-Center said so: the row keeps its role."""
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    resp = await gate.call(gate.tok(UC_A, t, iat=iat, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"}))
    assert resp.status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "member")
    assert _effective_role(gate) == "STAFF"
    assert await gate.events() == []


async def test_role_applies_from_a_token_at_the_same_instant_never(gate):
    """Strictly later only: a token issued in the same second as the last
    change does not override it (Keycloak iat is whole seconds)."""
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    now = int(time.time())
    assert (await gate.call(
        gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    )).status_code == 200
    assert (await gate.call(
        gate.tok(UC_A, t, iat=now - 10, **{CLAIM: ORG_A, ROLE_CLAIM: "member"})
    )).status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "admin")


async def test_unchanged_role_writes_nothing(gate):
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A, ROLE_CLAIM: "admin"}))
    assert resp.status_code == 200
    assert await gate.events() == []


@pytest.mark.parametrize("held", ["admin", "member"])
async def test_missing_role_claim_neither_promotes_nor_demotes(gate, held):
    t = await _org_as(gate.db, UC_A, ORG_A, held)
    for extra in ({}, {ROLE_CLAIM: ""}, {ROLE_CLAIM: []}):
        resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A, **extra}))
        assert resp.status_code == 200
        assert (await _member(gate.db, UC_A, t))[:2] == ("active", held)
    assert await gate.events() == []


async def test_role_sync_is_dormant_while_the_role_claim_is_unset(gate, monkeypatch):
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ROLE_CLAIM", "", raising=False)
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"}))
    assert resp.status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "member")


async def test_role_claim_never_changes_membership_itself(gate):
    """An owner claim does not re-activate an ended or suspended membership."""
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    await _org_as(gate.db, UC_A2, ORG_A, "member")
    for status in ("ended_claim", "suspended"):
        await gate.db.execute(
            text(
                "UPDATE user_tenant_membership SET status = :s "
                "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
            ),
            {"s": status, "u": UC_A2, "t": t},
        )
        resp = await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_A, ROLE_CLAIM: "owner"}))
        assert resp.status_code == 403
        assert (await _member(gate.db, UC_A2, t))[:2] == (status, "member")
    assert await gate.events() == []


async def test_role_claim_is_ignored_on_a_personal_tenant(gate):
    personal = str((await gate.db.execute(
        text("SELECT provision_personal_workspace(:u, 'fixture', 'REMOVED')"),
        {"u": UC_P},
    )).scalar())
    before = await _member(gate.db, UC_P, personal)
    resp = await gate.call(gate.tok(UC_P, personal, **{ROLE_CLAIM: "member"}))
    assert resp.status_code == 200
    assert await _member(gate.db, UC_P, personal) == before


# ===========================================================================
# R2-2: ending the membership ends every credential tied to it
# ===========================================================================


async def _pat(db: AsyncSession, uc_uid: str, tenant_id: str) -> str:
    import hashlib
    import secrets

    token = "co_pat_" + secrets.token_urlsafe(24)
    await db.execute(
        text(
            "INSERT INTO personal_access_tokens "
            "(tenant_id, user_uc_uid, display_name, token_hash, last_4) "
            "VALUES (CAST(:t AS uuid), :u, 'fixture laptop', :h, :l)"
        ),
        {"t": tenant_id, "u": uc_uid, "h": hashlib.sha256(token.encode()).digest(),
         "l": token[-4:]},
    )
    return token


@pytest.fixture
def pat_gate(gate, monkeypatch):
    async def _no_mark(_self: Any, _pat_id: str) -> None:
        return None

    monkeypatch.setattr(jwt_validation.JWTValidationMiddleware, "_mark_pat_used", _no_mark)
    return gate


async def test_pat_stops_when_the_org_membership_is_ended(pat_gate):
    gate = pat_gate
    assert gate.settings.MEMBERSHIP_GATE_ENFORCED is False
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    pat = await _pat(gate.db, UC_A2, t)
    assert (await gate.call(pat)).status_code == 200

    assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"
    assert (await gate.call(pat)).status_code == 401


async def test_pat_org_check_runs_as_the_app_role(pat_gate):
    """The org-tenant read behind the PAT gate passes tenants RLS as the app role."""
    gate = pat_gate
    t = await _org(gate.db, UC_A, ORG_A)
    pat = await _pat(gate.db, UC_A, t)
    await gate.db.execute(text("SET LOCAL ROLE contact_ops_app"))
    try:
        assert (await gate.call(pat)).status_code == 200
        await gate.db.execute(text("RESET ROLE"))
        await gate.db.execute(text(
            "UPDATE user_tenant_membership SET status = 'ended_claim' "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ), {"u": UC_A, "t": t})
        await gate.db.execute(text("SET LOCAL ROLE contact_ops_app"))
        assert (await gate.call(pat)).status_code == 401
    finally:
        await gate.db.execute(text("RESET ROLE"))


@pytest.mark.parametrize("status", ["suspended", "revoked"])
async def test_pat_on_an_org_tenant_needs_an_active_membership(pat_gate, status):
    gate = pat_gate
    t = await _org(gate.db, UC_A, ORG_A)
    pat = await _pat(gate.db, UC_A, t)
    await gate.db.execute(
        text("UPDATE user_tenant_membership SET status = :s "
             "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"),
        {"s": status, "u": UC_A, "t": t},
    )
    assert (await gate.call(pat)).status_code == 401


async def test_pat_is_dormant_and_personal_tenants_unchanged(pat_gate, monkeypatch):
    """Off the org path a PAT whose owner is an ACTIVE member keeps working:
    in a personal tenant (the owner's own admin row) and in an org tenant
    while the Ops-Center org-claim gate is dormant."""
    gate = pat_gate
    t = await _org(gate.db, UC_A, ORG_A)
    personal = str((await gate.db.execute(
        text("SELECT provision_personal_workspace(:u, 'fixture', 'REMOVED')"),
        {"u": UC_P},
    )).scalar())
    assert (await _member(gate.db, UC_P, personal))[:2] == ("active", "admin")
    org_pat = await _pat(gate.db, UC_A, t)
    personal_pat = await _pat(gate.db, UC_P, personal)
    assert (await gate.call(personal_pat)).status_code == 200
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    assert (await gate.call(org_pat)).status_code == 200


async def test_suspended_owner_pat_is_refused_off_the_org_path(pat_gate, monkeypatch):
    """CNT59-R2-1/R3-1: a PAT never outlives its owner's membership. A
    suspended owner's PAT is refused in a personal tenant and in an org
    tenant with the org-claim gate dormant, whatever MEMBERSHIP_GATE_ENFORCED
    says (the old behaviour let both through)."""
    gate = pat_gate
    t = await _org(gate.db, UC_A, ORG_A)
    personal = str((await gate.db.execute(
        text("SELECT provision_personal_workspace(:u, 'fixture', 'REMOVED')"),
        {"u": UC_P},
    )).scalar())
    org_pat = await _pat(gate.db, UC_A, t)
    personal_pat = await _pat(gate.db, UC_P, personal)
    await gate.db.execute(text(
        "UPDATE user_tenant_membership SET status = 'suspended' "
        "WHERE tenant_id IN (CAST(:t AS uuid), CAST(:p AS uuid))"
    ), {"t": t, "p": personal})
    assert gate.settings.MEMBERSHIP_GATE_ENFORCED is False
    assert (await gate.call(personal_pat)).status_code == 401
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    assert (await gate.call(org_pat)).status_code == 401


async def test_carddav_app_password_stops_when_the_org_membership_is_ended(gate):
    """lookup_carddav_app_passwords returns only ACTIVE memberships, so an
    ended_claim row ends every app password for that org tenant."""
    from contact_ops.carddav.auth import _verify_password_any_tenant, hash_app_password

    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    secret = "fixture-app-password-0001"  # noqa: S105 (invented fixture)
    await gate.db.execute(
        text(
            "INSERT INTO carddav_app_passwords "
            "(tenant_id, user_id, device_label, password_hash, last_4_chars) "
            "VALUES (CAST(:t AS uuid), :u, 'Fixture phone', :h, :l)"
        ),
        {"t": t, "u": UC_A2, "h": hash_app_password(secret), "l": secret[-4:]},
    )
    row, tenant = await _verify_password_any_tenant(gate.db, username=UC_A2, password=secret)
    assert row is not None and str(tenant.id) == t

    assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    assert (await _member(gate.db, UC_A2, t))[0] == "ended_claim"
    row, tenant = await _verify_password_any_tenant(gate.db, username=UC_A2, password=secret)
    assert (row, tenant) == (None, None)


# ===========================================================================
# R2-4: on an org tenant the Ops-Center-fed membership role is the authority
# ===========================================================================


def _effective_role(gate: Any) -> str:
    from contact_ops.mcp.rbac import get_role

    return get_role(gate.seen[-1])


REALM_ADMIN = {"realm_access": {"roles": ["ADMIN", "default-roles-uchub", "offline_access"]}}


async def test_ops_center_demotion_removes_tenant_admin_despite_realm_admin(gate):
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    resp = await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A, ROLE_CLAIM: "member"},
                                    **REALM_ADMIN))
    assert resp.status_code == 200
    assert (await _member(gate.db, UC_A, t))[:2] == ("active", "member")
    assert _effective_role(gate) == "STAFF"
    # Realm roles that are not tenant authority are kept.
    assert "offline_access" in gate.seen[-1]["realm_access"]["roles"]


async def test_org_demotion_cannot_use_platform_admin_tools(gate):
    """An org membership role cannot retain platform authority from realm ADMIN."""
    from contact_ops.mcp.errors import INSUFFICIENT_ROLE, TENANT_MISMATCH, ToolError
    from contact_ops.mcp.tools import tenancy

    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    assert (await gate.call(gate.tok(
        UC_A, t, **{CLAIM: ORG_A, ROLE_CLAIM: "member"}, **REALM_ADMIN
    ))).status_code == 200
    ctx = types.SimpleNamespace(claims=gate.seen[-1], tenant_id=uuid.UUID(t))
    requests = [
        (
            tenancy.create_tenant,
            tenancy.CreateTenantInput(
                slug="org-demotion-test", display_name="Org demotion test",
                owner_user_id=uuid.uuid4(),
            ),
        ),
        (
            tenancy.update_tenant_settings,
            tenancy.UpdateTenantSettingsInput(tenant_id=uuid.UUID(t), etag="e"),
        ),
        (
            tenancy.grant_workspace_access,
            tenancy.GrantWorkspaceAccessInput(user_uc_uid="fictional-member", role="member"),
        ),
    ]
    for handler, request in requests:
        with pytest.raises(ToolError) as exc:
            await handler(ctx, request)
        assert exc.value.code == INSUFFICIENT_ROLE

    with pytest.raises(ToolError) as exc:
        await tenancy.update_tenant_settings(
            ctx,
            tenancy.UpdateTenantSettingsInput(tenant_id=uuid.uuid4(), etag="e"),
        )
    assert exc.value.code == TENANT_MISMATCH


async def test_org_tenant_admin_comes_from_the_membership(gate):
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    assert (await gate.call(gate.tok(UC_A, t, **{CLAIM: ORG_A}))).status_code == 200
    assert _effective_role(gate) == "ADMIN"


async def test_realm_role_never_lifts_an_org_member(gate, monkeypatch):
    """Also with no role claim configured: the row (member) decides."""
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ROLE_CLAIM", "", raising=False)
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    for roles in (["ADMIN"], ["MANAGER"], "ADMIN"):
        token = gate.tok(UC_A, t, realm_access={"roles": roles}, **{CLAIM: ORG_A})
        assert (await gate.call(token)).status_code == 200
        assert _effective_role(gate) == "STAFF"


async def test_org_tenant_without_a_membership_is_refused_not_client(gate):
    """R3-1: with the org claim configured, a person on an org tenant needs an
    ACTIVE row whatever MEMBERSHIP_GATE_ENFORCED says (off here); no row is 403,
    never a fallback to CLIENT, and realm ADMIN does not help."""
    t = await _org_as(gate.db, UC_A, ORG_A, "admin")
    token = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                     **{CLAIM: ORG_A}, **REALM_ADMIN)
    assert _refused(await gate.call(token))
    assert _refused(await gate.call(token, path="/mcp", method="POST", body=LIST_PEOPLE))
    assert gate.seen == []
    assert await _member(gate.db, UC_A2, t) is None


LIST_PEOPLE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "list_people", "arguments": {}},
}


async def test_older_matching_token_is_refused_once_a_newer_one_ended_the_row(gate):
    """R3-1: an unexpired older token whose org claim still matches stops at
    once when a newer token (claim naming another org) ended the row: on MCP
    list_people, on REST, for the MCP and the page client. Nothing reaches a
    route or tool, and the refusal writes nothing more."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    old_mcp = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                       **{CLAIM: ORG_A})
    old_page = gate.tok(UC_A2, t, **{CLAIM: ORG_A})
    mcp = {"path": "/mcp", "method": "POST", "body": LIST_PEOPLE}
    assert (await gate.call(old_mcp, **mcp)).status_code == 200
    assert (await gate.call(old_page)).status_code == 200

    assert _refused(await gate.call(gate.tok(UC_A2, t, **{CLAIM: ORG_B})))
    after_end = await _member(gate.db, UC_A2, t)
    assert after_end[0] == "ended_claim"
    reached = len(gate.seen)

    assert _refused(await gate.call(old_mcp, **mcp))
    assert _refused(await gate.call(old_mcp))
    assert _refused(await gate.call(old_page))
    assert _refused(await gate.call(old_page, **mcp))
    assert len(gate.seen) == reached
    assert await _member(gate.db, UC_A2, t) == after_end
    assert [e["event_type"] for e in await gate.events()] == ["tenant.membership_ended"]


@pytest.mark.parametrize("status", ["suspended", "revoked"])
async def test_admin_ended_member_with_a_matching_claim_is_refused(gate, status):
    """R3-1: an admin's suspend/revoke stops a matching-claim token too, on
    MCP and REST, and the refusal leaves the row as the admin set it."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    await gate.db.execute(text(
        "UPDATE user_tenant_membership SET status = :s "
        "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
    ), {"s": status, "u": UC_A2, "t": t})
    token = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                     **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    assert _refused(await gate.call(token, path="/mcp", method="POST", body=LIST_PEOPLE))
    assert _refused(await gate.call(token))
    assert gate.seen == []
    assert (await _member(gate.db, UC_A2, t))[:2] == (status, "member")


async def test_platform_admin_override_is_off_the_org_tenant_only(gate):
    """The one platform-admin override: realm ADMIN on a token that names a
    NON-org tenant keeps today's max(realm, membership) role, so cross-tenant
    admin tools still work from a personal workspace. Service tokens on an org
    tenant also keep their realm role."""
    personal = str((await gate.db.execute(
        text("SELECT provision_personal_workspace(:u, 'fixture', 'REMOVED')"),
        {"u": UC_P},
    )).scalar())
    await gate.db.execute(text(
        "UPDATE user_tenant_membership SET role = 'member' "
        "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
    ), {"u": UC_P, "t": personal})
    assert (await gate.call(gate.tok(UC_P, personal, **REALM_ADMIN))).status_code == 200
    assert _effective_role(gate) == "ADMIN"

    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    assert (await gate.call(_service_token(gate, t, **REALM_ADMIN))).status_code == 200
    assert _effective_role(gate) == "ADMIN"


async def test_realm_admin_kept_while_dormant(gate, monkeypatch):
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    t = await _org_as(gate.db, UC_A, ORG_A, "member")
    assert (await gate.call(gate.tok(UC_A, t, **REALM_ADMIN))).status_code == 200
    assert _effective_role(gate) == "ADMIN"


# ---------------------------------------------------------------------------
# R6 (codex 448ef9a5 P2): an end landing mid-check never reaches a handler
# ---------------------------------------------------------------------------

_LANDING = {
    "revoked": "UPDATE user_tenant_membership SET status = 'revoked' "
    "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)",
    "ended_claim": "UPDATE user_tenant_membership SET status = 'ended_claim', "
    "claim_ended_at = now(), claim_ended_reason = 'fixture' "
    "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)",
}


@pytest.mark.parametrize("status", sorted(_LANDING))
async def test_end_landing_before_the_role_update_is_refused(gate, monkeypatch, status):
    """An admin revocation or a concurrent ended_claim lands between the
    check's first read (row active) and its role UPDATE: the UPDATE matches no
    row, and the request is refused 403 at once; MCP list_people never runs."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    real_execute = gate.db.execute
    landed: list[str] = []

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        if "SET role = :role" in str(statement) and not landed:
            landed.append(status)
            await real_execute(text(_LANDING[status]), {"u": UC_A2, "t": t})
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(gate.db, "execute", execute)
    token = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                     **{CLAIM: ORG_A, ROLE_CLAIM: "owner"})
    assert _refused(await gate.call(token, path="/mcp", method="POST", body=LIST_PEOPLE))
    assert landed == [status]
    assert gate.seen == []
    assert (await _member(gate.db, UC_A2, t))[:2] == (status, "member")
    assert await gate.events() == []


@pytest.mark.parametrize("status", sorted(_LANDING))
@pytest.mark.parametrize("role_claim", [{}, {ROLE_CLAIM: "member"}], ids=["no-role", "role"])
async def test_end_landing_before_the_role_read_is_refused_not_client(
    gate, monkeypatch, status, role_claim
):
    """The end lands after the check passed, before the role read in
    _validate: an org person with no active role is refused 403, never CLIENT,
    whatever MEMBERSHIP_GATE_ENFORCED says (off here)."""
    t = await _org(gate.db, UC_A, ORG_A)
    await _org(gate.db, UC_A2, ORG_A)
    real_member = jwt_validation._user_is_active_member

    async def member(db: AsyncSession, uc_uid: str, tenant_id: str) -> Any:
        await db.execute(text(_LANDING[status]), {"u": UC_A2, "t": t})
        return await real_member(db, uc_uid, tenant_id)

    monkeypatch.setattr(jwt_validation, "_user_is_active_member", member)
    token = gate.tok(UC_A2, t, aud="contact-ops-mcp", azp="contact-ops-mcp",
                     **{CLAIM: ORG_A}, **role_claim)
    assert _refused(await gate.call(token, path="/mcp", method="POST", body=LIST_PEOPLE))
    assert gate.seen == []
    assert (await _member(gate.db, UC_A2, t))[0] == status


async def test_org_person_role_lookup_failure_refuses_with_503(gate, monkeypatch):
    t = await _org(gate.db, UC_A, ORG_A)

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("fixture: role read failed")

    monkeypatch.setattr(jwt_validation, "_user_is_active_member", broken)
    token = gate.tok(UC_A, t, aud="contact-ops-mcp", azp="contact-ops-mcp", **{CLAIM: ORG_A})
    resp = await gate.call(token, path="/mcp", method="POST", body=LIST_PEOPLE)
    assert resp.status_code == 503
    assert gate.seen == []
