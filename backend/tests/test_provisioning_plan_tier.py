# ruff: noqa: F811
"""CO-PAID-TIER-1: the Ops-Center plan on the provisioning upsert sets the paid tier.

``POST /api/v1/provisioning/workspaces`` carries Ops-Center's ``plan_tier``
(its tier_code: ``byok`` = Individual, ``founder_workspace`` = Team). The
route maps it with one table to ``tenants.plan_tier`` for THAT workspace only,
and the pro tools in ``mcp/entitlement.py`` then pass under
``ENTITLEMENT_ENFORCED=true``. Free, missing, unknown, a lower plan or a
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


async def _upsert(prov: Any, plan: Any, org_id: str = ORG, **kw: Any) -> None:
    payload = body(org_id=org_id)
    if plan is None:
        payload.pop("plan_tier")
    else:
        payload["plan_tier"] = plan
    resp = await prov.request("POST", json=payload, **kw)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("plan", ["byok", "founder_workspace", " BYOK "])
async def test_paid_ops_center_plan_unlocks_the_pro_tool(prov, plan):
    await _upsert(prov, plan)
    assert await _tier(prov.db, ORG) == "pro"
    assert await _allowed(prov.db, ORG) is True


async def test_free_plan_stays_refused(prov):
    await _upsert(prov, "free")
    assert await _tier(prov.db, ORG) == "free"
    assert await _allowed(prov.db, ORG) is False


async def test_byok_then_free_takes_the_tier_back(prov):
    await _upsert(prov, "byok")
    assert await _allowed(prov.db, ORG) is True
    await _upsert(prov, "free")
    assert await _tier(prov.db, ORG) == "free"
    assert await _allowed(prov.db, ORG) is False


@pytest.mark.parametrize("plan", [None, "", "team", "enterprise", "pro", "managed", "x" * 64])
async def test_missing_or_unknown_plan_is_free_never_up(prov, plan):
    await _upsert(prov, "byok")
    await _upsert(prov, plan)
    assert await _tier(prov.db, ORG) == "free"
    assert await _allowed(prov.db, ORG) is False


async def test_unknown_plan_on_a_new_workspace_is_free(prov):
    await _upsert(prov, "platinum-plus")
    assert await _tier(prov.db, ORG) == "free"


async def test_suspended_workspace_does_not_keep_the_paid_tier(prov):
    await _upsert(prov, "byok")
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
    await _upsert(prov, "byok")
    assert await _tier(prov.db, ORG) == "free"
    resp = await prov.request(
        "PATCH", f"{BASE}/{tid}", json={"state": "active"}, token=service_token(iat=now - 5)
    )
    assert resp.status_code == 200, resp.text
    await _upsert(prov, "byok")
    assert await _tier(prov.db, ORG) == "pro"


async def test_calls_without_the_service_identity_cannot_change_the_tier(prov):
    await _upsert(prov, "byok")
    # No bearer, a person-style token signed with another key, a wrong audience.
    for headers, token in (
        ({"Authorization": ""}, None),
        ({}, service_token("another-secret-that-is-long-enough-0123456789")),
        ({}, service_token(aud="data-intel")),
    ):
        resp = await prov.request("POST", json=body(plan_tier="free"), token=token, headers=headers)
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
    await _upsert(prov, "byok", ORG)
    await _upsert(prov, "free", ORG_2)
    assert await _tier(prov.db, ORG) == "pro"
    assert await _tier(prov.db, ORG_2) == "free"
    await _upsert(prov, "founder_workspace", ORG_2)
    await _upsert(prov, "free", ORG)
    assert await _tier(prov.db, ORG) == "free"
    assert await _tier(prov.db, ORG_2) == "pro"


async def test_each_change_writes_one_audit_event_and_a_replay_none(prov):
    await _upsert(prov, "byok")
    await _upsert(prov, "byok")
    await _upsert(prov, "free")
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
    await _upsert(prov, "free")
    await prov.db.execute(text("SET LOCAL ROLE contact_ops_app"))
    await _upsert(prov, "byok")
    await prov.db.execute(text("RESET ROLE"))
    assert await _tier(prov.db, ORG) == "pro"
