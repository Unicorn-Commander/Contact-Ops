"""Real committed PostgreSQL sessions and deterministic server-side SQL faults."""

import json
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from contact_ops.mcp.registry import MCPContext


@pytest.fixture(scope="session")
def committed_db_template(postgres_container):
    """Migrate a private template; the suite's shared database may be in use."""
    name = f"txn_template_{uuid.uuid4().hex}"
    url = make_url(postgres_container).set(database=name)
    admin = create_engine(
        url.set(drivername="postgresql+psycopg2", database="postgres"),
        poolclass=NullPool,
        isolation_level="AUTOCOMMIT",
    )
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
        try:
            # A subprocess leaves pytest's event loop and migration URL intact.
            # Alembic exits (closing all template connections) before cloning.
            # ConfigParser needs escaped percent signs in encoded socket URLs.
            migration_url = url.render_as_string(hide_password=False).replace("%", "%%")
            subprocess.run(  # noqa: S603 - fixed local migration command
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=Path(__file__).resolve().parent.parent,
                env={
                    **os.environ,
                    "MIGRATION_DATABASE_URL": migration_url,
                },
                check=True,
            )
            yield url
        finally:
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE "{name}"'))
    finally:
        admin.dispose()


@pytest_asyncio.fixture
async def committed_db(committed_db_template):
    # Clone the private template into a database owned only by this test. Real
    # commits remain visible to fresh connections; teardown removes all rows,
    # including append-only audit rows and trigger-created outbox records.
    name = f"txn_{uuid.uuid4().hex}"
    url = committed_db_template
    admin = create_async_engine(
        url.set(database="postgres"), poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{url.database}"'))
        try:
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
        finally:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{name}"'))
            # Confirm the cleanup: the database must be gone.
            async with admin.connect() as conn:
                row = await conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
                )
                assert row.first() is None, (
                    f"cleanup failed: database {name} still exists after DROP"
                )
    finally:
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


class FakeExternalStores:
    """In-memory Qdrant / Garage / FalkorDB doubles for the erasure purge.

    The real ``_purge_external_best_effort`` lazy-imports these three backends.
    Without doubles a test reaches for the configured hosts (``unicorn-falkordb``
    and friends): no network in tests, and an unresolvable host turns every
    purge into ``external_purge_failed``, which is what made CI red.
    """

    def __init__(self) -> None:
        self.qdrant_deleted: list[str] = []
        self.garage_deleted: list[tuple[str, str]] = []
        self.falkor_deleted: list[str] = []
        self.objects: dict[str, list[str]] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakeExternalStores":
        from contact_ops.agents.graph_sync import falkordb_client
        from contact_ops.services import qdrant_voice, storage

        stores = self

        class _Voice:
            async def delete_by_person_id(self, *, person_id):
                stores.qdrant_deleted.append(str(person_id))
                return 0

        class _Storage:
            def photo_bucket(self, slug):
                return f"contact-ops-photos-{slug}"

            def voice_bucket(self, slug):
                return f"contact-ops-voice-samples-{slug}"

            async def list_keys(self, *, bucket, prefix):
                return [k for k in stores.objects.get(bucket, []) if k.startswith(prefix)]

            async def delete(self, *, bucket, key):
                stores.objects.get(bucket, []).remove(key)
                stores.garage_deleted.append((bucket, key))

        class _Falkor:
            def __init__(self, *args, **kwargs):
                pass

            async def query(self, graph, cypher, params):
                stores.falkor_deleted.append(str(params["pid"]))

            async def close(self):
                return None

        monkeypatch.setattr(qdrant_voice, "get_voice_service", lambda: _Voice())
        monkeypatch.setattr(storage, "get_storage_service", lambda: _Storage())
        monkeypatch.setattr(falkordb_client, "FalkorDBGraphClient", _Falkor)
        return self
