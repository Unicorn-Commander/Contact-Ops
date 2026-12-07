"""CO-TXN-1: advisory outbox errors cannot roll back merge or unmerge."""

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from contact_ops.mcp.tools import data_quality as dq
from tests.txn_poison_helpers import committed_db as _committed_db
from tests.txn_poison_helpers import committed_db_template as _committed_db_template
from tests.txn_poison_helpers import context, fail_sql, read_scalar, seed_person, seed_tenant

committed_db = _committed_db
committed_db_template = _committed_db_template
pytestmark = pytest.mark.asyncio


async def test_committed_clones_leave_shared_connections_and_no_rows(
    postgres_container, committed_db_template
):
    shared = create_engine(
        make_url(postgres_container).set(drivername="postgresql+psycopg2"),
        poolclass=NullPool,
    )
    try:
        with shared.connect() as conn:
            # Keep an unrelated suite connection open throughout clone/drop.
            assert conn.scalar(text("SELECT 1")) == 1
            tenant_id = None
            for _ in range(2):
                fixture = _committed_db.__wrapped__(committed_db_template)
                try:
                    db = await anext(fixture)
                    name = db.bind.url.database
                    if tenant_id is not None:
                        assert await db.scalar(
                            text("SELECT count(*) FROM tenants WHERE id=:t"), {"t": tenant_id}
                        ) == 0
                    tenant_id = await seed_tenant(db)
                    person_id = await seed_person(db, tenant_id)
                    await db.commit()
                    assert await read_scalar(
                        db, "SELECT count(*) FROM persons WHERE id=:p", p=person_id
                    ) == 1
                finally:
                    await fixture.aclose()
                assert conn.scalar(
                    text("SELECT count(*) FROM pg_database WHERE datname=:n"), {"n": name}
                ) == 0
            assert conn.scalar(text("SELECT 1")) == 1
    finally:
        shared.dispose()


@pytest.mark.parametrize("kind", ["person", "organization"])
@pytest.mark.parametrize("operation", ["merge", "unmerge"])
async def test_outbox_failure_does_not_discard_merge(committed_db, kind, operation):
    db = committed_db
    tid = await seed_tenant(db)
    ctx = context(db, tid)
    if kind == "person":
        survivor = await seed_person(db, tid, "Fictional Survivor")
        loser = await seed_person(db, tid, "Fictional Alias")
        await db.execute(
            text("INSERT INTO emails (person_id, address) VALUES (:p, :a)"),
            {"p": loser, "a": f"{loser.hex}@example.com"},
        )
        merge, unmerge = dq.merge_people, dq.unmerge_people
        merge_input, unmerge_input = dq.MergePeopleInput, dq.UnmergePeopleInput
        table = "persons"
    else:
        survivor, loser = uuid.uuid4(), uuid.uuid4()
        for oid in (survivor, loser):
            await db.execute(
                text(
                    "INSERT INTO organizations (id, canonical_owner_tenant_id, "
                    "legal_name, display_name) VALUES (:o, :t, 'Fictional', 'Fictional')"
                ),
                {"o": oid, "t": tid},
            )
        person = await seed_person(db, tid)
        await db.execute(
            text(
                "INSERT INTO person_org_role (person_id, organization_id, role_type) "
                "VALUES (:p, :o, 'employee')"
            ),
            {"p": person, "o": loser},
        )
        merge, unmerge = dq.merge_organizations, dq.unmerge_organizations
        merge_input, unmerge_input = dq.MergeOrganizationsInput, dq.UnmergeOrganizationsInput
        table = "organizations"
    await db.commit()
    req = merge_input(survivor_id=survivor, loser_ids=[loser], dry_run=False)
    if operation == "unmerge":
        merged = await merge(ctx, req)
        await db.commit()
        with fail_sql(db.bind, "INSERT INTO event_outbox"):
            result = await unmerge(
                ctx, unmerge_input(merge_event_id=uuid.UUID(merged.merge_event_id))
            )
            await db.commit()
        expected = loser
        assert result.restored == [str(loser)]
    else:
        with fail_sql(db.bind, "INSERT INTO event_outbox"):
            result = await merge(ctx, req)
            await db.commit()
        expected = survivor
        assert result.merged == [str(loser)]
    assert result.status == "applied"
    assert await read_scalar(
        db,
        f"SELECT merged_into_id FROM {table} WHERE id=:p",  # noqa: S608 - fixed table names
        p=loser,
    ) == (survivor if operation == "merge" else None)
    if kind == "person":
        assert (
            await read_scalar(
                db, "SELECT person_id FROM emails WHERE address=:a", a=f"{loser.hex}@example.com"
            )
            == expected
        )
    else:
        assert (
            await read_scalar(
                db, "SELECT organization_id FROM person_org_role WHERE person_id=:p", p=person
            )
            == expected
        )
    assert await read_scalar(db, "SELECT count(*) FROM action_event WHERE tenant_id=:t", t=tid) == (
        2 if operation == "unmerge" else 1
    )
