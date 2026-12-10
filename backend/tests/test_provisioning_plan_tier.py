# ruff: noqa: F811
"""CO-PAID-TIER-1: the Ops-Center plan on the provisioning upsert sets the paid tier.

``POST /api/v1/provisioning/workspaces`` carries Ops-Center's ``plan_tier``
and the ``entitlements`` list. The workspace is ``pro`` for THAT workspace only
exactly when the list holds ``contact_ops_access`` (the tier_code NAME never
decides), and the pro tools in ``mcp/entitlement.py`` then pass under
``ENTITLEMENT_ENFORCED=true``. A list without it, a missing list or a
suspended workspace take it back. Only the authenticated Ops-Center service
token reaches the write.

Real routes, real schema (scratch DB, rolled back). Every id is invented.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text

from contact_ops.billing.plan_admin import set_tenant_plan_tier
from contact_ops.mcp.entitlement import check_entitlement
from tests.test_provisioning_guard import service_token
from tests.test_provisioning_workspaces import BASE, ORG, ORG_2, OWNER, body, prov  # noqa: F401

ENFORCED = SimpleNamespace(DEPLOYMENT_MODE="cloud", ENTITLEMENT_ENFORCED=True)
PRO_TOOL = "propose_merge"


async def _tier(db: Any, org_id: str) -> str:
    return str(
        (
            await db.execute(
                text("SELECT plan_tier FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
                {"o": org_id},
            )
        ).scalar_one()
    )


async def _allowed(db: Any, org_id: str) -> bool:
    tid = (
        await db.execute(
            text("SELECT id FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
            {"o": org_id},
        )
    ).scalar_one()
    err = await check_entitlement(
        tool_name=PRO_TOOL, tenant_id=uuid.UUID(str(tid)), db=db, settings=ENFORCED  # type: ignore[arg-type]
    )
    return err is None


PAID = ["contact_ops_access", "meeting_ops_access"]
FREE_LIST = ["meeting_ops_access", "project_ops_access"]


async def _upsert(
    prov: Any, ents: Any, org_id: str = ORG, tier_code: str = "byok", **kw: Any
) -> None:
    payload = body(org_id=org_id, plan_tier=tier_code)
    if ents is None:
        payload.pop("entitlements")
    else:
        payload["entitlements"] = ents
    resp = await prov.request("POST", json=payload, **kw)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("tier_code", ["byok", "founder_workspace", "founder_friend", "vip_founder"])
async def test_contact_ops_access_unlocks_the_pro_tool_whatever_the_name(prov, tier_code):
    await _upsert(prov, PAID, tier_code=tier_code)
    assert await _tier(prov.db, ORG) == "pro"
    assert await _allowed(prov.db, ORG) is True


@pytest.mark.parametrize("tier_code", ["free", "byok", "founder_workspace"])
async def test_entitlements_without_it_are_refused_even_for_a_paid_name(prov, tier_code):
    await _upsert(prov, FREE_LIST, tier_code=tier_code)
    assert await _tier(prov.db, ORG) == "free"
    assert await _allowed(prov.db, ORG) is False


async def test_resend_without_it_takes_the_tier_back(prov):
    await _upsert(prov, PAID)
    assert await _allowed(prov.db, ORG) is True
    await _upsert(prov, FREE_LIST)
    assert await _tier(prov.db, ORG) == "free"
    assert await _allowed(prov.db, ORG) is False


@pytest.mark.parametrize("ents", [None, [], ["contact_ops_accessX", "CONTACT_OPS_ACCESS"]])
async def test_missing_empty_or_lookalike_list_is_free_never_up(prov, ents):
    await _upsert(prov, PAID)
    await _upsert(prov, ents)
    assert await _tier(prov.db, ORG) == "free"
    assert await _allowed(prov.db, ORG) is False


async def test_missing_list_on_a_new_workspace_is_free(prov):
    await _upsert(prov, None, tier_code="byok")
    assert await _tier(prov.db, ORG) == "free"


async def _tid(db: Any, org_id: str = ORG) -> str:
    return str(
        (
            await db.execute(
                text("SELECT id::text FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
                {"o": org_id},
            )
        ).scalar_one()
    )


async def test_the_tier_follows_the_list_whatever_the_provisioning_state(prov):
    # F2: suspend, re-send WITH the entitlement, PATCH active with NO re-send.
    await _upsert(prov, PAID)
    tid = await _tid(prov.db)
    now = int(time.time())
    resp = await prov.request(
        "PATCH", f"{BASE}/{tid}", json={"state": "suspended"}, token=service_token(iat=now - 20)
    )
    assert resp.status_code == 200, resp.text
    await _upsert(prov, PAID, token=service_token(iat=now - 10))
    resp = await prov.request(
        "PATCH", f"{BASE}/{tid}", json={"state": "active"}, token=service_token(iat=now - 5)
    )
    assert resp.status_code == 200, resp.text
    assert await _tier(prov.db, ORG) == "pro"


async def _set_tier(db: Any, org_id: str, tier: str) -> None:
    await db.execute(
        text("UPDATE tenants SET plan_tier = :t WHERE ops_center_org_id = CAST(:o AS uuid)"),
        {"t": tier, "o": org_id},
    )


@pytest.mark.parametrize("ents", [PAID, FREE_LIST, None])
async def test_enterprise_is_never_lowered_or_changed(prov, ents):
    # F1: an adopted tenant at enterprise stays enterprise, with and without the entitlement.
    await _upsert(prov, FREE_LIST)
    await _set_tier(prov.db, ORG, "enterprise")
    await _upsert(prov, ents)
    assert await _tier(prov.db, ORG) == "enterprise"
    n = (
        await prov.db.execute(
            text("SELECT count(*) FROM action_event WHERE event_type = 'tenant.plan_tier_change'")
        )
    ).scalar_one()
    assert n == 0  # free -> free wrote no event and the skipped sends wrote none


async def test_operator_set_pro_is_replaced_by_free_without_the_entitlement(prov):
    # F1, documented behaviour: Ops-Center is the authority for a provisioned org tenant.
    await _upsert(prov, PAID)
    await _set_tier(prov.db, ORG, "pro")  # as plan_cli or Lago would
    await _upsert(prov, FREE_LIST)
    assert await _tier(prov.db, ORG) == "free"


async def test_an_older_token_does_not_overwrite_a_newer_one(prov):
    # F3
    now = int(time.time())
    await _upsert(prov, PAID, token=service_token(iat=now - 5))
    await _upsert(prov, FREE_LIST, token=service_token(iat=now - 30))
    assert await _tier(prov.db, ORG) == "pro"
    await _upsert(prov, FREE_LIST, token=service_token(iat=now - 2))
    assert await _tier(prov.db, ORG) == "free"


async def test_equal_iat_replay_is_a_no_op_and_the_watermark_is_stamped(prov):
    now = int(time.time()) - 5
    await _upsert(prov, PAID, token=service_token(iat=now))
    await _upsert(prov, PAID, token=service_token(iat=now))
    at = (
        await prov.db.execute(
            text("SELECT plan_tier_at FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
            {"o": ORG},
        )
    ).scalar_one()
    assert int(at.timestamp()) == now
    n = (
        await prov.db.execute(
            text("SELECT count(*) FROM action_event WHERE event_type = 'tenant.plan_tier_change'")
        )
    ).scalar_one()
    assert n == 1
    # Equal iat is not older: a different list at the same iat still applies.
    await _upsert(prov, FREE_LIST, token=service_token(iat=now))
    assert await _tier(prov.db, ORG) == "free"


async def test_cli_and_lago_style_writes_leave_the_watermark_alone(prov):
    from contact_ops.billing.plan_admin import set_tenant_plan_tier

    now = int(time.time()) - 5
    await _upsert(prov, FREE_LIST, token=service_token(iat=now))
    await set_tenant_plan_tier(
        tenant_id=uuid.UUID(await _tid(prov.db)),
        new_tier="pro",
        settings=SimpleNamespace(),  # type: ignore[arg-type]
        actor="op",
        reason="test",
        source="operator_cli",
        session=prov.db,  # type: ignore[arg-type]
    )
    at = (
        await prov.db.execute(
            text("SELECT plan_tier_at FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
            {"o": ORG},
        )
    ).scalar_one()
    assert int(at.timestamp()) == now


@pytest.mark.parametrize(
    "ents",
    [None, "contact_ops_access", ["contact_ops_access", 7], {"contact_ops_access": True}, 5, [["contact_ops_access"]]],
)
async def test_malformed_entitlements_are_free_not_a_422(prov, ents):
    await _upsert(prov, PAID)
    payload = body(plan_tier="byok")
    payload["entitlements"] = ents
    resp = await prov.request("POST", json=payload)
    assert resp.status_code == 200, resp.text
    assert await _tier(prov.db, ORG) == "free"


async def test_audit_evidence_carries_org_iat_and_jti(prov):
    now = int(time.time()) - 3
    await _upsert(prov, PAID, token=service_token(iat=now, jti="jti-evidence-1"))
    ev = (
        await prov.db.execute(
            text("SELECT evidence FROM action_event WHERE event_type = 'tenant.plan_tier_change'")
        )
    ).scalar_one()
    assert ev["ops_center_org_id"] == ORG
    assert ev["token_jti"] == "jti-evidence-1"
    assert datetime.fromisoformat(ev["token_iat"]) == datetime.fromtimestamp(now, tz=UTC)


async def test_calls_without_the_service_identity_cannot_change_the_tier(prov):
    await _upsert(prov, PAID)
    # No bearer, a person-style token signed with another key, a wrong audience.
    for headers, token in (
        ({"Authorization": ""}, None),
        ({}, service_token("another-secret-that-is-long-enough-0123456789")),
        ({}, service_token(aud="data-intel")),
    ):
        resp = await prov.request("POST", json=body(plan_tier="free", entitlements=[]), token=token, headers=headers)
        assert resp.status_code == 401, resp.text
    assert await _tier(prov.db, ORG) == "pro"
    # The PATCH route accepts plan fields and applies none of them.
    tid = (
        await prov.db.execute(
            text("SELECT id::text FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
            {"o": ORG},
        )
    ).scalar_one()
    resp = await prov.request("PATCH", f"{BASE}/{tid}", json={"plan_tier": "free"})
    assert resp.status_code == 200, resp.text
    assert await _tier(prov.db, ORG) == "pro"


async def test_one_workspace_upsert_never_touches_another(prov):
    await _upsert(prov, PAID, ORG)
    await _upsert(prov, FREE_LIST, ORG_2)
    assert await _tier(prov.db, ORG) == "pro"
    assert await _tier(prov.db, ORG_2) == "free"
    await _upsert(prov, PAID, ORG_2, tier_code="founder_workspace")
    await _upsert(prov, FREE_LIST, ORG)
    assert await _tier(prov.db, ORG) == "free"
    assert await _tier(prov.db, ORG_2) == "pro"


async def test_each_change_writes_one_audit_event_and_a_replay_none(prov):
    await _upsert(prov, PAID)
    await _upsert(prov, PAID)
    await _upsert(prov, FREE_LIST)
    rows = (
        await prov.db.execute(
            text(
                "SELECT payload, actor_type::text FROM action_event "
                "WHERE event_type = 'tenant.plan_tier_change' ORDER BY event_id"
            )
        )
    ).all()
    assert [r[0]["after"]["plan_tier"] for r in rows] == ["pro", "free"]
    assert {r[1] for r in rows} == {"external_system"}


async def test_the_write_works_under_the_runtime_app_role(prov):
    await _upsert(prov, FREE_LIST)
    await prov.db.execute(text("SET LOCAL ROLE contact_ops_app"))
    await _upsert(prov, PAID)
    await prov.db.execute(text("RESET ROLE"))
    assert await _tier(prov.db, ORG) == "pro"


# ---- CO-PERSONAL-PRO-1: a one-person plan sets the tier on the personal tenant ----

PERSONAL_X = "d1d1d1d1-0000-4000-8000-0000000000d1"
PERSONAL_Y = "d2d2d2d2-0000-4000-8000-0000000000d2"


async def _personal(db: Any, uc_uid: str) -> str:
    tid = str(uuid.uuid4())
    slug = f"p-{tid[:8]}"
    await db.execute(
        text(
            "INSERT INTO tenants (id, slug, kind, display_name, owner_user_id, hipaa_mode, "
            "qdrant_namespace, garage_bucket_prefix) VALUES (CAST(:id AS uuid), :s, 'personal', "
            ":s, CAST(:o AS uuid), false, :q, :g)"
        ),
        {
            "id": tid,
            "s": slug,
            "o": uc_uid,
            "q": f"contact_ops__{slug}".replace("-", "_"),
            "g": f"contact-ops-{slug}",
        },
    )
    await db.execute(
        text(
            "INSERT INTO user_tenant_membership (user_uc_uid, tenant_id, role, status, "
            "is_default, added_by) "
            "VALUES (:u, CAST(:t AS uuid), 'admin', 'active', true, 'fixture')"
        ),
        {"u": uc_uid, "t": tid},
    )
    await db.commit()
    return tid


async def _personal_send(prov: Any, owner: str, ents: Any, org_id: str = ORG, **kw: Any) -> Any:
    payload = body(org_id=org_id, owner=owner, plan_tier="byok", personal=True)
    payload["entitlements"] = ents
    return await prov.request("POST", json=payload, **kw)


async def _tier_of(db: Any, tid: str) -> str:
    row = await db.execute(
        text("SELECT plan_tier FROM tenants WHERE id = CAST(:t AS uuid)"), {"t": tid}
    )
    return str(row.scalar_one())


async def _tool_ok(db: Any, tid: str) -> bool:
    err = await check_entitlement(
        tool_name=PRO_TOOL,
        tenant_id=uuid.UUID(tid),
        db=db,  # type: ignore[arg-type]
        settings=ENFORCED,
    )
    return err is None


async def test_individual_personal_tenant_gets_the_paid_tool_and_no_org_workspace(prov):
    tid = await _personal(prov.db, PERSONAL_X)
    assert await _tool_ok(prov.db, tid) is False
    resp = await _personal_send(prov, PERSONAL_X, PAID)
    assert resp.status_code == 200, resp.text
    assert resp.json()["workspace_id"] == tid
    assert await _tool_ok(prov.db, tid) is True
    org_tenants = await prov.db.execute(
        text("SELECT count(*) FROM tenants WHERE ops_center_org_id IS NOT NULL")
    )
    assert org_tenants.scalar_one() == 0


async def test_cancel_takes_the_personal_tier_back_on_the_next_call(prov):
    tid = await _personal(prov.db, PERSONAL_X)
    now = int(time.time())
    first = await _personal_send(prov, PERSONAL_X, PAID, token=service_token(iat=now - 10))
    assert first.status_code == 200
    assert await _tool_ok(prov.db, tid) is True
    cancel = await _personal_send(prov, PERSONAL_X, FREE_LIST, token=service_token(iat=now - 5))
    assert cancel.status_code == 200
    assert await _tier_of(prov.db, tid) == "free"
    assert await _tool_ok(prov.db, tid) is False


async def test_free_personal_tenant_stays_refused(prov):
    tid = await _personal(prov.db, PERSONAL_X)
    assert (await _personal_send(prov, PERSONAL_X, FREE_LIST)).status_code == 200
    assert await _tool_ok(prov.db, tid) is False


async def test_payload_naming_user_y_never_upgrades_user_x(prov):
    x = await _personal(prov.db, PERSONAL_X)
    y = await _personal(prov.db, PERSONAL_Y)
    assert (await _personal_send(prov, PERSONAL_Y, PAID)).status_code == 200
    assert await _tier_of(prov.db, y) == "pro"
    assert await _tier_of(prov.db, x) == "free"


async def test_owner_without_a_personal_tenant_is_a_retryable_404_and_makes_nothing(prov):
    resp = await _personal_send(prov, PERSONAL_X, PAID)
    assert resp.status_code == 404
    assert resp.json()["detail"]["retryable"] is True
    made = await prov.db.execute(
        text("SELECT count(*) FROM tenants WHERE owner_user_id = CAST(:o AS uuid)"),
        {"o": PERSONAL_X},
    )
    assert made.scalar_one() == 0


async def test_team_org_path_is_unchanged_and_never_touches_a_personal_tenant(prov):
    tid = await _personal(prov.db, OWNER)
    await _upsert(prov, PAID)  # no "personal" flag: Path A
    assert await _tier(prov.db, ORG) == "pro"
    assert await _tier_of(prov.db, tid) == "free"


async def test_f1_a_different_org_cannot_move_a_personal_tier_it_did_not_set(prov):
    """F1: the org that set the personal tier is the only one that may change it."""
    tid = await _personal(prov.db, PERSONAL_X)
    now = int(time.time())
    resp = await _personal_send(prov, PERSONAL_X, PAID, token=service_token(iat=now - 10))
    assert resp.status_code == 200, resp.text
    assert await _tier_of(prov.db, tid) == "pro"
    for ents in (FREE_LIST, PAID):
        other = await _personal_send(
            prov, PERSONAL_X, ents, org_id=ORG_2, token=service_token(iat=now - 5)
        )
        assert other.status_code == 409, other.text
        assert other.json()["detail"]["code"] == "PERSONAL_TIER_BOUND_TO_OTHER_ORG"
    assert await _tier_of(prov.db, tid) == "pro"
    own = await _personal_send(
        prov, PERSONAL_X, FREE_LIST, token=service_token(iat=now - 2)
    )
    assert own.status_code == 200, own.text
    assert await _tier_of(prov.db, tid) == "free"


async def test_f4_ops_center_never_lowers_a_pro_that_lago_or_the_cli_set(prov):
    """F4: a Lago-set pro survives an Ops-Center free, even after an Ops-Center no-op."""
    tid = await _personal(prov.db, PERSONAL_X)
    await set_tenant_plan_tier(
        tenant_id=uuid.UUID(tid),
        new_tier="pro",
        settings=ENFORCED,  # type: ignore[arg-type]
        actor="lago_webhook",
        reason="fixture",
        source="lago_webhook",
        session=prov.db,  # type: ignore[arg-type]
    )
    await prov.db.commit()
    now = int(time.time())
    same = await _personal_send(prov, PERSONAL_X, PAID, token=service_token(iat=now - 10))
    assert same.status_code == 200, same.text
    cancel = await _personal_send(prov, PERSONAL_X, FREE_LIST, token=service_token(iat=now - 5))
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["skipped"] == "not_ops_center_set"
    assert await _tier_of(prov.db, tid) == "pro"


async def _state_of(db: Any, tid: str) -> Any:
    row = await db.execute(
        text(
            "SELECT provisioning_state, deprecated_at, "
            "(SELECT status::text FROM user_tenant_membership WHERE tenant_id = t.id LIMIT 1) "
            "FROM tenants t WHERE id = CAST(:t AS uuid)"
        ),
        {"t": tid},
    )
    return row.first()


@pytest.mark.parametrize("wanted", ["suspended", "archived"])
async def test_f2_patch_on_a_personal_workspace_drops_the_tier_not_the_book(prov, wanted):
    """F2: suspend/archive takes the paid tier back and never archives the person's book."""
    tid = await _personal(prov.db, PERSONAL_X)
    now = int(time.time())
    first = await _personal_send(prov, PERSONAL_X, PAID, token=service_token(iat=now - 10))
    assert first.status_code == 200, first.text
    before = await _state_of(prov.db, tid)
    resp = await prov.request(
        "PATCH", f"{BASE}/{tid}", json={"state": wanted}, token=service_token(iat=now - 5)
    )
    assert resp.status_code == 200, resp.text
    assert await _tier_of(prov.db, tid) == "free"
    assert await _tool_ok(prov.db, tid) is False
    assert await _state_of(prov.db, tid) == before  # book and membership untouched
    back = await _personal_send(prov, PERSONAL_X, PAID, token=service_token(iat=now - 2))
    assert back.status_code == 200, back.text
    assert await _tier_of(prov.db, tid) == "pro"


async def test_f2_patch_on_a_personal_tenant_without_an_ops_center_tier_stays_404(prov):
    tid = await _personal(prov.db, PERSONAL_X)
    resp = await prov.request("PATCH", f"{BASE}/{tid}", json={"state": "suspended"})
    assert resp.status_code == 404
