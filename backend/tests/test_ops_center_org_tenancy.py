"""F5: a user who signs in from an Ops-Center org lands in a tenant OWNED BY THAT ORG.

Migration 0054 adds ``tenants.ops_center_org_id`` (unique, never on a personal
tenant), ``provision_org_workspace`` (create-or-join by org id under an org
advisory lock) and ``tenant_for_ops_center_org`` (the service lookup). The org
id is the ONLY key: never a name, an email or a first match.

Four layers:
  (1) the DB functions, run AS the RLS-subject ``contact_ops_runtime`` role with
      no tenant bound (the first-login posture);
  (2) isolation: org A's user never reads or writes org B's tenant, two orgs
      never share a tenant, a personal tenant is never an org-id answer;
  (3) the onboard handler: an org claim routes to the org tenant, never to a
      personal workspace named after the email;
  (4) the service read ``GET /api/service/ops-center-orgs/{org_id}/tenant``.

Every identity and org id here is invented.
"""

from __future__ import annotations

import time
import types
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

from contact_ops.core.config import get_settings
from contact_ops.services.garage_lifecycle import (
    provision_tenant_storage as _real_provision_storage,
)

UC_A = "a1a1a1a1-0000-4000-8000-00000000000a"
UC_A2 = "a2a2a2a2-0000-4000-8000-00000000000a"
UC_B = "b1b1b1b1-0000-4000-8000-00000000000b"
UC_P = "c1c1c1c1-0000-4000-8000-00000000000c"
ORG_A = "0a0a0a0a-1111-4111-8111-0000000000aa"
ORG_B = "0b0b0b0b-2222-4222-8222-0000000000bb"
ORG_NONE = "0c0c0c0c-3333-4333-8333-0000000000cc"
ISSUER = "https://test-keycloak.invalid/realms/uchub"


# ===========================================================================
# (1) + (2) DB functions and isolation
# ===========================================================================


@pytest.fixture(scope="module")
def rt_engine(postgres_container: str):
    sync_url = postgres_container.replace("postgresql+asyncpg://", "postgresql://")
    eng = create_engine(sync_url, future=True)
    with eng.begin() as c:
        c.execute(text(
            "DO $$ BEGIN CREATE ROLE contact_ops_runtime LOGIN PASSWORD 'rtpw' "
            "NOSUPERUSER NOBYPASSRLS; EXCEPTION WHEN duplicate_object THEN NULL; END $$"
        ))
        c.execute(text("GRANT contact_ops_app TO contact_ops_runtime"))
    yield eng
    eng.dispose()


def _org(c, uc_uid: str, org_id: str, name: str = "") -> tuple[str | None, bool | None]:
    row = c.execute(
        text("SELECT tenant_id, created FROM provision_org_workspace(:u, CAST(:o AS uuid), :n)"),
        {"u": uc_uid, "o": org_id, "n": name},
    ).first()
    if row is None:
        return None, None
    return str(row[0]), bool(row[1])


def _lookup(c, org_id: str) -> list[Any]:
    return list(c.execute(
        text("SELECT tenant_id, tenant_slug FROM tenant_for_ops_center_org(CAST(:o AS uuid))"),
        {"o": org_id},
    ).all())


def _personal(c, uc_uid: str) -> str:
    return str(c.execute(
        text("SELECT provision_personal_workspace(:u, :n, :e)"),
        {"u": uc_uid, "n": "fixture", "e": "REMOVED"},
    ).scalar())


