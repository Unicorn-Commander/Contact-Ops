"""CO-TXN-4: tenant erasure commits partial progress and retries failed people.

Round 2 (CO-TXN-FU-1 R2-x): the external purge (Qdrant / Garage / FalkorDB)
runs only AFTER each person's SQL erase is durable (the caller's outer commit),
and its per-store outcome lands in a durable ``person.erase.external`` receipt
event. A failed outer commit therefore never loses external data.
"""

import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from contact_ops.mcp.tools import compliance, tenancy
from contact_ops.services import compliance_erasure
from tests.test_compliance_e2e import _seed_ledger_event
from tests.txn_poison_helpers import (
    FakeExternalStores,
    context,
    fail_sql,
    read_scalar,
    seed_person,
    seed_tenant,
)
from tests.txn_poison_helpers import committed_db as _committed_db
from tests.txn_poison_helpers import committed_db_template as _committed_db_template

committed_db = _committed_db
committed_db_template = _committed_db_template
pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def external_stores(monkeypatch: pytest.MonkeyPatch) -> FakeExternalStores:
    """Every test here runs the external purge against in-memory stores."""
    return FakeExternalStores().install(monkeypatch)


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
    # R2-1: the SQL DELETE failed mid-savepoint, so the failed person's rows
    # rolled back (external purges for it never ran, and none are lost).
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


async def test_purge_person_returns_spec_and_does_no_external_purge(
    committed_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CO-TXN-FU-1 R2-1: purge_person does the SQL part only and returns the
    external purge spec (ids/keys, no raw content). The external purge is the
    CALLER's job, after its own outer commit, so a rolled-back erase never
    loses external data.
    """
    purges = []

    async def fake_purge_external(db, tenant_id, person_id):
        purges.append((str(tenant_id), str(person_id)))

    monkeypatch.setattr(
        compliance_erasure, "_purge_external_best_effort", fake_purge_external
    )

    db = committed_db
    tid = await seed_tenant(db)
    pid = await seed_person(db, tid, "External Order Person")
    await _seed_ledger_event(db, pid, tid, "External Order")
    await db.commit()

    summary = await compliance_erasure.purge_person(db, tid, str(pid))
    await db.commit()

    assert summary["person_id"] == str(pid)
    assert purges == [], "purge_person must not purge external stores itself"
    spec = summary["external_purge"]
    assert spec["person_id"] == str(pid)
    assert spec["tenant_id"] == str(tid)
    assert "Fictional" not in str(spec), "spec must carry ids/keys, no raw content"


# ---------------------------------------------------------------------------
# CO-TXN-FU-1 R2-3: the external purge follows the caller's outer commit, and
# its per-store outcome is durable in the person.erase.external receipt event.
# ---------------------------------------------------------------------------


def _store_outcomes(scope: dict[str, Any]) -> dict[str, Any]:
    return scope["stores"]


async def _receipt_event(db, tid, pid, store: str | None = None) -> dict[str, Any]:
    rows = (
        await db.execute(
            text(
                "SELECT payload->'after' FROM action_event "
                "WHERE tenant_id=:t AND aggregate_id=:p "
                "AND event_type='person.erase.external'"
            ),
            {"t": tid, "p": str(pid)},
        )
    ).all()
    assert rows, "person.erase.external receipt event must exist"
    if store is None:
        assert len(rows) == 1
        return _store_outcomes(rows[0][0])
    found = [row[0] for row in rows if row[0]["stores"].get(store) is not None]
    assert found, f"no receipt covers store {store}"
    return found[0]["stores"][store]


async def _receipt_all_ok(db, tid, pid) -> bool:
    """The receipt's own all_ok flag (not one store's status)."""
    return bool(
        await read_scalar(
            db,
            "SELECT (payload->'after'->>'all_ok')::boolean FROM action_event "
            "WHERE tenant_id=:t AND aggregate_id=:p "
            "AND event_type='person.erase.external'",
            t=tid,
            p=str(pid),
        )
    )


def _external_clean(external: dict[str, Any]) -> bool:
    return all(
        not (isinstance(entry, dict) and entry.get("error"))
        for entry in external.values()
    )


class _FailingStorePurge:
    """Wrap the real external purge and fail one store for one person only."""

    def __init__(self, store: str, person_id: str) -> None:
        self.store = store
        self.person_id = person_id

    async def __call__(self, db, tenant_id, person_id) -> dict[str, Any]:
        external = await _REAL_PURGE_EXTERNAL(db, tenant_id, str(person_id))
        if str(person_id) == self.person_id:
            external[self.store] = {"error": "external_purge_failed"}
        return external


_REAL_PURGE_EXTERNAL = compliance_erasure._purge_external_best_effort


async def test_failed_erase_commit_purges_no_external_store_for_that_person(
    committed_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) The external purge runs only AFTER the outer commit made a
    person's SQL erase durable. When that erase fails (the person DELETE is
    poisoned), its savepoint rolls back, it never reaches the commit, and the
    external purge is never run for that person -- so no external data is lost
    on the retry. The other person, whose erase committed, still gets its
    external purge + receipt.
    """
    calls: list[str] = []
    real = compliance_erasure._purge_external_best_effort

    async def recording_purge(db, tenant_id, person_id):
        calls.append(str(person_id))
        return await real(db, tenant_id, str(person_id))

    monkeypatch.setattr(
        compliance_erasure, "_purge_external_best_effort", recording_purge
    )

    db = committed_db
    tid = await seed_tenant(db)
    p1 = await seed_person(db, tid, "Rollback Person One")
    p2 = await seed_person(db, tid, "Rollback Person Two")
    for pid in (p1, p2):
        await _seed_ledger_event(db, pid, tid, "Rollback Person")
    await db.commit()

    req = compliance.EraseTenantAccountInput(
        confirmation_phrase="ERASE ENTIRE TENANT ACCOUNT PERMANENTLY"
    )
    # Person 1's DELETE FROM persons fails, rolling back that person's savepoint
    # (SQL + person.erase event). Person 2's erase stands.
    with fail_sql(db.bind, "DELETE FROM persons", occurrence=1):
        result = await compliance.erase_tenant_account(context(db, tid), req)
        await db.commit()

    # Person 1's savepoint rolled back: its external purge never ran, so no
    # external data was lost and no receipt event was written for it.
    assert str(p1) not in calls, "no external purge may run for a rolled-back erase"
    assert (
        await read_scalar(
            db,
            "SELECT count(*) FROM action_event WHERE tenant_id=:t "
            "AND event_type='person.erase.external' AND aggregate_id=:p",
            t=tid,
            p=str(p1),
        )
        == 0
    )
    # Person 1's SQL erasure rolled back too (person + notes + email restored).
    assert (
        await read_scalar(db, "SELECT count(*) FROM persons WHERE id=:p", p=str(p1))
        == 1
    )
    assert result.status == "PARTIAL" and result.failed_person_ids == [p1]
    # Person 2's erase committed: its external purge ran exactly once.
    assert calls == [str(p2)]
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE id=:p", p=str(p2)
        )
        == 0
    )


