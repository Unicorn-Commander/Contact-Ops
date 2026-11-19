# ruff: noqa: F811 (shared fixtures are imported from the P1-P3 and GATE-198 suites)
"""Contract D P4: workspace state (PATCH) and member removal (DELETE).

``PATCH /api/v1/provisioning/workspaces/{id}`` ``{state}`` records Ops-Center's
state on the org tenant (``tenants.provisioning_state``, migration 0059), dated
by the token's ``iat`` so an older PATCH never reverses a newer one. Contact-Ops
has no read-only tenant mode (MCP reads and writes are both POST JSON-RPC), so:

  * ``suspended``: every MEMBER request to the tenant is refused (403): person
    tokens, page tokens, PATs, Brigade tokens, CardDAV app passwords (through
    ``user_is_active_member``). Keycloak service accounts still run;
  * ``archived``: every request bound to the tenant is refused, service
    accounts included;
  * ``active``: restores.

``DELETE /api/v1/provisioning/workspaces/{id}/members/{subject}`` ends that
person's membership of THAT tenant: status ``removed`` (0059), ``authority_at``
= the token's ``iat``, and its ``action_event``, in ONE transaction (GATE-327
C). Idempotent. The tenant's last active admin is never removed (409, saying
so). A Contact-Ops admin's ``suspended`` / ``revoked`` is left as it is.

GATE-327 (A): sign-in admission re-activates a ``removed`` row only from an
Ops-Center answer read AFTER the removal (``at > authority_at``).

Every identity, org id and secret here is invented.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.core.config import get_settings
from tests.test_ops_center_org_claim_gate import (  # noqa: F401 (fixtures)
    _pat,
    _service_token,
    gate,
    pat_gate,
    rsa_keypair,
)
from tests.test_provisioning_guard import service_token
from tests.test_provisioning_workspaces import (  # noqa: F401 (fixtures)
    BASE,
    ORG,
    ORG_2,
    OWNER,
    PRESTAMPED,
    UC_A,
    UC_B,
    UC_C,
    _events,
    _members,
    _personal_tenant,
    _prestamp,
    body,
    prov,
)


async def _row(db: AsyncSession, uc_uid: str, tenant_id: str) -> tuple[Any, ...] | None:
    row = (
        await db.execute(
            text(
                "SELECT status, role, authority_at FROM user_tenant_membership "
                "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
            ),
            {"u": uc_uid, "t": tenant_id},
        )
    ).first()
    return tuple(row) if row is not None else None


async def _set(db: AsyncSession, uc_uid: str, tenant_id: str, **cols: Any) -> None:
    assignments = ", ".join(f"{name} = :{name}" for name in cols)
    await db.execute(
        text(
            f"UPDATE user_tenant_membership SET {assignments} "  # noqa: S608 (fixture columns)
            "WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)"
        ),
        {"u": uc_uid, "t": tenant_id, **cols},
    )
    await db.commit()


def _at(offset: int = 0) -> int:
    return int(time.time()) + offset


# ===========================================================================
# PATCH /workspaces/{id} {state}
# ===========================================================================


@pytest.mark.parametrize("state", ["suspended", "archived", "active"])
async def test_patch_records_the_state_and_check_reports_it(prov, state):
    await _prestamp(prov.db)
    resp = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": state})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"workspace_id": PRESTAMPED, "status": state}
    check = await prov.request("GET", f"{BASE}/{PRESTAMPED}")
    assert check.json()["status"] == state


async def test_patch_active_restores_and_each_change_is_an_event(prov):
    await _prestamp(prov.db)
    await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "suspended"},
                       token=service_token(iat=_at(-20)))
    await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "suspended"},
                       token=service_token(iat=_at(-10)))
    back = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "active"},
                              token=service_token(iat=_at(-5)))
    assert back.json()["status"] == "active"
    rows = (
        await prov.db.execute(
            text(
                "SELECT payload FROM action_event WHERE aggregate_id = CAST(:t AS uuid) "
                "AND event_type = 'tenant.provisioning_state_changed' ORDER BY event_id"
            ),
            {"t": PRESTAMPED},
        )
    ).scalars().all()
    assert [(p["previous_state"], p["state"]) for p in rows] == [
        ("active", "suspended"),
        ("suspended", "active"),
    ]


async def test_an_older_patch_never_reverses_a_newer_one(prov):
    await _prestamp(prov.db)
    newer = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "archived"},
                               token=service_token(iat=_at(-5)))
    assert newer.json()["status"] == "archived"
    older = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "active"},
                               token=service_token(iat=_at(-30)))
    assert older.status_code == 200
    assert older.json()["status"] == "archived"


@pytest.mark.parametrize("payload", [{"state": "paused"}, {"state": 3}, []])
async def test_patch_with_a_bad_state_is_422(prov, payload):
    await _prestamp(prov.db)
    resp = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json=payload)
    assert resp.status_code == 422


async def test_patch_without_a_state_changes_nothing(prov):
    await _prestamp(prov.db)
    resp = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"plan_tier": "team"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"


async def test_patch_of_a_personal_or_unknown_tenant_is_404(prov):
    personal = await _personal_tenant(prov.db)
    for wid in (personal, "1b1b1b1b-0000-4000-8000-0000000000b1"):
        resp = await prov.request("PATCH", f"{BASE}/{wid}", json={"state": "suspended"})
        assert resp.status_code == 404


async def test_a_retired_tenant_is_not_reopened(prov):
    await _prestamp(prov.db)
    await prov.db.execute(
        text("UPDATE tenants SET deprecated_at = now() WHERE id = CAST(:t AS uuid)"),
        {"t": PRESTAMPED},
    )
    await prov.db.commit()
    resp = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "active"})
    assert resp.status_code == 409
    same = await prov.request("PATCH", f"{BASE}/{PRESTAMPED}", json={"state": "archived"})
    assert same.status_code == 200 and same.json()["status"] == "archived"


# ===========================================================================
# DELETE /workspaces/{id}/members/{subject}
# ===========================================================================


def _member_path(subject: str, tenant: str = PRESTAMPED) -> str:
    return f"{BASE}/{tenant}/members/{subject}"


async def test_delete_ends_the_membership_with_its_event(prov):
    await _prestamp(prov.db)
    iat = _at(-3)
    resp = await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=iat))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "workspace_id": PRESTAMPED, "subject": UC_B, "status": "removed", "changed": True,
    }
    status, role, authority = await _row(prov.db, UC_B, PRESTAMPED)
    assert (status, role) == ("removed", "member")
    assert authority == datetime.fromtimestamp(iat, tz=UTC)
    [event] = [e for e in await _events(prov.db, PRESTAMPED)
               if e["event_type"] == "tenant.membership_ended"]
    assert event["payload"]["status"] == "removed"
    assert event["payload"]["user_uc_uid"] == UC_B
    assert event["actor"] == {"sub": "ops-center"}
    assert event["actor_type"] == "external_system"
    # Everyone else is untouched.
    members = await _members(prov.db, PRESTAMPED)
    assert members[UC_A] == ("admin", "active") and members[UC_C] == ("viewer", "active")


async def test_delete_is_idempotent(prov):
    await _prestamp(prov.db)
    first_iat, retry_iat = _at(-10), _at(-5)
    await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=first_iat))
    again = await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=retry_iat))
    assert again.status_code == 200
    assert again.json()["status"] == "removed" and again.json()["changed"] is False
    ended = [e for e in await _events(prov.db, PRESTAMPED)
             if e["event_type"] == "tenant.membership_ended"]
    assert len(ended) == 1
    # The retry's later time is now the watermark: older reads cannot undo it.
    assert (await _row(prov.db, UC_B, PRESTAMPED))[2] == datetime.fromtimestamp(retry_iat, tz=UTC)


async def test_delete_of_someone_who_is_not_a_member_is_200_unchanged(prov):
    await _prestamp(prov.db)
    resp = await prov.request("DELETE", _member_path(OWNER))
    assert resp.status_code == 200
    assert resp.json() == {
        "workspace_id": PRESTAMPED, "subject": OWNER, "status": None, "changed": False,
    }
    assert await _row(prov.db, OWNER, PRESTAMPED) is None


async def test_the_last_admin_is_not_removed_without_a_replacement(prov):
    await _prestamp(prov.db)
    resp = await prov.request("DELETE", _member_path(UC_A))
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "LAST_ADMIN"
    assert "last admin" in detail["message"]
    assert (await _row(prov.db, UC_A, PRESTAMPED))[0] == "active"
    # With a replacement admin the removal goes through.
    await _set(prov.db, UC_B, PRESTAMPED, role="admin")
    ok = await prov.request("DELETE", _member_path(UC_A))
    assert ok.status_code == 200 and ok.json()["status"] == "removed"


async def test_an_inactive_admin_is_no_replacement(prov):
    await _prestamp(prov.db)
    await _set(prov.db, UC_B, PRESTAMPED, role="admin", status="suspended")
    assert (await prov.request("DELETE", _member_path(UC_A))).status_code == 409


async def test_delete_never_touches_another_tenant(prov):
    await _prestamp(prov.db)
    other = (await prov.request("POST", json=body(ORG_2, owner=UC_A))).json()["workspace_id"]
    await prov.db.execute(
        text(
            "INSERT INTO user_tenant_membership (user_uc_uid, tenant_id, role, status) "
            "VALUES (:u, CAST(:t AS uuid), 'member', 'active')"
        ),
        {"u": UC_B, "t": other},
    )
    await prov.db.commit()
    resp = await prov.request("DELETE", _member_path(UC_B))
    assert resp.json()["status"] == "removed"
    assert (await _row(prov.db, UC_B, other))[0] == "active"


@pytest.mark.parametrize("admin_status", ["suspended", "revoked"])
async def test_an_admin_decision_is_left_as_it_is(prov, admin_status):
    await _prestamp(prov.db)
    await _set(prov.db, UC_B, PRESTAMPED, status=admin_status)
    resp = await prov.request("DELETE", _member_path(UC_B))
    assert resp.status_code == 200
    assert resp.json()["status"] == admin_status and resp.json()["changed"] is False
    assert (await _row(prov.db, UC_B, PRESTAMPED))[0] == admin_status


async def test_a_claim_ended_row_becomes_removed_and_dated(prov):
    await _prestamp(prov.db)
    ended = datetime.now(UTC) - timedelta(minutes=5)
    await _set(prov.db, UC_B, PRESTAMPED, status="ended_claim", authority_at=ended)
    iat = _at(-1)
    resp = await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=iat))
    assert resp.json()["status"] == "removed" and resp.json()["changed"] is True
    assert (await _row(prov.db, UC_B, PRESTAMPED))[2] == datetime.fromtimestamp(iat, tz=UTC)


async def test_a_delete_older_than_the_rows_authority_changes_nothing(prov):
    await _prestamp(prov.db)
    newer = datetime.now(UTC)
    await _set(prov.db, UC_B, PRESTAMPED, authority_at=newer)
    resp = await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=_at(-60)))
    assert resp.status_code == 200
    assert resp.json()["status"] == "active" and resp.json()["changed"] is False
    assert (await _row(prov.db, UC_B, PRESTAMPED))[0] == "active"


async def test_the_end_and_its_event_commit_together(prov, monkeypatch):
    """GATE-327 C: no event, no end."""
    from contact_ops.api import provisioning

    await _prestamp(prov.db)

    async def _broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("fictional audit outage")

    monkeypatch.setattr(provisioning, "insert_membership_event", _broken)
    resp = await prov.request("DELETE", _member_path(UC_B))
    assert resp.status_code == 503
    assert (await _row(prov.db, UC_B, PRESTAMPED))[0] == "active"


async def test_delete_in_an_unknown_workspace_is_404(prov):
    resp = await prov.request("DELETE", _member_path(UC_B, "1b1b1b1b-0000-4000-8000-0000000000b1"))
    assert resp.status_code == 404


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("PATCH", ""), ("DELETE", f"/members/{UC_B}")],
)
async def test_writes_are_404_with_the_flag_off_and_401_without_the_token(
    prov, monkeypatch, method, suffix
):
    await _prestamp(prov.db)
    path = f"{BASE}/{PRESTAMPED}{suffix}"
    payload = {"state": "suspended"} if method == "PATCH" else None
    bad = await prov.request(method, path, json=payload, token="not-a-jwt")  # noqa: S106
    assert bad.status_code == 401
    monkeypatch.setattr(get_settings(), "PROVISIONING_ENABLED", False, raising=False)
    assert (await prov.request(method, path, json=payload)).status_code == 404
    assert (await _row(prov.db, UC_B, PRESTAMPED))[0] == "active"


# ===========================================================================
# GATE-327 (A): admission never undoes a newer removal
# ===========================================================================


async def _admit(db: AsyncSession, uc_uid: str, at: datetime, role: str = "member") -> Any:
    from contact_ops.services.org_membership import admit_member

    change = await admit_member(
        db, tenant_id=PRESTAMPED, uc_uid=uc_uid, role=role, at=at,
        added_by="fixture", actor={"sub": uc_uid}, actor_type="human",
        source="fixture",
    )
    await db.commit()
    return change


async def test_an_admission_read_before_the_removal_leaves_it_ended(prov):
    await _prestamp(prov.db)
    removal_iat = _at(-10)
    await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=removal_iat))
    read_before = datetime.fromtimestamp(removal_iat - 5, tz=UTC)
    assert await _admit(prov.db, UC_B, read_before) is None
    assert (await _row(prov.db, UC_B, PRESTAMPED))[0] == "removed"


async def test_an_admission_read_after_the_removal_reactivates(prov):
    await _prestamp(prov.db)
    removal_iat = _at(-10)
    await prov.request("DELETE", _member_path(UC_B), token=service_token(iat=removal_iat))
    read_after = datetime.fromtimestamp(removal_iat + 5, tz=UTC)
    assert await _admit(prov.db, UC_B, read_after, role="admin") == "reactivated"
    assert (await _row(prov.db, UC_B, PRESTAMPED))[:2] == ("active", "admin")


# ===========================================================================
# Enforcement: the state reaches every request and credential
# ===========================================================================


@pytest.fixture
def state_gate(gate, monkeypatch):
    """The real JWT middleware with the org claim DORMANT and provisioning on."""
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ORG_ID_CLAIM", "", raising=False)
    monkeypatch.setattr(gate.settings, "OPS_CENTER_ROLE_CLAIM", "", raising=False)
    monkeypatch.setattr(gate.settings, "PROVISIONING_ENABLED", True, raising=False)

    async def _no_mark(_self: Any, _pat_id: str) -> None:
        return None

    from contact_ops.middleware import jwt_validation

    monkeypatch.setattr(jwt_validation.JWTValidationMiddleware, "_mark_pat_used", _no_mark)
    return gate


async def _state(db: AsyncSession, state: str | None) -> None:
    await db.execute(
        text("UPDATE tenants SET provisioning_state = :s WHERE id = CAST(:t AS uuid)"),
        {"s": state, "t": PRESTAMPED},
    )
    await db.commit()


def _detail(resp: Any) -> str:
    return str(json.loads(bytes(resp.body))["detail"])


async def test_a_suspended_tenant_refuses_its_members(state_gate):
    g = state_gate
    await _prestamp(g.db)
    person = g.tok(UC_B, PRESTAMPED)
    pat = await _pat(g.db, UC_B, PRESTAMPED)
    await g.db.commit()
    assert (await g.call(person)).status_code == 200
    assert (await g.call(pat)).status_code == 200

    await _state(g.db, "suspended")
    refused = await g.call(person)
    assert refused.status_code == 403 and _detail(refused) == "WORKSPACE_SUSPENDED"
    assert (await g.call(person, path="/mcp", method="POST", body={})).status_code == 403
    assert (await g.call(pat)).status_code in (401, 403)
    # A Keycloak service account still runs on a suspended tenant.
    assert (await g.call(_service_token(g, PRESTAMPED))).status_code == 200
    # Moving to another workspace authorizes itself and is not blocked.
    assert (
        await g.call(person, path="/api/auth/switch-workspace", method="POST", body={})
    ).status_code == 200

    await _state(g.db, "active")
    assert (await g.call(person)).status_code == 200


async def test_an_archived_tenant_refuses_everyone(state_gate):
    g = state_gate
    await _prestamp(g.db)
    await _state(g.db, "archived")
    resp = await g.call(_service_token(g, PRESTAMPED))
    assert resp.status_code == 403 and _detail(resp) == "WORKSPACE_ARCHIVED"
    assert (await g.call(g.tok(UC_A, PRESTAMPED))).status_code == 403


async def test_the_state_is_not_read_while_provisioning_is_off(state_gate, monkeypatch):
    """Flag off: the middleware reads no state. The membership predicate is SQL
    and still refuses, so membership-gated credentials (the page token here)
    stay refused until Ops-Center PATCHes the tenant active again."""
    g = state_gate
    await _prestamp(g.db)
    await _state(g.db, "suspended")
    monkeypatch.setattr(g.settings, "PROVISIONING_ENABLED", False, raising=False)
    mcp_person = g.tok(UC_B, PRESTAMPED, aud="contact-ops-mcp", azp="contact-ops-mcp")
    assert (await g.call(mcp_person)).status_code == 200
    page = await g.call(g.tok(UC_B, PRESTAMPED))
    assert page.status_code == 403 and _detail(page) != "WORKSPACE_SUSPENDED"


async def test_the_membership_predicate_refuses_a_suspended_tenant(state_gate):
    g = state_gate
    await _prestamp(g.db)
    predicate = text("SELECT user_is_active_member(:u, CAST(:t AS uuid))")
    assert (await g.db.execute(predicate, {"u": UC_B, "t": PRESTAMPED})).scalar() is True
    for state in ("suspended", "archived"):
        await _state(g.db, state)
        assert (await g.db.execute(predicate, {"u": UC_B, "t": PRESTAMPED})).scalar() is False
    await _state(g.db, "active")
    assert (await g.db.execute(predicate, {"u": UC_B, "t": PRESTAMPED})).scalar() is True


async def test_a_removed_members_pat_stops(state_gate):
    g = state_gate
    await _prestamp(g.db)
    pat = await _pat(g.db, UC_B, PRESTAMPED)
    await g.db.commit()
    assert (await g.call(pat)).status_code == 200
    await _set(g.db, UC_B, PRESTAMPED, status="removed")
    assert (await g.call(pat)).status_code == 401
