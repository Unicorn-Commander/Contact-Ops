"""Real committed PostgreSQL sessions and deterministic server-side SQL faults."""

import json
import uuid
from contextlib import contextmanager

import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from contact_ops.mcp.registry import MCPContext


@pytest_asyncio.fixture
async def committed_db(postgres_container):
    # Clone the migrated harness into a database owned only by this test. Real
    # commits remain visible to fresh connections; teardown removes all rows,
    # including append-only audit rows and trigger-created outbox records.
    name = f"txn_{uuid.uuid4().hex}"
    url = make_url(postgres_container)
    admin = create_async_engine(
        url.set(database="postgres"), poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{url.database}"'))
    engine = create_async_engine(
        url.set(database=name),
        poolclass=NullPool,
        json_serializer=lambda value: json.dumps(value, default=str),
    )
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db
    finally:
        await engine.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE "{name}"'))
        await admin.dispose()


async def seed_tenant(db):
    tid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO tenants (id, slug, kind, display_name, owner_user_id, "
            "qdrant_namespace, garage_bucket_prefix) "
            "VALUES (:t, :slug, 'brand', 'Fictional Tenant', :t, :slug, :slug)"
        ),
        {"t": tid, "slug": f"txn-{tid.hex}"},
    )
    await db.commit()
    return tid


async def seed_person(db, tid, name="Fictional Person"):
    pid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO persons (id, canonical_owner_tenant_id, display_name) "
            "VALUES (:p, :t, :name)"
        ),
        {"p": pid, "t": tid, "name": name},
    )
    return pid


def context(db, tid, audit_db=None):
    return MCPContext(
        tenant_id=tid,
        user_id=str(tid),
        human_authority=str(tid),
        actor_chain={"sub": str(tid)},
        db=db,
        audit_db=audit_db or db,
        request_id="txn-poison-regression",
        claims={
            "realm_access": {"roles": ["ADMIN", "STAFF"]},
            "scope": (
                "person:read person:write person:delete email:write phone:write "
                "address:write identifier:write tag:write org:write employment:write tenant:write"
            ),
        },
    )


@contextmanager
def fail_sql(engine, needle, *, occurrence=1):
    """Replace one matching statement with a real PG division-by-zero error.

    Unlike a Python mock exception, this puts the active transaction in 25P02.
    Engine listeners also cover ORM flushes and survive per-record commits.
    """
    hits = []

    def inject(conn, cursor, statement, parameters, context, executemany):
        if needle in statement:
            hits.append(statement)
            if len(hits) == occurrence:
                return "SELECT 1 / 0 /* txn_poison_forced */", ()
        return statement, parameters

    event.listen(engine.sync_engine, "before_cursor_execute", inject, retval=True)
    try:
        yield hits
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", inject)
    assert len(hits) >= occurrence, f"fault not reached: {needle}"


async def read_scalar(db, sql, **params):
    async with db.bind.connect() as other:
        return await other.scalar(text(sql), params)