def test_first_org_member_creates_an_org_owned_tenant(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id, created = _org(c, UC_A, ORG_A, "Northwind Fixture Co")
            assert tenant_id and created is True

            c.execute(text("RESET ROLE"))
            row = c.execute(
                text(
                    "SELECT kind::text, ops_center_org_id::text, display_name, slug, "
                    "owner_user_id::text FROM tenants WHERE id = CAST(:t AS uuid)"
                ),
                {"t": tenant_id},
            ).mappings().one()
            assert row["kind"] == "organization"
            assert row["ops_center_org_id"] == ORG_A
            assert row["display_name"] == "Northwind Fixture Co"
            assert row["slug"].startswith("northwind-fixture-co-")
            assert row["owner_user_id"] == UC_A
            members = c.execute(
                text(
                    "SELECT user_uc_uid, role, status FROM user_tenant_membership "
                    "WHERE tenant_id = CAST(:t AS uuid)"
                ),
                {"t": tenant_id},
            ).all()
            # GATE-198 (c): the first signer is NOT admin by order; with no
            # Ops-Center role (the 3-argument call) every new member is member.
            assert [tuple(m) for m in members] == [(UC_A, "member", "active")]
        finally:
            trans.rollback()


def test_second_org_member_joins_the_same_tenant(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            first, _ = _org(c, UC_A, ORG_A, "Northwind Fixture Co")
            second, created = _org(c, UC_A2, ORG_A, "Renamed In Ops-Center")
            assert second == first and created is False
            replay, created_again = _org(c, UC_A2, ORG_A)
            assert replay == first and created_again is False

            c.execute(text("RESET ROLE"))
            assert c.execute(
                text("SELECT count(*) FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
                {"o": ORG_A},
            ).scalar() == 1
            role = c.execute(
                text(
                    "SELECT role FROM user_tenant_membership "
                    "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
                ),
                {"u": UC_A2, "t": first},
            ).scalar()
            assert role == "member"
        finally:
            trans.rollback()


def test_org_member_with_personal_tenant_still_gets_the_org_tenant(rt_engine):
    """The personal fast path (any active membership wins) must not swallow an org user."""
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            personal = _personal(c, UC_A)
            org_tenant, created = _org(c, UC_A, ORG_A, "Northwind Fixture Co")
            assert org_tenant != personal and created is True
        finally:
            trans.rollback()


def test_revoked_member_is_not_silently_readmitted(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id, _ = _org(c, UC_A, ORG_A)
            _org(c, UC_A2, ORG_A)
            c.execute(text("RESET ROLE"))
            c.execute(
                text(
                    "UPDATE user_tenant_membership SET status = 'revoked' "
                    "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
                ),
                {"u": UC_A2, "t": tenant_id},
            )
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            assert _org(c, UC_A2, ORG_A) == (None, None)
        finally:
            trans.rollback()


def _org_role(c, uc_uid: str, org_id: str, role: str) -> str | None:
    row = c.execute(
        text(
            "SELECT tenant_id FROM provision_org_workspace(:u, CAST(:o AS uuid), '', :r)"
        ),
        {"u": uc_uid, "o": org_id, "r": role},
    ).first()
    return str(row[0]) if row is not None else None


def _role_of(c, uc_uid: str, tenant_id: str) -> str | None:
    return c.execute(
        text(
            "SELECT role FROM user_tenant_membership "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": tenant_id},
    ).scalar()


def test_org_role_comes_from_ops_center_not_join_order(rt_engine):
    """GATE-198 (c): an Ops-Center member creating the tenant is member; an owner second is admin."""
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id = _org_role(c, UC_A, ORG_A, "member")
            assert tenant_id
            assert _org_role(c, UC_A2, ORG_A, "admin") == tenant_id
            c.execute(text("RESET ROLE"))
            assert _role_of(c, UC_A, tenant_id) == "member"
            assert _role_of(c, UC_A2, tenant_id) == "admin"
        finally:
            trans.rollback()


@pytest.mark.parametrize("role", ["manager", "owner", "superuser", ""])
def test_org_role_outside_admin_or_member_becomes_member(rt_engine, role):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id = _org_role(c, UC_A, ORG_A, role)
            assert tenant_id
            c.execute(text("RESET ROLE"))
            assert _role_of(c, UC_A, tenant_id) == "member"
        finally:
            trans.rollback()


def _org_role_at(c, uc_uid: str, org_id: str, role: str, iat: str | None) -> str | None:
    """The 0057 form: the role and the token's iat (an ISO time or None)."""
    row = c.execute(
        text(
            "SELECT tenant_id FROM provision_org_workspace("
            ":u, CAST(:o AS uuid), '', :r, CAST(:i AS timestamptz))"
        ),
        {"u": uc_uid, "o": org_id, "r": role, "i": iat},
    ).first()
    return str(row[0]) if row is not None else None


def _end_claim_at(c, uc_uid: str, tenant_id: str, ended_at: str) -> None:
    c.execute(
        text(
            "UPDATE user_tenant_membership SET status = 'ended_claim', "
            "claim_ended_at = CAST(:e AS timestamptz) "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": tenant_id, "e": ended_at},
    )


def _membership(c, uc_uid: str, tenant_id: str) -> tuple[Any, ...]:
    return tuple(c.execute(
        text(
            "SELECT status, role, authority_at FROM user_tenant_membership "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": tenant_id},
    ).one())


def test_org_rejoin_after_ended_claim_takes_the_role_from_the_claim(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id = _org_role(c, UC_A, ORG_A, "admin")
            assert tenant_id
            c.execute(text("RESET ROLE"))
            _end_claim_at(c, UC_A, tenant_id, "2026-11-19T12:00:00Z")
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            assert _org_role_at(c, UC_A, ORG_A, "member", "2026-11-19T12:00:05Z") == tenant_id
            # An active member's role is never changed by a replayed join.
            assert _org_role_at(c, UC_A, ORG_A, "admin", "2026-11-19T12:00:09Z") == tenant_id
            c.execute(text("RESET ROLE"))
            status, role, changed = _membership(c, UC_A, tenant_id)
            assert (status, role) == ("active", "member")
            assert changed.isoformat() == "2026-11-19T12:00:05+00:00"
        finally:
            trans.rollback()


@pytest.mark.parametrize(
    "iat", ["2026-11-19T11:59:00Z", "2026-11-19T12:00:00Z", None],
    ids=["older", "same-instant", "no-iat"],
)
def test_org_rejoin_needs_a_token_issued_after_the_end(rt_engine, iat):
    """R4-1: a token issued at or before claim_ended_at (or with no iat) never
    re-activates the row it could not have known was ended."""
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id = _org_role(c, UC_A, ORG_A, "admin")
            assert tenant_id
            c.execute(text("RESET ROLE"))
            _end_claim_at(c, UC_A, tenant_id, "2026-11-19T12:00:00Z")
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            assert _org_role_at(c, UC_A, ORG_A, "admin", iat) is None
            c.execute(text("RESET ROLE"))
            assert _membership(c, UC_A, tenant_id)[:2] == ("ended_claim", "admin")
        finally:
            trans.rollback()


def test_org_rejoin_is_refused_by_the_forms_without_an_iat(rt_engine):
    """The 0054 (3-arg) and 0056 (4-arg) forms carry no token time: they can
    still create or join, but never re-activate an ended_claim row."""
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id = _org_role(c, UC_A, ORG_A, "admin")
            assert tenant_id
            c.execute(text("RESET ROLE"))
            _end_claim_at(c, UC_A, tenant_id, "2000-01-01T00:00:00Z")
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            assert _org_role(c, UC_A, ORG_A, "admin") is None
            assert _org(c, UC_A, ORG_A) == (None, None)
            assert _org_role(c, UC_A2, ORG_A, "member") == tenant_id
            c.execute(text("RESET ROLE"))
            assert _membership(c, UC_A, tenant_id)[0] == "ended_claim"
            assert _membership(c, UC_A2, tenant_id)[:3] == ("active", "member", None)
        finally:
            trans.rollback()


def test_org_join_records_the_token_time_as_the_role_authority(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id = _org_role_at(c, UC_A, ORG_A, "admin", "2026-11-19T12:00:00Z")
            assert tenant_id
            c.execute(text("RESET ROLE"))
            status, role, changed = _membership(c, UC_A, tenant_id)
            assert (status, role) == ("active", "admin")
            assert changed.isoformat() == "2026-11-19T12:00:00+00:00"
        finally:
            trans.rollback()


def test_lookup_matches_org_id_only(rt_engine):
    """Same display name, different org ids: each id answers with its own tenant."""
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            t_a, _ = _org(c, UC_A, ORG_A, "Same Name Fixture")
            t_b, _ = _org(c, UC_B, ORG_B, "Same Name Fixture")
            assert t_a != t_b
            assert [str(r[0]) for r in _lookup(c, ORG_A)] == [t_a]
            assert [str(r[0]) for r in _lookup(c, ORG_B)] == [t_b]
            assert _lookup(c, ORG_NONE) == []
        finally:
            trans.rollback()


def test_two_orgs_never_share_a_tenant(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            t_a, _ = _org(c, UC_A, ORG_A)
            t_b, _ = _org(c, UC_B, ORG_B)
            assert t_a != t_b
            c.execute(text("RESET ROLE"))
            nested = c.begin_nested()
            with pytest.raises(IntegrityError):
                c.execute(
                    text(
                        "UPDATE tenants SET ops_center_org_id = CAST(:o AS uuid) "
                        "WHERE id = CAST(:t AS uuid)"
                    ),
                    {"o": ORG_A, "t": t_b},
                )
            nested.rollback()
        finally:
            trans.rollback()


def test_personal_tenant_is_never_an_org_id_answer(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            personal = _personal(c, UC_P)
            assert _lookup(c, ORG_NONE) == []
            c.execute(text("RESET ROLE"))
            nested = c.begin_nested()
            with pytest.raises(IntegrityError):
                c.execute(
                    text(
                        "UPDATE tenants SET ops_center_org_id = CAST(:o AS uuid) "
                        "WHERE id = CAST(:t AS uuid)"
                    ),
                    {"o": ORG_NONE, "t": personal},
                )
            nested.rollback()
        finally:
            trans.rollback()


def test_deprecated_org_tenant_is_not_returned_or_reopened(rt_engine):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            tenant_id, _ = _org(c, UC_A, ORG_A)
            c.execute(text("RESET ROLE"))
            c.execute(
                text("UPDATE tenants SET deprecated_at = now() WHERE id = CAST(:t AS uuid)"),
                {"t": tenant_id},
            )
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            assert _lookup(c, ORG_A) == []
            assert _org(c, UC_A2, ORG_A) == (None, None)
        finally:
            trans.rollback()


def test_org_a_member_cannot_read_or_write_org_b_tenant(rt_engine):
    """RLS bound to org A's tenant as org A's user: org B's rows are invisible and unwritable."""
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            t_a, _ = _org(c, UC_A, ORG_A)
            t_b, _ = _org(c, UC_B, ORG_B)
            c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": t_a})
            c.execute(text("SELECT set_config('app.uc_uid', :u, true)"), {"u": UC_A})

            assert c.execute(
                text("SELECT count(*) FROM tenants WHERE id = CAST(:t AS uuid)"), {"t": t_b}
            ).scalar() == 0
            assert c.execute(
                text("SELECT user_is_active_member(:u, CAST(:t AS uuid))"),
                {"u": UC_A, "t": t_b},
            ).scalar() is False
            assert c.execute(
                text("SELECT user_is_active_member(:u, CAST(:t AS uuid))"),
                {"u": UC_A, "t": t_a},
            ).scalar() is True

            nested = c.begin_nested()
            with pytest.raises(DBAPIError):
                c.execute(
                    text(
                        "INSERT INTO persons (id, display_name, canonical_owner_tenant_id) "
                        "VALUES (gen_random_uuid(), 'Fixture Person', CAST(:t AS uuid))"
                    ),
                    {"t": t_b},
                )
            nested.rollback()
        finally:
            trans.rollback()


def test_runtime_role_stamps_only_its_own_org_setup(rt_engine):
    """The setup stamp (0055) runs as the RLS-subject role: own tenant only."""
    from contact_ops.api.auth import _STAMP_ORG_SETUP_SQL

    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_runtime"))
            t_a, _ = _org(c, UC_A, ORG_A)
            t_b, _ = _org(c, UC_B, ORG_B)
            c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": t_a})
            c.execute(text("SELECT set_config('app.uc_uid', :u, true)"), {"u": UC_A})
            for step in ("storage", "billing"):
                assert c.execute(text(_STAMP_ORG_SETUP_SQL[step]), {"t": t_a}).rowcount == 1
                assert c.execute(text(_STAMP_ORG_SETUP_SQL[step]), {"t": t_a}).rowcount == 0
                assert c.execute(text(_STAMP_ORG_SETUP_SQL[step]), {"t": t_b}).rowcount == 0
        finally:
            trans.rollback()


def test_org_functions_are_security_definer(rt_engine):
    with rt_engine.connect() as c:
        rows = dict(c.execute(text(
            "SELECT proname, prosecdef FROM pg_proc WHERE proname IN "
            "('provision_org_workspace', 'tenant_for_ops_center_org')"
        )).all())
    assert rows == {"provision_org_workspace": True, "tenant_for_ops_center_org": True}


# GATE-228 (b): a new function is EXECUTE-able by PUBLIC unless revoked, and a
# DEFINER function runs past RLS. Only contact_ops_app may call these two.
_ORG_FUNCTION_CALLS = (
    "SELECT * FROM provision_org_workspace(:u, CAST(:o AS uuid), 'Fixture Org')",
    "SELECT * FROM provision_org_workspace(:u, CAST(:o AS uuid), 'Fixture Org', 'admin')",
    "SELECT * FROM provision_org_workspace(:u, CAST(:o AS uuid), 'Fixture Org', 'admin', now())",
    "SELECT * FROM tenant_for_ops_center_org(CAST(:o AS uuid))",
)


@pytest.mark.parametrize(
    "set_role",
    ["SET LOCAL ROLE contact_ops_ro", "SET LOCAL ROLE contact_ops_fixture_nogrant"],
    ids=["contact_ops_ro", "fresh-login-role"],
)
@pytest.mark.parametrize(
    "call",
    _ORG_FUNCTION_CALLS,
    ids=["provision", "provision-with-role", "provision-with-iat", "lookup"],
)
def test_org_functions_refuse_every_role_but_the_app(rt_engine, set_role, call):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            # A role that can log in and holds no grant at all. CREATE ROLE is
            # transactional: the rollback removes it again.
            c.execute(text("CREATE ROLE contact_ops_fixture_nogrant LOGIN NOSUPERUSER NOBYPASSRLS"))
            c.execute(text(set_role))
            with pytest.raises(DBAPIError, match="permission denied for function"):
                c.execute(text(call), {"u": UC_A, "o": ORG_A})
        finally:
            trans.rollback()


@pytest.mark.parametrize(
    "call",
    _ORG_FUNCTION_CALLS,
    ids=["provision", "provision-with-role", "provision-with-iat", "lookup"],
)
def test_org_functions_run_for_the_app_role(rt_engine, call):
    with rt_engine.connect() as c:
        trans = c.begin()
        try:
            c.execute(text("SET LOCAL ROLE contact_ops_app"))
            c.execute(text(call), {"u": UC_A, "o": ORG_A}).all()
        finally:
            trans.rollback()


def test_org_functions_grant_execute_to_the_app_only(rt_engine):
    with rt_engine.connect() as c:
        rows = c.execute(text(
            "SELECT p.proname, coalesce(r.rolname, 'PUBLIC') FROM pg_proc p "
            "CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            "LEFT JOIN pg_roles r ON r.oid = a.grantee "
            "WHERE p.proname IN ('provision_org_workspace', 'tenant_for_ops_center_org') "
            "AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner"
        )).all()
    # provision_org_workspace has three signatures since 0057 (0054's, 0056's
    # with the Ops-Center role, 0057's with the token time); each is granted
    # to the app only.
    assert sorted(tuple(r) for r in rows) == [
        ("provision_org_workspace", "contact_ops_app"),
        ("provision_org_workspace", "contact_ops_app"),
        ("provision_org_workspace", "contact_ops_app"),
        ("tenant_for_ops_center_org", "contact_ops_app"),
    ]


# ===========================================================================
# (3) onboard handler: an org claim routes to the org tenant
# ===========================================================================


def _session_factory(session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _ctx() -> AsyncGenerator[AsyncSession, None]:
        yield session

    return cast(Any, _ctx)


def _fake_request(claims: dict[str, Any]) -> Any:
    req = types.SimpleNamespace(state=types.SimpleNamespace(jwt_claims=claims))
    req.headers = {}
    return cast(Any, req)


def _claims(sub: str, **extra: Any) -> dict[str, Any]:
    return {
        "sub": sub,
        "uc_uid": sub,
        "iss": ISSUER,
        "preferred_username": "fixture.user",
        "email": "REMOVED",
        **extra,
    }


@pytest.fixture
def org_onboarding(db_session, monkeypatch):
    from contact_ops.api import auth as auth_mod

    s = get_settings()
    monkeypatch.setattr(s, "KEYCLOAK_ISSUER", ISSUER, raising=False)
    monkeypatch.setattr(s, "KEYCLOAK_SWITCH_CLIENT_SECRET", "fixture-secret", raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ORG_ID_CLAIM", "ops_center_org_id", raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ORG_NAME_CLAIM", "ops_center_org_name", raising=False)
    monkeypatch.setattr(s, "OPS_CENTER_ROLE_CLAIM", "ops_center_role", raising=False)
    monkeypatch.setattr(auth_mod, "async_session_maker", _session_factory(db_session))

    kc_calls: list[dict[str, str]] = []

    async def _fake_kc(settings, *, uc_uid, tenant_id, tenant_slug):  # type: ignore[no-untyped-def]
        kc_calls.append({"uc_uid": uc_uid, "tenant_id": tenant_id, "tenant_slug": tenant_slug})

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(auth_mod, "_set_keycloak_tenant_attributes", _fake_kc)
    monkeypatch.setattr(auth_mod, "_emit_onboard_audit_event", _noop)
    monkeypatch.setattr("contact_ops.billing.plan_admin.provision_lago_customer", _noop)
    return types.SimpleNamespace(auth=auth_mod, kc_calls=kc_calls, db=db_session)


async def test_onboard_with_org_claim_lands_in_the_org_tenant(org_onboarding):
    ctx = org_onboarding
    claims = _claims(UC_A, ops_center_org_id=ORG_A, ops_center_org_name="Northwind Fixture Co")
    resp = await ctx.auth.onboard(_fake_request(claims))
    assert resp.provisioned is True

    row = (await ctx.db.execute(
        text("SELECT kind::text, ops_center_org_id::text FROM tenants WHERE id = CAST(:t AS uuid)"),
        {"t": str(resp.tenant_id)},
    )).one()
    assert tuple(row) == ("organization", ORG_A)
    personal = (await ctx.db.execute(
        text("SELECT count(*) FROM tenants WHERE owner_user_id = CAST(:u AS uuid) "
             "AND kind = 'personal'"),
        {"u": UC_A},
    )).scalar()
    assert personal == 0, "an org user must not get a personal tenant named after the email"
    assert ctx.kc_calls == [
        {"uc_uid": UC_A, "tenant_id": str(resp.tenant_id), "tenant_slug": resp.tenant_slug}
    ]


async def test_onboard_second_org_user_joins_and_replay_is_idempotent(org_onboarding):
    ctx = org_onboarding
    first = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    joined = await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    assert joined.tenant_id == first.tenant_id and joined.provisioned is True

    replay = await ctx.auth.onboard(_fake_request(
        _claims(UC_A2, ops_center_org_id=ORG_A, tenant_id=str(first.tenant_id))
    ))
    assert replay.tenant_id == first.tenant_id and replay.provisioned is False
    assert len(ctx.kc_calls) == 2, "the steady-state replay makes no Keycloak write"


async def _set_status(db: AsyncSession, uc_uid: str, tenant_id: Any, status: str) -> None:
    await db.execute(
        text(
            "UPDATE user_tenant_membership SET status = :s, "
            "claim_ended_at = CASE WHEN :s = 'ended_claim' THEN now() END "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"s": status, "u": uc_uid, "t": str(tenant_id)},
    )
    # Release the savepoint: onboard's own rollback must not undo the fixture.
    await db.commit()


async def _status(db: AsyncSession, uc_uid: str, tenant_id: Any) -> str | None:
    return (await db.execute(
        text(
            "SELECT status FROM user_tenant_membership "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": str(tenant_id)},
    )).scalar()


async def test_onboard_reactivates_a_membership_the_claim_check_ended(org_onboarding):
    """GATE-198 (b): 'ended_claim' (0056) re-joins once the claim names the org again."""
    ctx = org_onboarding
    first = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    await _set_status(ctx.db, UC_A2, first.tenant_id, "ended_claim")

    # R4-1: a token issued after the end (0057) is fresh Ops-Center authority.
    back = await ctx.auth.onboard(_fake_request(
        _claims(UC_A2, ops_center_org_id=ORG_A, iat=int(time.time()) + 1)
    ))
    assert back.tenant_id == first.tenant_id
    assert await _status(ctx.db, UC_A2, first.tenant_id) == "active"


@pytest.mark.parametrize("admin_status", ["suspended", "revoked"])
async def test_onboard_keeps_refusing_an_admin_ended_membership(org_onboarding, admin_status):
    from fastapi import HTTPException

    ctx = org_onboarding
    first = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    await _set_status(ctx.db, UC_A2, first.tenant_id, admin_status)

    with pytest.raises(HTTPException) as ei:
        await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    assert ei.value.status_code == 403 and ei.value.detail == "NOT_A_MEMBER"
    assert await _status(ctx.db, UC_A2, first.tenant_id) == admin_status


async def _role(db: AsyncSession, uc_uid: str, tenant_id: Any) -> str | None:
    return (await db.execute(
        text(
            "SELECT role FROM user_tenant_membership "
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": str(tenant_id)},
    )).scalar()


async def test_onboard_first_ops_center_member_is_member_and_owner_is_admin(org_onboarding):
    """GATE-198 (c): the role comes from Ops-Center, never from who signed in first."""
    ctx = org_onboarding
    first = await ctx.auth.onboard(_fake_request(
        _claims(UC_A, ops_center_org_id=ORG_A, ops_center_role="member")
    ))
    second = await ctx.auth.onboard(_fake_request(
        _claims(UC_A2, ops_center_org_id=ORG_A, ops_center_role="Owner")
    ))
    assert second.tenant_id == first.tenant_id
    assert await _role(ctx.db, UC_A, first.tenant_id) == "member"
    assert await _role(ctx.db, UC_A2, first.tenant_id) == "admin"


@pytest.mark.parametrize(
    ("role_claim", "expected"),
    [("admin", "admin"), (["viewer", "owner"], "admin"), ("billing", "member"), (None, "member")],
)
async def test_onboard_maps_the_ops_center_role(org_onboarding, role_claim, expected):
    ctx = org_onboarding
    extra = {} if role_claim is None else {"ops_center_role": role_claim}
    resp = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A, **extra)))
    assert await _role(ctx.db, UC_A, resp.tenant_id) == expected


async def test_onboard_role_is_member_while_the_role_claim_is_unset(org_onboarding, monkeypatch):
    """Dormant role claim: every new join is member (no first-signer admin)."""
    ctx = org_onboarding
    monkeypatch.setattr(get_settings(), "OPS_CENTER_ROLE_CLAIM", "", raising=False)
    resp = await ctx.auth.onboard(_fake_request(
        _claims(UC_A, ops_center_org_id=ORG_A, ops_center_role="owner")
    ))
    assert await _role(ctx.db, UC_A, resp.tenant_id) == "member"


async def test_onboard_rejoin_after_ended_claim_takes_the_claimed_role(org_onboarding):
    ctx = org_onboarding
    first = await ctx.auth.onboard(_fake_request(
        _claims(UC_A, ops_center_org_id=ORG_A, ops_center_role="owner")
    ))
    await _set_status(ctx.db, UC_A, first.tenant_id, "ended_claim")
    await ctx.auth.onboard(_fake_request(
        _claims(UC_A, ops_center_org_id=ORG_A, ops_center_role="member", iat=int(time.time()) + 1)
    ))
    assert await _status(ctx.db, UC_A, first.tenant_id) == "active"
    assert await _role(ctx.db, UC_A, first.tenant_id) == "member"


async def test_onboard_two_orgs_get_two_tenants(org_onboarding):
    ctx = org_onboarding
    a = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    b = await ctx.auth.onboard(_fake_request(_claims(UC_B, ops_center_org_id=ORG_B)))
    assert a.tenant_id != b.tenant_id


async def test_onboard_rejects_a_malformed_org_claim(org_onboarding):
    from fastapi import HTTPException

    ctx = org_onboarding
    with pytest.raises(HTTPException) as ei:
        await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id="Northwind")))
    assert ei.value.status_code == 400
    assert ctx.kc_calls == []


async def _count_tenants(db: Any) -> int:
    return int((await db.execute(text("SELECT count(*) FROM tenants"))).scalar())


async def test_onboard_without_org_claim_makes_no_personal_tenant(org_onboarding):
    """CO-PERSONAL-RETIRE-1: no org claim and no membership -> nothing created."""
    ctx = org_onboarding
    before = await _count_tenants(ctx.db)
    resp = await ctx.auth.onboard(_fake_request(_claims(UC_P)))
    assert resp.provisioned is False and resp.reason == "no_workspace"
    assert resp.tenant_id is None and resp.tenant_slug is None
    assert await _count_tenants(ctx.db) == before


async def test_org_claim_is_ignored_while_the_switch_is_unset(org_onboarding, monkeypatch):
    """Dormant by default: with no claim name configured the claim is not read, so
    the caller is a no-claim user and nothing is created for them."""
    ctx = org_onboarding
    monkeypatch.setattr(get_settings(), "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    before = await _count_tenants(ctx.db)
    resp = await ctx.auth.onboard(_fake_request(_claims(UC_P, ops_center_org_id=ORG_A)))
    assert resp.provisioned is False and resp.reason == "no_workspace"
    assert await _count_tenants(ctx.db) == before


# ---------------------------------------------------------------------------
# DESK-241 (3): the first member's setup is resumable. Tenant and admin
# membership commit first; storage and billing each stamp
# tenants.org_*_ready_at (0055) only once they succeeded, and every onboard
# for the org retries a step still NULL. The creator stays the creator.
# ---------------------------------------------------------------------------


@pytest.fixture
def first_member_setup(org_onboarding, monkeypatch):
    """org_onboarding plus recorders for audit, storage and billing (storage on).

    ``ctx.storage_fail`` / ``ctx.billing_fail`` count the next calls that fail
    (a fictional outage): storage raises, billing reports False, exactly as the
    real step functions do.
    """
    ctx = org_onboarding
    ctx.audits = []
    ctx.storage = []
    ctx.billing = []
    ctx.storage_fail = 0
    ctx.billing_fail = 0

    async def _audit(_request: Any, **kwargs: Any) -> None:
        ctx.audits.append(kwargs)

    async def _storage(*, tenant_slug: str, **_kwargs: Any) -> list[str]:
        ctx.storage.append(tenant_slug)
        if ctx.storage_fail:
            ctx.storage_fail -= 1
            raise RuntimeError("fixture storage outage")
        return [f"contact-ops-{tenant_slug}-media"]

    async def _billing(*, tenant_id: str, **_kwargs: Any) -> bool:
        ctx.billing.append(tenant_id)
        if ctx.billing_fail:
            ctx.billing_fail -= 1
            return False
        return True

    monkeypatch.setattr(ctx.auth, "_emit_onboard_audit_event", _audit)
    # These tests exercise a storage step that runs: auto-provisioning on.
    monkeypatch.setattr(get_settings(), "GARAGE_AUTO_PROVISION", True, raising=False)
    monkeypatch.setattr(
        "contact_ops.services.garage_lifecycle.provision_tenant_storage", _storage
    )
    monkeypatch.setattr("contact_ops.billing.plan_admin.provision_lago_customer", _billing)
    return ctx


async def _org_rows(db: AsyncSession, org_id: str) -> tuple[int, int]:
    tenants = (await db.execute(
        text("SELECT count(*) FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
        {"o": org_id},
    )).scalar()
    members = (await db.execute(
        text(
            "SELECT count(*) FROM user_tenant_membership m JOIN tenants t "
            "ON t.id = m.tenant_id WHERE t.ops_center_org_id = CAST(:o AS uuid)"
        ),
        {"o": org_id},
    )).scalar()
    return int(tenants or 0), int(members or 0)


async def _setup_state(db: AsyncSession, org_id: str) -> tuple[str, bool, bool]:
    row = (await db.execute(
        text(
            "SELECT owner_user_id::text, org_storage_ready_at IS NOT NULL, "
            "org_billing_ready_at IS NOT NULL FROM tenants "
            "WHERE ops_center_org_id = CAST(:o AS uuid)"
        ),
        {"o": org_id},
    )).one()
    return str(row[0]), bool(row[1]), bool(row[2])


def _assert_creator_setup(ctx: Any, resp: Any) -> None:
    assert resp.provisioned is True
    assert ctx.storage == [resp.tenant_slug], "storage is set up exactly once"
    assert ctx.billing == [str(resp.tenant_id)], "billing is set up exactly once"
    assert [a["mechanism"] for a in ctx.audits] == ["ops-center-org-create"]
    assert ctx.audits[0]["uc_uid"] == UC_A


async def _expect_setup_pending(ctx: Any, claims: dict[str, Any], step: str) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        await ctx.auth.onboard(_fake_request(claims))
    assert ei.value.status_code == 503
    detail = cast(dict[str, Any], ei.value.detail)
    assert detail["code"] == "SETUP_PENDING" and detail["retryable"] is True
    assert detail["pending_steps"] == [step]
    assert ctx.kc_calls == [], "no workspace switch while setup is unfinished"


async def test_storage_failure_is_retried_by_the_replay(first_member_setup):
    ctx = first_member_setup
    ctx.storage_fail = 1
    claims = _claims(UC_A, ops_center_org_id=ORG_A, ops_center_org_name="Northwind Fixture Co")

    await _expect_setup_pending(ctx, claims, "storage")
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, False, True)

    resp = await ctx.auth.onboard(_fake_request(claims))
    assert resp.provisioned is True
    assert ctx.storage == [resp.tenant_slug, resp.tenant_slug], "storage retried once"
    assert ctx.billing == [str(resp.tenant_id)], "a finished step is not run again"
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, True, True)
    assert [a["mechanism"] for a in ctx.audits] == ["ops-center-org-create"]
    assert ctx.audits[0]["uc_uid"] == UC_A
    assert await _org_rows(ctx.db, ORG_A) == (1, 1)


async def test_unconfirmed_garage_buckets_are_not_stamped_and_are_retried(
    first_member_setup, monkeypatch
):
    """Garage accepts every create but no bucket lookup resolves: storage is not done.

    Runs the REAL provision_tenant_storage against a fictional Garage, so the
    stamp depends on what Garage confirmed, not on a returned list of names.
    """
    import httpx

    from contact_ops.services import garage_lifecycle

    ctx = first_member_setup
    s = get_settings()
    monkeypatch.setattr(s, "GARAGE_AUTO_PROVISION", True, raising=False)
    monkeypatch.setattr(s, "DEPLOYMENT_MODE", "hosted", raising=False)
    monkeypatch.setattr(s, "STANDALONE_MODE", False, raising=False)
    monkeypatch.setattr(s, "GARAGE_ADMIN_ENDPOINT", "http://garage.example.com:3903", raising=False)
    monkeypatch.setattr(s, "GARAGE_ADMIN_TOKEN", "fixture-token", raising=False)
    monkeypatch.setattr(s, "GARAGE_ACCESS_KEY", "", raising=False)
    monkeypatch.setattr(garage_lifecycle, "provision_tenant_storage", _real_provision_storage)

    garage = types.SimpleNamespace(resolves=False, lookups=0)
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/bucket":
            garage.lookups += 1
            alias = request.url.params["globalAlias"]
            if garage.resolves:
                return httpx.Response(200, json={"id": f"id-{alias}"})
            return httpx.Response(404)
        return httpx.Response(200, json={})

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    claims = _claims(UC_A, ops_center_org_id=ORG_A)

    await _expect_setup_pending(ctx, claims, "storage")
    assert garage.lookups > 0
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, False, True), "no storage stamp"

    garage.resolves = True
    lookups_before = garage.lookups
    resp = await ctx.auth.onboard(_fake_request(claims))
    assert resp.provisioned is True
    assert garage.lookups > lookups_before, "the retry asked Garage again"
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, True, True)


async def test_the_page_setup_check_finishes_a_step_and_never_switches(first_member_setup):
    """The page's per-session check (setup_check) must not pull a member back.

    An org member whose token points at another workspace they chose gets the
    org's missing setup step retried, but no Keycloak write.
    """
    ctx = first_member_setup
    ctx.storage_fail = 1
    claims = _claims(UC_A, ops_center_org_id=ORG_A)
    await _expect_setup_pending(ctx, claims, "storage")

    elsewhere = str(uuid.uuid4())
    resp = await ctx.auth.onboard(
        _fake_request({**claims, "tenant_id": elsewhere}), setup_check=True
    )
    assert resp.provisioned is False, "a setup check never switches the workspace"
    assert ctx.kc_calls == []
    assert len(ctx.storage) == 2, "the unfinished step was still retried"
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, True, True)


async def test_a_setup_check_still_answers_setup_pending(first_member_setup):
    ctx = first_member_setup
    ctx.billing_fail = 2
    claims = _claims(UC_A, ops_center_org_id=ORG_A)
    await _expect_setup_pending(ctx, claims, "billing")

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        await ctx.auth.onboard(
            _fake_request({**claims, "tenant_id": str(uuid.uuid4())}), setup_check=True
        )
    assert ei.value.status_code == 503
    assert cast(dict[str, Any], ei.value.detail)["code"] == "SETUP_PENDING"
    assert len(ctx.billing) == 2 and ctx.kc_calls == []


async def test_onboard_without_the_check_still_switches_once_setup_is_done(first_member_setup):
    """A creator who held another workspace while setup was pending still lands in the org."""
    ctx = first_member_setup
    ctx.storage_fail = 1
    personal = str(uuid.uuid4())
    claims = _claims(UC_A, ops_center_org_id=ORG_A, tenant_id=personal)
    await _expect_setup_pending(ctx, claims, "storage")

    resp = await ctx.auth.onboard(_fake_request(claims))
    assert resp.provisioned is True
    assert ctx.kc_calls == [
        {"uc_uid": UC_A, "tenant_id": str(resp.tenant_id), "tenant_slug": resp.tenant_slug}
    ]


def test_the_onboard_route_takes_the_setup_check_query_flag():
    """The page sends ?setup_check=1; the route must read it as a query flag."""
    from contact_ops.main import app

    op = app.openapi()["paths"]["/api/auth/onboard"]["post"]
    params = {p["name"]: p for p in op.get("parameters", [])}
    assert params["setup_check"]["in"] == "query"
    assert params["setup_check"]["schema"]["type"] == "boolean"


async def test_billing_failure_is_retried_by_another_member(first_member_setup):
    ctx = first_member_setup
    ctx.billing_fail = 1

    await _expect_setup_pending(ctx, _claims(UC_A, ops_center_org_id=ORG_A), "billing")
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, True, False)

    joined = await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    assert joined.provisioned is True
    assert ctx.billing == [str(joined.tenant_id)] * 2, "billing retried once"
    assert ctx.storage == [joined.tenant_slug]
    owner, storage_ready, billing_ready = await _setup_state(ctx.db, ORG_A)
    assert owner == UC_A, "the retrying member never becomes the creator"
    assert storage_ready and billing_ready
    assert [(a["mechanism"], a["uc_uid"]) for a in ctx.audits] == [
        ("ops-center-org-create", UC_A),
        ("ops-center-org-join", UC_A2),
    ]
    role = (await ctx.db.execute(
        text("SELECT role FROM user_tenant_membership WHERE user_uc_uid = :u"), {"u": UC_A2}
    )).scalar()
    assert role == "member"


async def test_a_token_already_on_the_org_tenant_still_finishes_setup(first_member_setup):
    """The steady-state early return must not skip a step that never ran."""
    ctx = first_member_setup
    ctx.storage_fail = 1
    claims = _claims(UC_A, ops_center_org_id=ORG_A)
    await _expect_setup_pending(ctx, claims, "storage")
    owner, _storage_ready, _billing_ready = await _setup_state(ctx.db, ORG_A)
    tenant_id = (await ctx.db.execute(
        text("SELECT id::text FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
        {"o": ORG_A},
    )).scalar()

    resp = await ctx.auth.onboard(_fake_request({**claims, "tenant_id": tenant_id}))
    assert resp.provisioned is False, "already on the org tenant: nothing new to switch"
    assert len(ctx.storage) == 2
    assert await _setup_state(ctx.db, ORG_A) == (owner, True, True)
    assert ctx.kc_calls == []


async def test_finished_setup_makes_no_second_call(first_member_setup):
    ctx = first_member_setup
    first = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    _assert_creator_setup(ctx, first)

    # Replay with an older token (no tenant claim) and with the current one.
    await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    await ctx.auth.onboard(_fake_request(
        _claims(UC_A, ops_center_org_id=ORG_A, tenant_id=str(first.tenant_id))
    ))
    await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    assert ctx.storage == [first.tenant_slug] and ctx.billing == [str(first.tenant_id)]
    assert [a["mechanism"] for a in ctx.audits] == [
        "ops-center-org-create",
        "ops-center-org-join",
    ], "a creator replay is not recorded as a join"


@pytest.mark.parametrize("auto_provision", [False, True], ids=["storage-off", "storage-on"])
async def test_storage_setup_in_both_auto_provision_modes(
    first_member_setup, monkeypatch, auto_provision
):
    """Production runs GARAGE_AUTO_PROVISION=false with Garage otherwise configured.

    OFF: the storage step is deliberately not run, so it is not required: the
    creator and a joiner both finish (provisioned=True), Garage is never called
    and nothing is stamped (the step runs for real once storage is switched on).
    ON: today's rule, Garage confirms every bucket and the step is stamped.
    Runs the REAL provision_tenant_storage against a fictional Garage.
    """
    import httpx

    from contact_ops.services import garage_lifecycle

    ctx = first_member_setup
    s = get_settings()
    monkeypatch.setattr(s, "GARAGE_AUTO_PROVISION", auto_provision, raising=False)
    monkeypatch.setattr(s, "DEPLOYMENT_MODE", "hosted", raising=False)
    monkeypatch.setattr(s, "STANDALONE_MODE", False, raising=False)
    monkeypatch.setattr(s, "GARAGE_ADMIN_ENDPOINT", "http://garage.example.com:3903", raising=False)
    monkeypatch.setattr(s, "GARAGE_ADMIN_TOKEN", "fixture-token", raising=False)
    monkeypatch.setattr(s, "GARAGE_ACCESS_KEY", "", raising=False)
    monkeypatch.setattr(garage_lifecycle, "provision_tenant_storage", _real_provision_storage)

    garage_requests: list[str] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        garage_requests.append(request.url.path)
        if request.method == "GET" and request.url.path == "/v1/bucket":
            return httpx.Response(200, json={"id": f"id-{request.url.params['globalAlias']}"})
        return httpx.Response(200, json={})

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)

    creator = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    assert creator.provisioned is True
    joiner = await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    assert joiner.provisioned is True and joiner.tenant_id == creator.tenant_id
    assert [c["uc_uid"] for c in ctx.kc_calls] == [UC_A, UC_A2], "no SETUP_PENDING"
    assert ctx.billing == [str(creator.tenant_id)], "billing finished once"

    if auto_provision:
        assert garage_requests, "storage on: Garage is asked"
        assert await _setup_state(ctx.db, ORG_A) == (UC_A, True, True)
    else:
        assert garage_requests == [], "storage off: Garage is never called"
        assert await _setup_state(ctx.db, ORG_A) == (UC_A, False, True)


async def test_dormant_steps_count_as_done_and_stay_unstamped(org_onboarding, monkeypatch):
    """Storage and billing switched off: nothing to provision, setup is ready."""

    async def _dormant_billing(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr("contact_ops.billing.plan_admin.provision_lago_customer", _dormant_billing)
    ctx = org_onboarding
    resp = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    assert resp.provisioned is True
    assert await _setup_state(ctx.db, ORG_A) == (UC_A, False, False)


async def test_keycloak_failure_is_finished_by_the_retry(first_member_setup, monkeypatch):
    from fastapi import HTTPException

    ctx = first_member_setup
    real_kc = ctx.auth._set_keycloak_tenant_attributes
    failures = {"left": 1}

    async def _flaky_kc(settings, **kwargs):  # type: ignore[no-untyped-def]
        if failures["left"]:
            failures["left"] -= 1
            raise ctx.auth._KeycloakError("admin_write", "fixture outage")
        await real_kc(settings, **kwargs)

    monkeypatch.setattr(ctx.auth, "_set_keycloak_tenant_attributes", _flaky_kc)
    claims = _claims(
        UC_A,
        ops_center_org_id=ORG_A,
        ops_center_org_name="Northwind Fixture Co",
        ops_center_role="owner",
    )

    with pytest.raises(HTTPException) as ei:
        await ctx.auth.onboard(_fake_request(claims))
    assert ei.value.status_code == 502
    assert await _org_rows(ctx.db, ORG_A) == (1, 1)

    resp = await ctx.auth.onboard(_fake_request(claims))
    _assert_creator_setup(ctx, resp)
    assert await _org_rows(ctx.db, ORG_A) == (1, 1), "no duplicate tenant or membership"
    role = (await ctx.db.execute(
        text("SELECT role FROM user_tenant_membership WHERE user_uc_uid = :u"), {"u": UC_A}
    )).scalar()
    assert role == "admin"


async def test_unset_switch_secret_creates_nothing(first_member_setup, monkeypatch):
    from fastapi import HTTPException

    ctx = first_member_setup
    settings = get_settings()
    monkeypatch.setattr(settings, "KEYCLOAK_SWITCH_CLIENT_SECRET", "", raising=False)
    claims = _claims(UC_A, ops_center_org_id=ORG_A)

    with pytest.raises(HTTPException) as ei:
        await ctx.auth.onboard(_fake_request(claims))
    assert ei.value.status_code == 503
    assert await _org_rows(ctx.db, ORG_A) == (0, 0)

    monkeypatch.setattr(settings, "KEYCLOAK_SWITCH_CLIENT_SECRET", "fixture-secret", raising=False)
    resp = await ctx.auth.onboard(_fake_request(claims))
    _assert_creator_setup(ctx, resp)
    assert await _org_rows(ctx.db, ORG_A) == (1, 1)


async def test_keycloak_failure_for_a_joiner_is_finished_by_the_retry(
    first_member_setup, monkeypatch
):
    from fastapi import HTTPException

    ctx = first_member_setup
    first = await ctx.auth.onboard(_fake_request(_claims(UC_A, ops_center_org_id=ORG_A)))
    real_kc = ctx.auth._set_keycloak_tenant_attributes

    async def _down(*_args: Any, **_kwargs: Any) -> None:
        raise ctx.auth._KeycloakError("admin_write", "fixture outage")

    monkeypatch.setattr(ctx.auth, "_set_keycloak_tenant_attributes", _down)
    with pytest.raises(HTTPException):
        await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    monkeypatch.setattr(ctx.auth, "_set_keycloak_tenant_attributes", real_kc)
    again = await ctx.auth.onboard(_fake_request(_claims(UC_A2, ops_center_org_id=ORG_A)))
    assert again.tenant_id == first.tenant_id and again.provisioned is True
    assert await _org_rows(ctx.db, ORG_A) == (1, 2), "one membership for the joiner"
    assert ctx.storage == [first.tenant_slug] and ctx.billing == [str(first.tenant_id)]
    assert [a["mechanism"] for a in ctx.audits] == [
        "ops-center-org-create",
        "ops-center-org-join",
    ]


# ===========================================================================
# (4) service read: tenant for org id X
# ===========================================================================

# GATE-201: the route accepts ONLY a Keycloak access token with its OWN
# audience (ORG_LOOKUP_AUDIENCE) AND azp == the configured lookup client
# (ORG_LOOKUP_CLIENT_ID), with full signature / iss / exp checks. Dormant
# (503) until the client id is configured. Fixture keys and ids are invented.
LOOKUP_AUD = "contact-ops-org-lookup"
LOOKUP_CLIENT = "fixture-org-lookup-client"
LOOKUP_ISSUER = "https://auth.example.com/realms/uchub"
LOOKUP_KID = "fixture-lookup-key"


@pytest.fixture(scope="module")
def lookup_keys() -> dict[str, Any]:
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    def b64(n: int) -> str:
        return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(
            b"="
        ).decode()

    def pem(key: Any) -> str:
        return key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    jwk = {"kty": "RSA", "kid": LOOKUP_KID, "use": "sig", "alg": "RS256",
           "n": b64(numbers.n), "e": b64(numbers.e)}
    return {"pem": pem(key), "other_pem": pem(other), "jwks": {"keys": [jwk]}}


def _lookup_token(
    pem: str,
    *,
    aud: Any = LOOKUP_AUD,
    azp: str | None = LOOKUP_CLIENT,
    iss: str = LOOKUP_ISSUER,
    typ: str | None = "Bearer",
    exp_in: int = 300,
) -> str:
    import time

    from jose import jwt

    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "5e5e5e5e-0000-4000-8000-0000000000e5",
        "iss": iss,
        "iat": now - 30,
        "nbf": now - 30,
        "exp": now + exp_in,
    }
    if aud is not None:
        claims["aud"] = aud
    if azp is not None:
        claims["azp"] = azp
    if typ is not None:
        claims["typ"] = typ
    return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": LOOKUP_KID})


@pytest.fixture
def lookup_client(monkeypatch, lookup_keys):
    from contact_ops.api import org_tenancy
    from contact_ops.main import app

    seen: list[str] = []
    known = {ORG_A: (uuid.UUID("5a5a5a5a-0000-4000-8000-00000000005a"), "northwind-fixture-abc123")}

    async def _fake_lookup(org_id: uuid.UUID):  # type: ignore[no-untyped-def]
        seen.append(str(org_id))
        return known.get(str(org_id))

    async def _jwks() -> dict[str, Any]:
        return lookup_keys["jwks"]

    s = get_settings()
    monkeypatch.setattr(s, "KEYCLOAK_ISSUER", LOOKUP_ISSUER, raising=False)
    monkeypatch.setattr(s, "ORG_LOOKUP_AUDIENCE", LOOKUP_AUD, raising=False)
    monkeypatch.setattr(s, "ORG_LOOKUP_CLIENT_ID", LOOKUP_CLIENT, raising=False)
    monkeypatch.setattr(org_tenancy, "_tenant_for_org", _fake_lookup)
    monkeypatch.setattr(org_tenancy, "_fetch_jwks", _jwks)
    return types.SimpleNamespace(
        client=TestClient(app, raise_server_exceptions=False),
        seen=seen,
        token=_lookup_token(lookup_keys["pem"]),
        keys=lookup_keys,
    )


def _get(client: TestClient, org_id: str, token: str | None):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.get(f"/api/service/ops-center-orgs/{org_id}/tenant", headers=headers)


def test_lookup_returns_the_org_tenant(lookup_client):
    resp = _get(lookup_client.client, ORG_A, lookup_client.token)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "ops_center_org_id": ORG_A,
        "tenant_id": "5a5a5a5a-0000-4000-8000-00000000005a",
        "tenant_slug": "northwind-fixture-abc123",
    }


def test_lookup_404_when_the_org_has_no_tenant(lookup_client):
    resp = _get(lookup_client.client, ORG_NONE, lookup_client.token)
    assert resp.status_code == 404


def test_lookup_accepts_its_audience_among_others(lookup_client):
    token = _lookup_token(lookup_client.keys["pem"], aud=[LOOKUP_AUD, "account"])
    assert _get(lookup_client.client, ORG_A, token).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "contact-ops-mcp"},
        {"aud": "contact-ops-app"},
        {"aud": None},
        {"azp": "contact-ops-app"},
        {"azp": "contact-ops-mcp"},
        {"azp": None},
        {"iss": "https://evil.example/realms/uchub"},
        {"exp_in": -600},
        {"typ": "ID"},
        {"typ": None},
    ],
    ids=lambda o: "-".join(f"{k}={v}" for k, v in o.items()),
)
def test_lookup_refuses_any_other_token(lookup_client, overrides):
    token = _lookup_token(lookup_client.keys["pem"], **overrides)
    assert _get(lookup_client.client, ORG_A, token).status_code == 401
    assert lookup_client.seen == [], "no lookup runs before the caller is authenticated"