async def test_one_store_failure_is_isolated_and_durable(
    committed_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) One store fails for person 1: the other stores and person 2 still
    purge, a failed receipt event lands for person 1, and the tenant outcome
    is PARTIAL with person 1 in failed_person_ids.
    """
    db = committed_db
    tid = await seed_tenant(db)
    p1 = await seed_person(db, tid, "Store Fail One")
    p2 = await seed_person(db, tid, "Store Fail Two")
    for pid in (p1, p2):
        await _seed_ledger_event(db, pid, tid, "Store Fail")
    await db.commit()

    monkeypatch.setattr(
        compliance_erasure,
        "_purge_external_best_effort",
        _FailingStorePurge("garage", str(p1)),
    )
    req = compliance.EraseTenantAccountInput(
        confirmation_phrase="ERASE ENTIRE TENANT ACCOUNT PERMANENTLY"
    )
    result = await compliance.erase_tenant_account(context(db, tid), req)
    await db.commit()

    assert result.status == "PARTIAL"
    assert result.failed_person_ids == [p1]
    assert result.persons_purged == 2, "both SQL erasures stand"

    failed = await _receipt_event(db, tid, p1, "garage")
    assert failed == {
        "status": "failed",
        "reason_code": "external_purge_failed",
        "objects_failed": 0,
    }
    for store in ("qdrant", "falkordb"):
        assert (await _receipt_event(db, tid, p1, store))["status"] == "ok"
    # Person 2: every store ok, and its receipt is clean.
    outcomes = await _receipt_event(db, tid, p2)
    assert all(entry["status"] == "ok" for entry in outcomes.values())

    # No raw exception text in the receipt (ERR-CNT-2).
    receipt_text = await read_scalar(
        db,
        "SELECT coalesce(payload::text, '') FROM action_event "
        "WHERE tenant_id=:t AND event_type='person.erase.external'",
        t=tid,
    )
    assert "Traceback" not in receipt_text and "division by zero" not in receipt_text


async def test_success_writes_one_ok_receipt_per_person(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    """(c) Success: each store purges exactly once per person and one
    person.erase.external ok event lands per person.
    """
    calls: list[str] = []
    real = compliance_erasure._purge_external_best_effort

    async def counting_purge(db, tenant_id, person_id):
        calls.append(str(person_id))
        return await real(db, tenant_id, str(person_id))

    monkeypatch.setattr(
        compliance_erasure, "_purge_external_best_effort", counting_purge
    )

    db = committed_db
    tid = await seed_tenant(db)
    p1 = await seed_person(db, tid, "Receipt One")
    p2 = await seed_person(db, tid, "Receipt Two")
    for pid in (p1, p2):
        await _seed_ledger_event(db, pid, tid, "Receipt")
    await db.commit()

    req = compliance.EraseTenantAccountInput(
        confirmation_phrase="ERASE ENTIRE TENANT ACCOUNT PERMANENTLY"
    )
    result = await compliance.erase_tenant_account(context(db, tid), req)
    await db.commit()

    assert result.status == "COMPLETE" and result.failed_person_ids == []
    # Each person's stores were purged exactly once (one call per person).
    assert calls.count(str(p1)) == 1 and calls.count(str(p2)) == 1

    for pid in (p1, p2):
        outcomes = await _receipt_event(db, tid, pid)
        assert set(outcomes) == {"qdrant", "garage", "falkordb"}
        assert all(entry == {"status": "ok"} for entry in outcomes.values())

    receipt_count = await read_scalar(
        db,
        "SELECT count(*) FROM action_event WHERE tenant_id=:t "
        "AND event_type='person.erase.external'",
        t=tid,
    )
    assert receipt_count == 2
    assert await _receipt_all_ok(db, tid, p1)
    # The in-memory stores saw exactly one purge per person (no network).
    assert sorted(external_stores.qdrant_deleted) == sorted([str(p1), str(p2)])
    assert sorted(external_stores.falkor_deleted) == sorted([str(p1), str(p2)])


# ---------------------------------------------------------------------------
# CO-TXN-FU-1 HIGH-1: a released savepoint is not a commit. If the caller's
# OUTER commit fails, no outside store may have been purged.
# ---------------------------------------------------------------------------


class _CommitFailsError(RuntimeError):
    pass


def _fail_next_commit(db, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make the session's next commit fail (as a lost connection would)."""
    attempts: list[int] = []

    async def failing_commit() -> None:
        attempts.append(1)
        raise _CommitFailsError("forced outer commit failure")

    monkeypatch.setattr(db, "commit", failing_commit)
    return attempts


