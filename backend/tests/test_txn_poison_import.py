"""CO-TXN-2: optional child failures cannot discard committed import records."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import contact_ops.mcp  # noqa: F401 - initialize tool registry before importer module
from contact_ops.importers.base import CanonicalImportRecord, ProvenanceContext
from contact_ops.importers.mcp_writer import MCPImporterWriter
from tests.txn_poison_helpers import committed_db as _committed_db
from tests.txn_poison_helpers import context, fail_sql, read_scalar, seed_tenant

committed_db = _committed_db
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