SECOND_CLIENT = "fixture-customer-ops-client"


def _two_clients(monkeypatch, value: str = f"{LOOKUP_CLIENT}, {SECOND_CLIENT} ,,") -> None:
    monkeypatch.setattr(get_settings(), "ORG_LOOKUP_CLIENT_ID", value, raising=False)


def test_lookup_accepts_each_listed_client(lookup_client, monkeypatch):
    _two_clients(monkeypatch)
    pem = lookup_client.keys["pem"]
    assert _get(lookup_client.client, ORG_A, _lookup_token(pem, azp=SECOND_CLIENT)).status_code == 200
    assert _get(lookup_client.client, ORG_A, _lookup_token(pem, azp=LOOKUP_CLIENT)).status_code == 200


def test_lookup_refuses_a_client_not_on_the_list(lookup_client, monkeypatch):
    _two_clients(monkeypatch)
    token = _lookup_token(lookup_client.keys["pem"], azp="fixture-other-client")
    assert _get(lookup_client.client, ORG_A, token).status_code == 401
    assert lookup_client.seen == []


@pytest.mark.parametrize(
    "azp",
    [
        SECOND_CLIENT[:-3],
        SECOND_CLIENT + "x",
        "x" + SECOND_CLIENT,
        SECOND_CLIENT.upper(),
        "fixture",
        f"{LOOKUP_CLIENT},{SECOND_CLIENT}",
        "*",
    ],
)
def test_lookup_client_match_is_exact(lookup_client, monkeypatch, azp):
    _two_clients(monkeypatch)
    token = _lookup_token(lookup_client.keys["pem"], azp=azp)
    assert _get(lookup_client.client, ORG_A, token).status_code == 401
    assert lookup_client.seen == []