def _count_purges(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = compliance_erasure._purge_external_best_effort

    async def counting(db, tenant_id, person_id):
        calls.append(str(person_id))
        return await real(db, tenant_id, person_id)

    monkeypatch.setattr(compliance_erasure, "_purge_external_best_effort", counting)
    return calls


async def _seed_two(db):
    tid = await seed_tenant(db)
    people = [await seed_person(db, tid, f"Commit Fail {i}") for i in range(2)]
    for pid in people:
        await _seed_ledger_event(db, pid, tid, "Commit Fail")
    await db.commit()
    return tid, people


async def test_high1_erase_tenant_outer_commit_failure_purges_nothing(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    db = committed_db
    tid, people = await _seed_two(db)
    calls = _count_purges(monkeypatch)
    attempts = _fail_next_commit(db, monkeypatch)

    req = compliance.EraseTenantAccountInput(
        confirmation_phrase="ERASE ENTIRE TENANT ACCOUNT PERMANENTLY"
    )
    with pytest.raises(_CommitFailsError):
        await compliance.erase_tenant_account(context(db, tid), req)
    monkeypatch.undo()
    await db.rollback()

    assert calls == [], f"outside purges ran before the commit: {len(calls)}"
    assert attempts == [1]
    assert external_stores.qdrant_deleted == []
    assert external_stores.falkor_deleted == []
    # The SQL erase rolled back: both people, and no receipt, are still there.
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 2
    )
    assert (
        await read_scalar(
            db,
            "SELECT count(*) FROM action_event WHERE tenant_id=:t "
            "AND event_type IN ('person.erase', 'person.erase.external')",
            t=tid,
        )
        == 0
    )


async def test_high1_offboard_outer_commit_failure_purges_nothing(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    db = committed_db
    tid, people = await _seed_two(db)
    calls = _count_purges(monkeypatch)
    teardown = AsyncMock(return_value={})
    monkeypatch.setattr(tenancy, "_purge_tenant_external_best_effort", teardown)
    attempts = _fail_next_commit(db, monkeypatch)

    with pytest.raises(_CommitFailsError):
        await tenancy.offboard_tenant(
            context(db, tid),
            tenancy.OffboardTenantInput(
                confirmation_phrase="OFFBOARD TENANT PERMANENTLY", reason="fictional"
            ),
        )
    monkeypatch.undo()
    await db.rollback()

    assert calls == [], f"outside purges ran before the commit: {len(calls)}"
    assert attempts == [1]
    assert external_stores.qdrant_deleted == []
    teardown.assert_not_awaited()
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 2
    )


async def test_high1_offboard_purges_each_person_after_commit(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    """Happy path: commit first, then one purge + one receipt per person."""
    db = committed_db
    tid, people = await _seed_two(db)
    calls = _count_purges(monkeypatch)
    monkeypatch.setattr(
        tenancy, "_purge_tenant_external_best_effort", AsyncMock(return_value={})
    )

    result = await tenancy.offboard_tenant(
        context(db, tid),
        tenancy.OffboardTenantInput(
            confirmation_phrase="OFFBOARD TENANT PERMANENTLY", reason="fictional"
        ),
    )
    await db.commit()

    assert result.status == "applied" and result.failed_person_ids == []
    assert sorted(calls) == sorted(str(p) for p in people)
    for pid in people:
        assert await _receipt_all_ok(db, tid, pid)


# ---------------------------------------------------------------------------
# CO-TXN-FU-1 MED-1: erase_subject's receipt runs after ctx.db.commit(), which
# drops the transaction-local app.tenant_id. Under FORCE RLS the NON-superuser
# app role must still write the receipt, and a receipt failure must not turn a
# completed erasure into a tool error.
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _app_role_session(db, tid):
    """A session whose EVERY connection is the RLS-subject app role.

    A session hands its connection back at each commit and the next statement
    may get a fresh one, so the role is set per connection (engine connect
    hook), not once per session. Reads in the asserts keep using ``db``
    (superuser), so they see the real rows.
    """
    from contact_ops.core.database import bind_session_context

    engine = create_async_engine(db.bind.url, poolclass=NullPool)

    def set_role(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("SET ROLE contact_ops_app")
        cur.close()

    event.listen(engine.sync_engine, "connect", set_role)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as app_db:
            who = (
                await app_db.execute(
                    text(
                        "SELECT current_user, r.rolsuper, r.rolbypassrls FROM pg_roles r "
                        "WHERE r.rolname = current_user"
                    )
                )
            ).one()
            assert tuple(who) == ("contact_ops_app", False, False)
            await bind_session_context(app_db, str(tid), str(tid))
            yield app_db
    finally:
        await engine.dispose()


async def test_med1_erase_subject_receipt_under_app_role_rls(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    db = committed_db
    tid = await seed_tenant(db)
    pid = await seed_person(db, tid, "App Role Subject")
    await _seed_ledger_event(db, pid, tid, "App Role Subject")
    await db.commit()

    async with _app_role_session(db, tid) as app_db:
        result = await compliance.erase_subject(
            context(app_db, tid),
            compliance.EraseSubjectInput(
                person_id=pid,
                reason="fictional request",
                confirmation_phrase="ERASE THIS PERSON PERMANENTLY",
            ),
        )
        await app_db.commit()

    assert result.phase == "purged"
    assert result.external_purge_ok is True
    assert external_stores.qdrant_deleted == [str(pid)]
    assert await read_scalar(db, "SELECT count(*) FROM persons WHERE id=:p", p=str(pid)) == 0
    assert await _receipt_all_ok(db, tid, pid)


async def test_med1_erase_subject_receipt_failure_is_not_a_tool_error(
    committed_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = committed_db
    tid = await seed_tenant(db)
    pid = await seed_person(db, tid, "Receipt Fail Subject")
    await db.commit()

    async def receipt_fails(*args, **kwargs):
        raise RuntimeError("fictional receipt write failure")

    monkeypatch.setattr(
        compliance_erasure, "_emit_erase_external_receipt", receipt_fails
    )
    async with _app_role_session(db, tid) as app_db:
        result = await compliance.erase_subject(
            context(app_db, tid),
            compliance.EraseSubjectInput(
                person_id=pid,
                reason="fictional request",
                confirmation_phrase="ERASE THIS PERSON PERMANENTLY",
            ),
        )
        await app_db.commit()

    # The erasure completed and is reported; the missing receipt is reported.
    assert result.phase == "purged"
    assert result.external_purge_ok is False
    assert await read_scalar(db, "SELECT count(*) FROM persons WHERE id=:p", p=str(pid)) == 0
    assert (
        await read_scalar(
            db,
            "SELECT count(*) FROM action_event WHERE tenant_id=:t "
            "AND aggregate_id=:p AND event_type='person.erase'",
            t=tid,
            p=str(pid),
        )
        == 1
    )


# ---------------------------------------------------------------------------
# CO-TXN-FU-1 MED-2: a crash between the erase commit and the outside purge is
# recoverable. person.erase carries external_pending + the ids-only spec in the
# SAME transaction as the erase; a person.erase.external receipt with all_ok
# closes it; reconcile_external_purges re-purges whatever is still open.
# ---------------------------------------------------------------------------


async def _erase_payload(db, tid, pid) -> dict[str, Any] | None:
    return await read_scalar(
        db,
        "SELECT payload->'after' FROM action_event WHERE tenant_id=:t "
        "AND aggregate_id=:p AND event_type='person.erase'",
        t=tid,
        p=str(pid),
    )


def _superuser_rebind(db, tid):
    from contact_ops.core.database import bind_session_context

    async def rebind() -> None:
        await bind_session_context(db, str(tid), "service:test")

    return rebind


async def test_med2_marker_commits_with_the_erase_and_only_with_it(
    committed_db, external_stores: FakeExternalStores
) -> None:
    db = committed_db
    tid = await seed_tenant(db)
    kept = await seed_person(db, tid, "Marker Rolled Back")
    gone = await seed_person(db, tid, "Marker Committed")
    await db.commit()

    await compliance_erasure.purge_person(db, tid, str(kept))
    await db.rollback()
    assert await _erase_payload(db, tid, kept) is None

    await compliance_erasure.purge_person(db, tid, str(gone))
    await db.commit()
    after = await _erase_payload(db, tid, gone)
    assert after["external_pending"] is True
    assert after["external_purge"] == {"tenant_id": str(tid), "person_id": str(gone)}
    assert external_stores.qdrant_deleted == []


async def test_med2_crash_after_commit_is_reconciled_once(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    db = committed_db
    tid = await seed_tenant(db)
    pid = await seed_person(db, tid, "Crash Window Person")
    await db.commit()

    # The erase commits, then the process "dies" before any outside purge.
    await compliance_erasure.purge_person(db, tid, str(pid))
    await db.commit()
    assert external_stores.qdrant_deleted == []

    rebind = _superuser_rebind(db, tid)
    first = await compliance_erasure.reconcile_external_purges(db, tid, rebind=rebind)
    assert first == {str(pid): True}
    assert external_stores.qdrant_deleted == [str(pid)]
    assert external_stores.falkor_deleted == [str(pid)]
    assert await _receipt_all_ok(db, tid, pid)

    # Closed: a second pass purges nothing and writes no new receipt.
    second = await compliance_erasure.reconcile_external_purges(db, tid, rebind=rebind)
    assert second == {}
    assert external_stores.qdrant_deleted == [str(pid)]
    # The erase event itself is untouched (append-only ledger).
    assert (await _erase_payload(db, tid, pid))["external_pending"] is True


async def test_med2_failed_receipt_is_repurged_until_clean(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    db = committed_db
    tid = await seed_tenant(db)
    pid = await seed_person(db, tid, "Store Down Person")
    clean = await seed_person(db, tid, "Store Up Person")
    await db.commit()

    # Garage is down for pid on the first pass only.
    monkeypatch.setattr(
        compliance_erasure,
        "_purge_external_best_effort",
        _FailingStorePurge("garage", str(pid)),
    )
    req = compliance.EraseTenantAccountInput(
        confirmation_phrase="ERASE ENTIRE TENANT ACCOUNT PERMANENTLY"
    )
    result = await compliance.erase_tenant_account(context(db, tid), req)
    await db.commit()
    assert result.status == "PARTIAL" and result.failed_person_ids == [pid]

    monkeypatch.setattr(
        compliance_erasure, "_purge_external_best_effort", _REAL_PURGE_EXTERNAL
    )
    calls = _count_purges(monkeypatch)
    outcomes = await compliance_erasure.reconcile_external_purges(
        db, tid, rebind=_superuser_rebind(db, tid)
    )
    # Only the open one (all_ok=false receipt) is re-purged; the clean one is not.
    assert outcomes == {str(pid): True}
    assert calls == [str(pid)]
    assert await _receipt_all_ok(db, tid, clean)
    receipts = await read_scalar(
        db,
        "SELECT array_agg((payload->'after'->>'all_ok')::boolean ORDER BY proposed_at) "
        "FROM action_event WHERE tenant_id=:t AND aggregate_id=:p "
        "AND event_type='person.erase.external'",
        t=tid,
        p=str(pid),
    )
    assert receipts == [False, True]


async def test_med2_retention_sweep_purges_after_commit_and_leaves_failures_open(
    committed_db, monkeypatch: pytest.MonkeyPatch, external_stores: FakeExternalStores
) -> None:
    """The sweep's real purge path: SQL commit, then purge + receipt; a purge
    that cannot complete counts failed and stays open for the reconciler."""
    from unittest.mock import MagicMock

    from contact_ops.agents import retention_sweep

    db = committed_db
    tid = await seed_tenant(db)
    ok_pid = await seed_person(db, tid, "Sweep Ok")
    bad_pid = await seed_person(db, tid, "Sweep Receipt Fails")
    await db.commit()

    real_receipt = compliance_erasure._emit_erase_external_receipt

    async def receipt(db_, *, tenant_id, person_id, external):
        if str(person_id) == str(bad_pid):
            raise RuntimeError("fictional receipt failure")
        await real_receipt(db_, tenant_id=tenant_id, person_id=person_id, external=external)

    monkeypatch.setattr(compliance_erasure, "_emit_erase_external_receipt", receipt)
    monkeypatch.setattr(
        retention_sweep, "_enumerate_tenant_ids", AsyncMock(return_value=[str(tid)])
    )
    monkeypatch.setattr(
        retention_sweep,
        "_candidate_rows_for_tenant",
        AsyncMock(return_value=[(str(ok_pid), "tombstone"), (str(bad_pid), "tombstone")]),
    )
    sweep_engine = create_async_engine(db.bind.url, poolclass=NullPool)
    monkeypatch.setattr(
        retention_sweep, "create_async_engine", MagicMock(return_value=sweep_engine)
    )
    settings = MagicMock(
        RETENTION_SWEEP_SHADOW=False,
        RETENTION_SWEEP_BATCH_LIMIT=10,
        RETENTION_TTL_SOURCE_SLUGS="",
        TENANT_GUC_NAME="app.tenant_id",
        UC_UID_GUC_NAME="app.uc_uid",
    )
    monkeypatch.setattr(retention_sweep, "_ttl_scope", lambda _s: ["fictional"])

    totals = await retention_sweep._sweep_async(settings)

    assert totals["purged"] == 1 and totals["failed"] == 1
    # Both SQL erasures stand; both people's stores were purged once.
    assert await read_scalar(
        db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
    ) == 0
    assert sorted(external_stores.qdrant_deleted) == sorted([str(ok_pid), str(bad_pid)])
    assert await _receipt_all_ok(db, tid, ok_pid)

    monkeypatch.setattr(compliance_erasure, "_emit_erase_external_receipt", real_receipt)
    outcomes = await compliance_erasure.reconcile_external_purges(
        db, tid, rebind=_superuser_rebind(db, tid)
    )
    assert outcomes == {str(bad_pid): True}
