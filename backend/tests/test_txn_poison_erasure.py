"""CO-TXN-4: tenant erasure commits partial progress and retries failed people."""

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from contact_ops.mcp.tools import compliance, tenancy
from contact_ops.services import compliance_erasure
from tests.test_compliance_e2e import _seed_ledger_event
from tests.txn_poison_helpers import committed_db as _committed_db
from tests.txn_poison_helpers import committed_db_template as _committed_db_template
from tests.txn_poison_helpers import context, fail_sql, read_scalar, seed_person, seed_tenant

committed_db = _committed_db
committed_db_template = _committed_db_template
pytestmark = pytest.mark.asyncio


async def seed_people(db, monkeypatch):
    monkeypatch.setattr(
        compliance_erasure, "_purge_external_best_effort", AsyncMock(return_value={})
    )
    tid = await seed_tenant(db)
    people = [await seed_person(db, tid, f"Fictional Person {i}") for i in range(3)]
    for pid in people:
        await _seed_ledger_event(db, pid, tid, "Fictional Person")
        await db.execute(
            text("INSERT INTO emails (person_id, address) VALUES (:p, :a)"),
            {"p": pid, "a": f"{pid.hex}@example.com"},
        )
        await db.execute(
            text(
                "INSERT INTO notes (tenant_id, target_type, target_id, "
                "author_type, author_id, text) "
                "VALUES (:t, 'person', :p, 'user', 'fixture', 'Fictional note')"
            ),
            {"t": tid, "p": str(pid)},
        )
    await db.commit()
    return tid, people


async def test_erasure_partial_visible_in_tool_and_ledger_then_retry(committed_db, monkeypatch):
    db = committed_db
    tid, people = await seed_people(db, monkeypatch)
    ctx = context(db, tid)
    req = compliance.EraseTenantAccountInput(
        confirmation_phrase="ERASE ENTIRE TENANT ACCOUNT PERMANENTLY"
    )
    with fail_sql(db.bind, "DELETE FROM persons"):
        result = await compliance.erase_tenant_account(ctx, req)
        await db.commit()
    assert result.status == "PARTIAL"
    assert result.persons_purged == 2
    assert result.events_anonymized == 2
    failed = result.failed_person_ids
    assert len(failed) == 1 and failed[0] in people
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 1
    )
    # A late purge failure must restore earlier cleanup for the failed person.
    assert (
        await read_scalar(db, "SELECT count(*) FROM notes WHERE target_id=:p", p=str(failed[0]))
        == 1
    )
    assert (
        await read_scalar(db, "SELECT count(*) FROM emails WHERE person_id=:p", p=str(failed[0]))
        == 1
    )
    receipt = await read_scalar(
        db,
        "SELECT payload->'after' FROM action_event "
        "WHERE tenant_id=:t AND event_type='tenant.erase'",
        t=tid,
    )
    assert receipt["status"] == "PARTIAL"
    assert receipt["failed_person_ids"] == [str(failed[0])]
    assert receipt["errors"] == [{"person_id": str(failed[0]), "error": "PURGE_FAILED"}]

    result = await compliance.erase_tenant_account(ctx, req)
    await db.commit()
    assert result.status == "COMPLETE" and result.persons_purged == 1
    assert result.failed_person_ids == []
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 0
    )
    again = await compliance.erase_tenant_account(ctx, req)
    await db.commit()
    assert again.status == "COMPLETE" and again.persons_purged == 0
    assert (
        await read_scalar(
            db,
            "SELECT count(*) FROM action_event WHERE tenant_id=:t AND event_type='person.erase'",
            t=tid,
        )
        == 3
    )


async def test_partial_offboard_preserves_access_and_retryability(committed_db, monkeypatch):
    db = committed_db
    tid, _ = await seed_people(db, monkeypatch)
    teardown = AsyncMock(return_value={})
    monkeypatch.setattr(tenancy, "_purge_tenant_external_best_effort", teardown)
    monkeypatch.setattr("contact_ops.mcp.idempotency._maybe_redis", AsyncMock(return_value=None))
    ctx = context(db, tid)
    req = tenancy.OffboardTenantInput(
        confirmation_phrase="OFFBOARD TENANT PERMANENTLY",
        reason="Fictional account cleanup",
        idempotency_key=uuid.uuid4(),
    )
    with fail_sql(db.bind, "DELETE FROM persons"):
        result = await tenancy.offboard_tenant(ctx, req)
        await db.commit()
    assert result.status == "PARTIAL" and len(result.failed_person_ids) == 1
    assert not result.already_offboarded and result.memberships_revoked == 0
    teardown.assert_not_awaited()
    assert (
        await read_scalar(
            db, "SELECT retention_policy->>'offboarded_at' FROM tenants WHERE id=:t", t=tid
        )
        is None
    )
    result = await tenancy.offboard_tenant(ctx, req)
    await db.commit()
    assert result.status == "applied" and result.persons_purged == 1
    assert result.failed_person_ids == []
    assert (
        await read_scalar(
            db, "SELECT retention_policy->>'offboarded_at' FROM tenants WHERE id=:t", t=tid
        )
        is not None
    )


async def test_external_purge_runs_after_erase_event_write(
    committed_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CO-TXN-FU-1 R3: external purges must run AFTER the erase event write.

    A failed event write (savepoint rollback) must leave external data in
    place for the retry. The ordering is: SQL cleanup -> event write ->
    external purge.
    """
    calls: list[str] = []
    _real_emit = compliance_erasure._emit_erase_event

    async def fake_emit_erase_event(db, *, tenant_id, event_type, aggregate_id, scope, aggregate_type="person"):
        calls.append("emit_erase_event")
        return await _real_emit(db, tenant_id=tenant_id, event_type=event_type, aggregate_id=aggregate_id, scope=scope, aggregate_type=aggregate_type)

    async def fake_purge_external(db, tenant_id, person_id):
        calls.append("purge_external")
        return {}

    monkeypatch.setattr(compliance_erasure, "_emit_erase_event", fake_emit_erase_event)
    monkeypatch.setattr(compliance_erasure, "_purge_external_best_effort", fake_purge_external)

    db = committed_db
    tid = await seed_tenant(db)
    pid = await seed_person(db, tid, "External Order Person")
    await _seed_ledger_event(db, pid, tid, "External Order")
    await db.commit()

    summary = await compliance_erasure.purge_person(db, tid, str(pid))
    await db.commit()

    assert summary["person_id"] == str(pid)
    assert calls == ["emit_erase_event", "purge_external"]
