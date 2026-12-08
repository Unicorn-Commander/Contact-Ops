"""CO-TXN-2: optional child failures cannot discard committed import records."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import contact_ops.mcp  # noqa: F401 - initialize tool registry before importer module
from contact_ops.importers.base import CanonicalImportRecord, ProvenanceContext
from contact_ops.importers.mcp_writer import MCPImporterWriter
from tests.txn_poison_helpers import committed_db as _committed_db
from tests.txn_poison_helpers import committed_db_template as _committed_db_template
from tests.txn_poison_helpers import context, fail_sql, read_scalar, seed_tenant

committed_db = _committed_db
committed_db_template = _committed_db_template
pytestmark = pytest.mark.asyncio


def record():
    return CanonicalImportRecord(
        source_record_id=uuid.uuid4().hex,
        display_name="Fictional Import",
        emails=[
            {"address": f"first-{uuid.uuid4().hex}@example.com"},
            {"address": f"second-{uuid.uuid4().hex}@example.com"},
        ],
        addresses=[{"street_address": "1 Example Lane", "country_code": "US"}],
        employments=[{"company": "Fictional Employer"}],
        identifiers=[{"namespace": "fictional", "value": uuid.uuid4().hex}],
    )


@pytest.mark.parametrize(
    "needle,field",
    [
        ("INSERT INTO emails", "emails[0]"),
        ("INSERT INTO person_org_role", "employments[0]"),
        ("INSERT INTO identifiers", "identifiers[0]"),
        ("INSERT INTO phones", "phones[0]"),
        ("INSERT INTO postal_addresses", "addresses[0]"),
    ],
)
async def test_child_sql_failure_commits_parent_and_other_children(committed_db, needle, field):
    db = committed_db
    tid = await seed_tenant(db)
    writer = MCPImporterWriter(
        ctx=context(db, tid),
        dry_run=False,
        provenance=ProvenanceContext("google_csv", "https://example.com"),
    )
    item = record()
    if field == "phones[0]":
        # Every test commits; choose an unused fictional 555-01xx number so the
        # tool's global duplicate check cannot skip the SQL fault on a rerun.
        number = await db.scalar(
            text(
                "SELECT '+141555501' || lpad(i::text, 2, '0') FROM generate_series(0, 99) i "
                "WHERE NOT EXISTS (SELECT 1 FROM phones WHERE "
                "e164 = '+141555501' || lpad(i::text, 2, '0')) LIMIT 1"
            )
        )
        assert number is not None
        data = item.model_dump()
        data["phones"] = [{"e164": number}]
        item = CanonicalImportRecord.model_validate(data)
    with fail_sql(db.bind, needle):
        result = await writer.write_records([item])
    assert result.stats.created == 1 and result.stats.errors == 0
    pid = await read_scalar(db, "SELECT id FROM persons WHERE canonical_owner_tenant_id=:t", t=tid)
    assert pid is not None
    emails = await read_scalar(db, "SELECT count(*) FROM emails WHERE person_id=:p", p=pid)
    assert emails == (1 if field == "emails[0]" else 2)
    assert result.skipped_fields == [
        {
            "source_record_id": item.source_record_id,
            "field": field,
            "reason_code": "CHILD_WRITE_FAILED",
        }
    ]
    assert all("division by zero" not in error and "SELECT" not in error for error in result.errors)
    if field == "emails[0]":
        assert (
            await read_scalar(
                db,
                "SELECT count(*) FROM facts WHERE subject_id=:p AND predicate='emails[0].address'",
                p=pid,
            )
            == 0
        )
    if field == "employments[0]":
        assert (
            await read_scalar(
                db, "SELECT count(*) FROM organizations WHERE canonical_owner_tenant_id=:t", t=tid
            )
            == 0
        )


async def test_child_audit_failure_rolls_back_child_but_keeps_parent(committed_db, monkeypatch):
    db = committed_db
    tid = await seed_tenant(db)
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        writer = MCPImporterWriter(
            ctx=context(db, tid, audit),
            dry_run=False,
            provenance=ProvenanceContext("google_csv", "https://example.com"),
        )

        # Separate audit transaction's provenance FK visibility is a pre-existing
        # concern; this test targets the child + child-audit savepoint pair.
        async def no_facts(*args, **kwargs):
            pass

        monkeypatch.setattr(writer, "_record_person_facts", no_facts)
        item = record().model_copy(
            update={"employments": [], "identifiers": [], "phones": [], "addresses": []}
        )
        with fail_sql(db.bind, "INSERT INTO action_event", occurrence=2):
            result = await writer.write_records([item])
        assert result.stats.created == 1 and result.stats.errors == 0
        pid = await read_scalar(
            db, "SELECT id FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        assert pid is not None
        assert await read_scalar(db, "SELECT count(*) FROM emails WHERE person_id=:p", p=pid) == 1
        assert result.skipped_fields[0]["field"] == "emails[0]"
        assert (
            await read_scalar(db, "SELECT count(*) FROM action_event WHERE tenant_id=:t", t=tid)
            == 2
        )


async def test_failed_parent_commit_never_increments_created(committed_db):
    db = committed_db
    tid = await seed_tenant(db)
    # Deferred constraint fires at COMMIT, after all the writer's work succeeds.
    await db.execute(
        text("CREATE TEMP TABLE commit_guard (value int UNIQUE DEFERRABLE INITIALLY DEFERRED)")
    )
    await db.execute(text("INSERT INTO commit_guard VALUES (1), (1)"))
    writer = MCPImporterWriter(
        ctx=context(db, tid),
        dry_run=False,
        provenance=ProvenanceContext("google_csv", "https://example.com"),
    )
    result = await writer.write_records([record()])
    assert result.stats.errors == 1
    assert result.stats.created == 0
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 0
    )


async def test_failed_tags_are_not_written_by_parent(committed_db):
    db = committed_db
    tid = await seed_tenant(db)
    writer = MCPImporterWriter(
        ctx=context(db, tid),
        dry_run=False,
        provenance=ProvenanceContext("google_csv", "https://example.com"),
    )
    item = record().model_copy(
        update={"employments": [], "identifiers": [], "tags": ["Sourced Prospect"], "addresses": []}
    )
    # Parent + two emails succeed; fail the tag audit after the tag SQL writes.
    with fail_sql(db.bind, "INSERT INTO action_event", occurrence=4):
        result = await writer.write_records([item])
    assert result.stats.created == 1 and result.stats.errors == 0
    assert result.skipped_fields[0]["field"] == "tags"
    assert (
        await read_scalar(db, "SELECT tags FROM person_tenant_membership WHERE tenant_id=:t", t=tid)
        == []
    )
    assert (
        await read_scalar(
            db, "SELECT category FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == "PROSPECT"
    )


async def test_invalid_child_input_keeps_parent(committed_db):
    db = committed_db
    tid = await seed_tenant(db)
    writer = MCPImporterWriter(
        ctx=context(db, tid),
        dry_run=False,
        provenance=ProvenanceContext("google_csv", "https://example.com"),
    )
    data = record().model_dump()
    data.update(tags=["!"], phones=[{"e164": "bad"}])
    # Phone validation belongs to the child tool.
    item = CanonicalImportRecord.model_validate(data)
    result = await writer.write_records([item])
    assert result.stats.created == 1 and result.stats.errors == 0
    assert {entry["field"] for entry in result.skipped_fields} == {"phones[0]", "tags"}
    assert {entry["reason_code"] for entry in result.skipped_fields} == {"VALIDATION_FAILED"}
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 1
    )


async def test_import_job_persists_skips_for_mcp_callers(committed_db, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from contact_ops.core import database
    from contact_ops.importers.job_runner import create_import_job
    from contact_ops.mcp.tools import imports

    db = committed_db
    tid = await seed_tenant(db)
    ctx = context(db, tid)
    handle = await create_import_job(ctx, source="google_csv", source_uri="https://example.com")
    await db.commit()

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(database, "async_session_maker", session)
    monkeypatch.setattr(database, "audit_session_maker", session)
    item = record()
    with fail_sql(db.bind, "INSERT INTO emails"):
        await imports._run_import_job(
            req=imports.ImportContactsInput(
                source="google_csv", file_uri="fictional.csv", tenant_id=tid, dry_run=False
            ),
            importer=SimpleNamespace(source_uri="https://example.com"),
            records=[item],
            job_id=handle.job_id,
            user_id=ctx.user_id,
            actor_chain=ctx.actor_chain,
            human_authority=ctx.human_authority,
            request_id=ctx.request_id,
            claims=ctx.claims,
        )
    # Read the job through its real public status tool using a fresh connection.
    async with AsyncSession(db.bind) as reader:
        status = await imports.get_import_job_status(
            context(reader, tid), imports.ImportJobStatusInput(job_id=handle.job_id)
        )
    assert status.status == "completed"
    assert status.stats["created"] == 1 and status.stats["errors"] == 0
    assert status.stats["skipped"] == 1
    assert status.error_log == [f"{item.source_record_id}: skipped emails[0]: CHILD_WRITE_FAILED"]


async def test_audit_commit_failure_reports_created_and_retries(committed_db, monkeypatch):
    db = committed_db
    tid = await seed_tenant(db)
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        # Fail only the audit COMMIT, after its inserts and the app COMMIT succeed.
        await audit.execute(
            text(
                "CREATE TEMP TABLE audit_commit_guard "
                "(value int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
            )
        )
        await audit.execute(text("INSERT INTO audit_commit_guard VALUES (1), (1)"))
        writer = MCPImporterWriter(
            ctx=context(db, tid, audit),
            dry_run=False,
            provenance=ProvenanceContext("google_csv", "https://example.com"),
        )

        async def no_facts(*args, **kwargs):
            pass

        monkeypatch.setattr(writer, "_record_person_facts", no_facts)
        item = record().model_copy(update={"employments": [], "identifiers": [], "addresses": []})
        result = await writer.write_records([item])
        assert result.stats.created == 1 and result.stats.errors == 0
        pid = await read_scalar(
            db, "SELECT id FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        assert pid is not None
        assert result.audit_pending == [
            {
                "source_record_id": item.source_record_id,
                "person_id": str(pid),
                "reason_code": "AUDIT_PENDING",
            }
        ]
        assert result.errors == [f"{item.source_record_id}: AUDIT_PENDING"]
        assert (
            await read_scalar(db, "SELECT count(*) FROM action_event WHERE tenant_id=:t", t=tid)
            == 0
        )
        assert (
            await read_scalar(
                db,
                "SELECT count(*) FROM event_outbox WHERE tenant_id=:t AND channel='import.audit'",
                t=tid,
            )
            == 3
        )
        await db.rollback()

    # A fresh process/session can drain the durable app outbox into the audit store.
    from contact_ops.importers.audit_outbox import drain_audit_outbox

    async with AsyncSession(db.bind) as retry_db, AsyncSession(db.bind) as retry_audit:
        assert await drain_audit_outbox(retry_db, retry_audit, tid) == 3
        assert await drain_audit_outbox(retry_db, retry_audit, tid) == 0
    assert await read_scalar(db, "SELECT count(*) FROM action_event WHERE tenant_id=:t", t=tid) == 3
    assert (
        await read_scalar(
            db,
            "SELECT count(*) FROM event_outbox WHERE tenant_id=:t AND channel='import.audit'",
            t=tid,
        )
        == 0
    )


async def test_parent_error_uses_reason_code(committed_db):
    db = committed_db
    tid = await seed_tenant(db)
    writer = MCPImporterWriter(
        ctx=context(db, tid),
        dry_run=False,
        provenance=ProvenanceContext("google_csv", "https://example.com"),
    )
    item = record()
    with fail_sql(db.bind, "INSERT INTO persons"):
        result = await writer.write_records([item])
    assert result.stats.created == 0 and result.stats.errors == 1
    assert result.errors == [f"{item.source_record_id}: ROW_WRITE_FAILED"]

async def test_row_error_reason_code_has_no_raw_exception(committed_db):
    """CO-TXN-FU-1 R1: row import errors carry a reason code, not the raw exception text.

    The forced PG error message is 'division by zero'. The job error_log must
    carry the ROW_WRITE_FAILED reason code and NOT the raw exception message.
    """
    db = committed_db
    tid = await seed_tenant(db)
    writer = MCPImporterWriter(
        ctx=context(db, tid),
        dry_run=False,
        provenance=ProvenanceContext("google_csv", "https://example.com"),
    )
    item = record()
    with fail_sql(db.bind, "INSERT INTO persons"):
        result = await writer.write_records([item])
    assert result.stats.errors == 1
    for entry in result.errors:
        assert "division by zero" not in entry, (
            f"raw exception text leaked into error_log: {entry}"
        )
    assert result.errors == [f"{item.source_record_id}: ROW_WRITE_FAILED"]


async def test_audit_commit_failure_counts_as_imported_not_error(committed_db, monkeypatch):
    """CO-TXN-FU-1 R2: an audit-commit failure counts the person as imported, not as an error.

    The app commit is already durable at the point the audit commit fails.
    The person IS created in the DB. The stats must reflect created=1, errors=0.
    The AUDIT_PENDING entry in result.errors is informational, not a row failure.
    """
    db = committed_db
    tid = await seed_tenant(db)
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        await audit.execute(
            text(
                "CREATE TEMP TABLE audit_commit_guard "
                "(value int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
            )
        )
        await audit.execute(text("INSERT INTO audit_commit_guard VALUES (1), (1)"))
        writer = MCPImporterWriter(
            ctx=context(db, tid, audit),
            dry_run=False,
            provenance=ProvenanceContext("google_csv", "https://example.com"),
        )

        async def no_facts(*args, **kwargs):
            pass

        monkeypatch.setattr(writer, "_record_person_facts", no_facts)
        item = record().model_copy(update={"employments": [], "identifiers": [], "addresses": []})
        result = await writer.write_records([item])
        # The person is counted as imported (created), NOT as an error.
        assert result.stats.created == 1, "person must be counted as created/imported"
        assert result.stats.errors == 0, "audit-commit failure must not count as a row error"
        # R2-3 (d): the pending audit is surfaced under audit_pending with the
        # AUDIT_PENDING reason code, and the row is NOT flagged as a write
        # failure (ROW_WRITE_FAILED is for a rolled-back app commit).
        assert result.audit_pending, "the pending audit must be recorded"
        assert all(entry["reason_code"] == "AUDIT_PENDING" for entry in result.audit_pending)
        assert all("ROW_WRITE_FAILED" not in err for err in result.errors)
        # The person IS in the database.
        pid = await read_scalar(
            db, "SELECT id FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        assert pid is not None, "person must be committed to the DB"
        await db.rollback()


async def test_audit_retry_after_lost_ack_is_idempotent(committed_db, monkeypatch):
    from contact_ops.importers.audit_outbox import drain_audit_outbox

    db = committed_db
    tid = await seed_tenant(db)
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        writer = MCPImporterWriter(
            ctx=context(db, tid, audit),
            dry_run=False,
            provenance=ProvenanceContext("google_csv", "https://example.com"),
        )
        item = CanonicalImportRecord(
            source_record_id=uuid.uuid4().hex, display_name="Fictional Retry"
        )

        async def no_facts(*args, **kwargs):
            pass

        monkeypatch.setattr(writer, "_record_person_facts", no_facts)
        result = await writer.write_records([item])
        assert result.stats.created == 1 and result.audit_pending == []
        await db.rollback()
        # The audit has committed, but acknowledging the outbox fails in real SQL.
        with fail_sql(db.bind, "DELETE FROM event_outbox"):
            with pytest.raises(Exception, match="division by zero"):
                await drain_audit_outbox(db, audit, tid)
        assert (
            await read_scalar(
                db,
                "SELECT count(*) FROM event_outbox WHERE tenant_id=:t AND channel='import.audit'",
                t=tid,
            )
            == 1
        )
        assert await drain_audit_outbox(db, audit, tid) == 1
    assert await read_scalar(db, "SELECT count(*) FROM action_event WHERE tenant_id=:t", t=tid) == 1


async def test_pending_audit_is_redacted_before_erasure_and_retry(committed_db, monkeypatch):
    from unittest.mock import AsyncMock

    from contact_ops.importers.audit_outbox import drain_audit_outbox
    from contact_ops.services import compliance_erasure

    db = committed_db
    tid = await seed_tenant(db)
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        await audit.execute(
            text(
                "CREATE TEMP TABLE audit_commit_guard "
                "(value int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
            )
        )
        await audit.execute(text("INSERT INTO audit_commit_guard VALUES (1), (1)"))
        writer = MCPImporterWriter(
            ctx=context(db, tid, audit),
            dry_run=False,
            provenance=ProvenanceContext("google_csv", "https://example.com"),
        )

        async def no_facts(*args, **kwargs):
            pass

        monkeypatch.setattr(writer, "_record_person_facts", no_facts)
        item = CanonicalImportRecord(
            source_record_id=uuid.uuid4().hex,
            display_name="Fictional Erased",
            emails=[{"address": "REMOVED"}],
        )
        result = await writer.write_records([item])
        pid = result.audit_pending[0]["person_id"]
        monkeypatch.setattr(
            compliance_erasure, "_purge_external_best_effort", AsyncMock(return_value={})
        )
        await compliance_erasure.purge_person(db, str(tid), pid)
        await db.commit()
        assert await drain_audit_outbox(db, audit, tid) == 2
    events = await read_scalar(
        db, "SELECT jsonb_agg(payload)::text FROM action_event WHERE tenant_id=:t", t=tid
    )
    assert "REMOVED" not in events
    assert "Fictional Erased" not in events


async def test_audit_retry_task_is_scheduled_and_delivers(committed_db, monkeypatch):
    from unittest.mock import AsyncMock

    from contact_ops.agents import import_audit_drain
    from contact_ops.agents.runtime import make_celery_app
    from contact_ops.core.config import get_settings

    db = committed_db
    tid = await seed_tenant(db)
    async with AsyncSession(db.bind, expire_on_commit=False) as audit:
        writer = MCPImporterWriter(
            ctx=context(db, tid, audit),
            dry_run=False,
            provenance=ProvenanceContext("google_csv", "https://example.com"),
        )

        async def no_facts(*args, **kwargs):
            pass

        monkeypatch.setattr(writer, "_record_person_facts", no_facts)
        result = await writer.write_records(
            [
                CanonicalImportRecord(
                    source_record_id=uuid.uuid4().hex, display_name="Fictional Beat"
                )
            ]
        )
        assert result.stats.created == 1
        await db.rollback()
    monkeypatch.setattr(
        import_audit_drain, "_enumerate_tenant_ids", AsyncMock(return_value=[str(tid)])
    )
    cfg = get_settings().model_copy(
        update={
            "DATABASE_URL": db.bind.url.render_as_string(hide_password=False),
            "AUDIT_DATABASE_URL": db.bind.url.render_as_string(hide_password=False),
        }
    )
    assert await import_audit_drain.drain_all_tenants(cfg) == {"delivered": 1}
    app = make_celery_app()
    assert app.conf.beat_schedule["import-audit-drain"]["task"] in app.tasks


async def test_import_job_exposes_pending_audit(committed_db, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from contact_ops.core import database
    from contact_ops.importers.job_runner import create_import_job
    from contact_ops.mcp.tools import imports

    db = committed_db
    tid = await seed_tenant(db)
    ctx = context(db, tid)
    handle = await create_import_job(ctx, source="google_csv", source_uri="https://example.com")
    await db.commit()

    @asynccontextmanager
    async def app_session():
        yield db

    @asynccontextmanager
    async def audit_session():
        async with AsyncSession(db.bind, expire_on_commit=False) as audit:
            await audit.execute(
                text(
                    "CREATE TEMP TABLE audit_commit_guard "
                    "(value int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
                )
            )
            await audit.execute(text("INSERT INTO audit_commit_guard VALUES (1), (1)"))
            yield audit

    async def no_facts(*args, **kwargs):
        pass

    monkeypatch.setattr(database, "async_session_maker", app_session)
    monkeypatch.setattr(database, "audit_session_maker", audit_session)
    monkeypatch.setattr(MCPImporterWriter, "_record_person_facts", no_facts)
    item = CanonicalImportRecord(source_record_id=uuid.uuid4().hex, display_name="Fictional Job")
    await imports._run_import_job(
        req=imports.ImportContactsInput(
            source="google_csv", file_uri="fictional.csv", tenant_id=tid, dry_run=False
        ),
        importer=SimpleNamespace(source_uri="https://example.com"),
        records=[item],
        job_id=handle.job_id,
        user_id=ctx.user_id,
        actor_chain=ctx.actor_chain,
        human_authority=ctx.human_authority,
        request_id=ctx.request_id,
        claims=ctx.claims,
    )
    async with AsyncSession(db.bind) as reader:
        status = await imports.get_import_job_status(
            context(reader, tid), imports.ImportJobStatusInput(job_id=handle.job_id)
        )
    assert status.stats["created"] == 1 and status.stats["errors"] == 0
    assert status.error_log == [f"{item.source_record_id}: AUDIT_PENDING"]


async def test_completed_job_does_not_commit_audit_again(committed_db, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from sqlalchemy.exc import IntegrityError

    from contact_ops.core import database
    from contact_ops.importers.job_runner import create_import_job
    from contact_ops.mcp.tools import imports

    db = committed_db
    tid = await seed_tenant(db)
    ctx = context(db, tid)
    handle = await create_import_job(ctx, source="google_csv", source_uri="https://example.com")
    await db.commit()
    audit_commits = []

    @asynccontextmanager
    async def app_session():
        yield db

    @asynccontextmanager
    async def audit_session():
        async with AsyncSession(db.bind, expire_on_commit=False) as audit:
            commit = audit.commit

            async def commit_with_deferred_fault():
                audit_commits.append(True)
                if len(audit_commits) == 2:
                    # Only the redundant final commit fails; the writer's audit
                    # and contact have already committed in separate sessions.
                    await audit.execute(
                        text(
                            "CREATE TEMP TABLE final_audit_guard "
                            "(value int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
                        )
                    )
                    await audit.execute(text("INSERT INTO final_audit_guard VALUES (1), (1)"))
                    with pytest.raises(IntegrityError) as caught:
                        await commit()
                    assert caught.value.orig.sqlstate == "23505"
                    raise caught.value
                await commit()

            monkeypatch.setattr(audit, "commit", commit_with_deferred_fault)
            yield audit

    async def no_facts(*args, **kwargs):
        pass

    monkeypatch.setattr(database, "async_session_maker", app_session)
    monkeypatch.setattr(database, "audit_session_maker", audit_session)
    monkeypatch.setattr(MCPImporterWriter, "_record_person_facts", no_facts)
    item = CanonicalImportRecord(source_record_id=uuid.uuid4().hex, display_name="Fictional Job")
    await imports._run_import_job(
        req=imports.ImportContactsInput(
            source="google_csv", file_uri="fictional.csv", tenant_id=tid, dry_run=False
        ),
        importer=SimpleNamespace(source_uri="https://example.com"),
        records=[item],
        job_id=handle.job_id,
        user_id=ctx.user_id,
        actor_chain=ctx.actor_chain,
        human_authority=ctx.human_authority,
        request_id=ctx.request_id,
        claims=ctx.claims,
    )
    async with AsyncSession(db.bind) as reader:
        status = await imports.get_import_job_status(
            context(reader, tid), imports.ImportJobStatusInput(job_id=handle.job_id)
        )
    assert (
        await read_scalar(
            db, "SELECT count(*) FROM persons WHERE canonical_owner_tenant_id=:t", t=tid
        )
        == 1
    )
    assert (
        await read_scalar(db, "SELECT count(*) FROM action_event WHERE tenant_id=:t", t=tid)
        == 1
    )
    assert status.status == "completed"
    assert status.stats == {"created": 1, "merged": 0, "candidates": 0, "errors": 0, "skipped": 0}
    assert status.progress == 1 and status.completed_at is not None
    # All audits landed: neither AUDIT_PENDING nor raw SQL exception text belongs here.
    assert status.error_log == []
    assert len(audit_commits) == 1
