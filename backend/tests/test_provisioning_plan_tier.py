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
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text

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


async def test_suspended_workspace_does_not_keep_the_paid_tier(prov):
    await _upsert(prov, PAID)
    tid = (
        await prov.db.execute(
            text("SELECT id::text FROM tenants WHERE ops_center_org_id = CAST(:o AS uuid)"),
            {"o": ORG},
        )
    ).scalar_one()
    now = int(time.time())
    resp = await prov.request(
        "PATCH", f"{BASE}/{tid}", json={"state": "suspended"}, token=service_token(iat=now - 20)
    )
    assert resp.status_code == 200, resp.text
    await _upsert(prov, PAID)
    assert await _tier(prov.db, ORG) == "free"
    resp = await prov.request(
        "PATCH", f"{BASE}/{tid}", json={"state": "active"}, token=service_token(iat=now - 5)
    )
    assert resp.status_code == 200, resp.text
    await _upsert(prov, PAID)
    assert await _tier(prov.db, ORG) == "pro"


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