def test_lookup_single_client_behaves_as_before(lookup_client, monkeypatch):
    _two_clients(monkeypatch, LOOKUP_CLIENT)
    pem = lookup_client.keys["pem"]
    assert _get(lookup_client.client, ORG_A, _lookup_token(pem)).status_code == 200
    assert _get(lookup_client.client, ORG_A, _lookup_token(pem, azp=SECOND_CLIENT)).status_code == 401


@pytest.mark.parametrize("value", ["", " , ,"])
def test_lookup_blank_list_is_dormant(lookup_client, monkeypatch, value):
    _two_clients(monkeypatch, value)
    assert _get(lookup_client.client, ORG_A, lookup_client.token).status_code == 503


def test_lookup_refuses_a_missing_forged_or_shared_secret_token(lookup_client):
    keys = lookup_client.keys
    assert _get(lookup_client.client, ORG_A, None).status_code == 401
    assert _get(lookup_client.client, ORG_A, _lookup_token(keys["other_pem"])).status_code == 401
    header, payload, _sig = lookup_client.token.split(".")
    assert _get(lookup_client.client, ORG_A, f"{header}.{payload}.").status_code == 401
    assert _get(lookup_client.client, ORG_A, "fixture-shared-secret").status_code == 401
    assert lookup_client.seen == []


def test_lookup_rejects_a_non_uuid_org_id(lookup_client):
    assert _get(lookup_client.client, "Northwind", lookup_client.token).status_code == 422
    assert lookup_client.seen == []


def test_lookup_is_dormant_until_the_client_is_configured(lookup_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "ORG_LOOKUP_CLIENT_ID", "", raising=False)
    assert _get(lookup_client.client, ORG_A, lookup_client.token).status_code == 503
    assert _get(lookup_client.client, ORG_A, None).status_code == 503
    assert lookup_client.seen == []


async def test_lookup_query_uses_the_definer_function(db_session, monkeypatch):
    """The real query path: org id in, org tenant out; personal tenants never."""
    from contact_ops.api import org_tenancy

    monkeypatch.setattr(org_tenancy, "async_session_maker", _session_factory(db_session))
    row = (await db_session.execute(
        text("SELECT tenant_id FROM provision_org_workspace(:u, CAST(:o AS uuid), 'Fixture Org')"),
        {"u": UC_A, "o": ORG_A},
    )).one()
    found = await org_tenancy._tenant_for_org(uuid.UUID(ORG_A))
    assert found is not None and found[0] == row[0]
    assert await org_tenancy._tenant_for_org(uuid.UUID(ORG_NONE)) is None
