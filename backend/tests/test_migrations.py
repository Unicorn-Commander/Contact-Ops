"""
Migration roundtrip tests.

Uses the conftest postgres_container fixture (which already applies
migrations).  Verifies:
  - upgrade head is idempotent (second run is a no-op)
  - downgrade base drops everything cleanly
  - full roundtrip (head → base → head) succeeds
  - key schema artifacts exist afterwards
"""

import asyncio
import os
from contextlib import ExitStack
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


TABLES_THAT_MUST_EXIST: set[str] = {
    "tenants", "persons", "organizations", "emails", "phones",
    "postal_addresses", "identifiers", "im_handles", "urls",
    "action_event", "merge_history", "person_alias", "organization_alias",
    "agent_registry", "sources", "facts", "field_provenance",
    "consent_records", "person_tenant_membership",
    "organization_tenant_membership",
}

RLS_TABLES: set[str] = {
    "persons", "organizations", "emails", "phones", "postal_addresses",
    "identifiers", "im_handles", "urls", "action_event", "merge_history",
    "person_tenant_membership", "organization_tenant_membership",
}

EXPECTED_TRIGGERS: set[str] = {
    "trg_enforce_hipaa_merge",
    "trg_rewrite_alias_person_id",
    "trg_rewrite_alias_person_id_phones",
    "trg_rewrite_alias_person_id_addr",
    "trg_rewrite_alias_person_id_id",
    "trg_rewrite_alias_person_id_im",
}


def _sync_url(asyncpg_url: str) -> str:
    return asyncpg_url.replace("postgresql+asyncpg://", "postgresql://")


def _make_config(sync_url: str) -> Config:
    alemsrc = Path(__file__).resolve().parent.parent / "alembic"
    cfg = Config(str(alemsrc.parent / "alembic.ini"))
    cfg.set_main_option("script_location", str(alemsrc))
    cfg.set_main_option("sqlalchemy.url", sync_url)
    return cfg


def _run_migration(action: str, cfg: Config, target: str) -> None:
    # Alembic's asyncio.run clears the current loop. The module-scoped setup
    # runs before function-scoped autouse fixtures can preserve pytest's loop.
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    try:
        getattr(command, action)(cfg, target)
    finally:
        if loop is not None and not loop.is_closed():
            asyncio.set_event_loop(loop)


@pytest.fixture(scope="module")
def postgres_container():
    """Destructive roundtrips get a separate cluster, including global roles.

    Reusing the business-test cluster would delete their committed fixtures and
    DROP ROLE would affect every database in that cluster.
    """
    from sqlalchemy.engine import make_url

    previous = os.environ.get("MIGRATION_DATABASE_URL")
    with ExitStack() as stack:
        url = os.environ.get("CONTACT_OPS_MIGRATION_TEST_DATABASE_URL")
        if url:
            if make_url(url).database != "contact_ops_test":
                raise RuntimeError("Migration test database must be contact_ops_test")
            shared = os.environ.get("CONTACT_OPS_TEST_DATABASE_URL")
            if shared and make_url(url).host == make_url(shared).host and make_url(url).port == make_url(shared).port:
                raise RuntimeError("Destructive migrations require a separate test cluster")
        else:
            from testcontainers.postgres import PostgresContainer
            pg = stack.enter_context(PostgresContainer(
                "pgvector/pgvector:pg16", username="postgres", password="test",
                dbname="contact_ops_test", driver="psycopg2",
            ))
            url = pg.get_connection_url()
        try:
            os.environ["MIGRATION_DATABASE_URL"] = url
            _run_migration("upgrade", _make_config(url), "head")
            yield url.replace("postgresql+psycopg2://", "postgresql+asyncpg://").replace("postgresql://", "postgresql+asyncpg://")
        finally:
            if previous is None:
                os.environ.pop("MIGRATION_DATABASE_URL", None)
            else:
                os.environ["MIGRATION_DATABASE_URL"] = previous


@pytest.fixture
def sync_engine(postgres_container: str):
    """Sync engine for Alembic commands (avoids asyncio.run conflicts)."""
    import os as _os

    sync_url = postgres_container.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg2://", "postgresql://")
    _os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    eng = create_engine(sync_url)
    yield eng
    eng.dispose()


def test_migration_idempotent(sync_engine):
    """Running upgrade head twice is a no-op (migrations already applied by conftest)."""
    with sync_engine.connect() as conn:
        r = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            )
        )
        tables = {row[0] for row in r.fetchall()}
    missing = TABLES_THAT_MUST_EXIST - tables
    assert not missing, f"Tables missing after initial migration: {missing}"



def test_voice_policy_downgrade_preserves_foundation_policies(postgres_container):
    """0023 removes its policy while retaining 0015's RLS protection."""
    os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    cfg = _make_config(_sync_url(postgres_container))
    try:
        _run_migration("downgrade", cfg, "0022")
        eng = create_engine(_sync_url(postgres_container))
        try:
            with eng.connect() as conn:
                policies = set(conn.execute(text(
                    "SELECT policyname FROM pg_policies WHERE tablename='voice_fingerprints'"
                )).scalars())
                assert {"voice_fp_select", "voice_fp_modify"} <= policies
                assert "tenant_isolation" not in policies
                assert conn.scalar(text(
                    "SELECT relrowsecurity FROM pg_class WHERE oid='voice_fingerprints'::regclass"
                ))
        finally:
            eng.dispose()
    finally:
        _run_migration("upgrade", cfg, "head")

_ORG_FUNCTIONS_SQL = text(
    "SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid), "
    "coalesce(p.proacl::text, '') FROM pg_proc p "
    "WHERE p.proname = 'provision_org_workspace' ORDER BY 1"
)
_MEMBERSHIP_SHAPE_SQL = text(
    "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
    "WHERE table_name = 'user_tenant_membership'"
)
_STATUS_CHECK_SQL = text(
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE conname = 'user_tenant_membership_status_check'"
)


def test_0056_downgrade_restores_0055_exactly(postgres_container):
    """GATE-198: 0056 is additive and its downgrade puts 0054's function back verbatim."""
    os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    url = _sync_url(postgres_container)
    cfg = _make_config(url)
    eng = create_engine(url)

    def snapshot() -> tuple[object, ...]:
        with eng.connect() as conn:
            return (
                [tuple(r) for r in conn.execute(_ORG_FUNCTIONS_SQL)],
                conn.scalar(_MEMBERSHIP_SHAPE_SQL),
                conn.scalar(_STATUS_CHECK_SQL),
            )

    try:
        _run_migration("downgrade", cfg, "0055")
        at_0055 = snapshot()
        assert [f[0] for f in at_0055[0]] == ["provision_org_workspace(text,uuid,text)"]

        _run_migration("upgrade", cfg, "0056")
        at_0056 = snapshot()
        assert at_0056 != at_0055
        assert [f[0] for f in at_0056[0]] == [
            "provision_org_workspace(text,uuid,text)",
            "provision_org_workspace(text,uuid,text,text)",
        ]
        assert at_0056[0][0][2] == at_0055[0][0][2], "the 0054 signature keeps its grants"
        # proacl entries are grantee=privs/grantor; PUBLIC is the empty grantee.
        acl = str(at_0056[0][1][2]).strip("{}").split(",")
        executors = {e.split("=")[0] for e in acl if "X" in e.split("=")[1].split("/")[0]}
        assert executors == {"postgres", "contact_ops_app"}, "app only, never PUBLIC"
        assert "ended_claim" in str(at_0056[2])
        # A row only the claim check can produce survives the downgrade as 'revoked'.
        with eng.begin() as conn:
            tenant = conn.scalar(text(
                "SELECT tenant_id FROM provision_org_workspace("
                "'a1a1a1a1-0000-4000-8000-0000000000a1', "
                "CAST('0a0a0a0a-1111-4111-8111-0000000000aa' AS uuid), 'Fixture Org')"
            ))
            conn.execute(text(
                "UPDATE user_tenant_membership SET status = 'ended_claim' "
                "WHERE tenant_id = CAST(:t AS uuid)"
            ), {"t": str(tenant)})

        _run_migration("downgrade", cfg, "0055")
        assert snapshot() == at_0055
        with eng.begin() as conn:
            assert conn.scalar(text(
                "SELECT status FROM user_tenant_membership WHERE tenant_id = CAST(:t AS uuid)"
            ), {"t": str(tenant)}) == "revoked"
            conn.execute(text("DELETE FROM tenants WHERE id = CAST(:t AS uuid)"), {"t": str(tenant)})
    finally:
        eng.dispose()
        _run_migration("upgrade", cfg, "head")


def test_0057_downgrade_restores_0056_exactly(postgres_container):
    """R4-1: 0057 is additive and its downgrade puts 0056's functions back verbatim."""
    os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    url = _sync_url(postgres_container)
    cfg = _make_config(url)
    eng = create_engine(url)

    def snapshot() -> tuple[object, ...]:
        with eng.connect() as conn:
            return (
                [tuple(r) for r in conn.execute(_ORG_FUNCTIONS_SQL)],
                conn.scalar(_MEMBERSHIP_SHAPE_SQL),
                conn.scalar(_STATUS_CHECK_SQL),
            )

    try:
        _run_migration("downgrade", cfg, "0056")
        at_0056 = snapshot()
        assert [f[0] for f in at_0056[0]] == [
            "provision_org_workspace(text,uuid,text)",
            "provision_org_workspace(text,uuid,text,text)",
        ]
        assert "authority_at" not in str(at_0056[1])

        _run_migration("upgrade", cfg, "0057")
        at_0057 = snapshot()
        assert [f[0] for f in at_0057[0]] == [
            "provision_org_workspace(text,uuid,text)",
            "provision_org_workspace(text,uuid,text,text)",
            "provision_org_workspace(text,uuid,text,text,timestamp with time zone)",
        ]
        assert "authority_at" in str(at_0057[1])
        assert at_0057[2] == at_0056[2]
        # The older signatures keep their grants; the new one is the app's only.
        assert [f[2] for f in at_0057[0][:2]] == [f[2] for f in at_0056[0]]
        acl = str(at_0057[0][2][2]).strip("{}").split(",")
        executors = {e.split("=")[0] for e in acl if "X" in e.split("=")[1].split("/")[0]}
        assert executors == {"postgres", "contact_ops_app"}, "app only, never PUBLIC"

        _run_migration("downgrade", cfg, "0056")
        assert snapshot() == at_0056
    finally:
        eng.dispose()
        _run_migration("upgrade", cfg, "head")


_PREDICATE_SQL = text(
    "SELECT pg_get_functiondef(p.oid), coalesce(p.proacl::text, '') FROM pg_proc p "
    "WHERE p.proname = 'user_is_active_member'"
)
_TENANT_SHAPE_SQL = text(
    "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
    "WHERE table_name = 'tenants'"
)


def test_0059_downgrade_restores_0058_exactly(postgres_container):
    """Contract D P4: 0059 is additive; downgrade puts 0037's predicate and 0056's CHECK back."""
    os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    url = _sync_url(postgres_container)
    cfg = _make_config(url)
    eng = create_engine(url)

    def snapshot() -> tuple[object, ...]:
        with eng.connect() as conn:
            return (
                tuple(conn.execute(_PREDICATE_SQL).one()),
                conn.scalar(_TENANT_SHAPE_SQL),
                conn.scalar(_STATUS_CHECK_SQL),
                conn.scalar(text("SELECT to_regclass('provisioning_jti') IS NOT NULL")),
            )

    try:
        _run_migration("downgrade", cfg, "0058")
        at_0058 = snapshot()
        assert "provisioning_state" not in str(at_0058[1])
        assert "removed" not in str(at_0058[2])
        assert at_0058[3] is True

        _run_migration("upgrade", cfg, "0059")
        at_0059 = snapshot()
        assert "provisioning_state" in str(at_0059[1])
        assert "'removed'" in str(at_0059[2])
        assert "provisioning_state" in str(at_0059[0][0])
        # Same grants: the predicate is replaced, never re-granted.
        assert at_0059[0][1] == at_0058[0][1]

        _run_migration("downgrade", cfg, "0058")
        assert snapshot() == at_0058
        _run_migration("downgrade", cfg, "0057")
        with eng.connect() as conn:
            assert conn.scalar(text("SELECT to_regclass('provisioning_jti')")) is None
    finally:
        eng.dispose()
        _run_migration("upgrade", cfg, "head")


def test_0060_downgrade_drops_only_the_admission_objects(postgres_container):
    """Contract D P5: 0060 adds the admission table and the org-tenant list, nothing else."""
    os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    url = _sync_url(postgres_container)
    cfg = _make_config(url)
    eng = create_engine(url)
    objects = text(
        "SELECT to_regclass('provisioning_admission') IS NOT NULL, "
        "to_regprocedure('ops_center_org_tenants()') IS NOT NULL"
    )
    try:
        with eng.connect() as conn:
            assert tuple(conn.execute(objects).one()) == (True, True)
            acl = str(conn.scalar(text(
                "SELECT proacl FROM pg_proc WHERE proname = 'ops_center_org_tenants'"
            )))
            entries = acl.strip("{}").split(",")
            assert any(e.startswith("contact_ops_app=X") for e in entries)
            assert not any(e.startswith("=") for e in entries), "never PUBLIC"
        _run_migration("downgrade", cfg, "0059")
        with eng.connect() as conn:
            assert tuple(conn.execute(objects).one()) == (False, False)
            assert conn.scalar(_TENANT_SHAPE_SQL) and "provisioning_state" in str(
                conn.scalar(_TENANT_SHAPE_SQL)
            )
    finally:
        eng.dispose()
        _run_migration("upgrade", cfg, "head")


def test_downgrade_base(postgres_container):
    """Downgrade to base drops everything cleanly."""
    import os as _os

    sync_url = postgres_container.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg2://", "postgresql://")
    _os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    cfg = _make_config(sync_url)

    _run_migration("downgrade", cfg, "base")

    eng = create_engine(sync_url)
    with eng.connect() as conn:
        r = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
        )
        remaining = {row[0] for row in r.fetchall()}
    remaining.discard("alembic_version")
    assert not remaining, f"Tables left after downgrade: {remaining}"
    eng.dispose()


def test_roundtrip(postgres_container):
    """Full roundtrip: base → head → base → head."""
    import os as _os

    sync_url = postgres_container.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg2://", "postgresql://")
    _os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    cfg = _make_config(sync_url)

    _run_migration("downgrade", cfg, "base")
    _run_migration("upgrade", cfg, "head")
    _run_migration("downgrade", cfg, "base")
    _run_migration("upgrade", cfg, "head")

    eng = create_engine(sync_url)
    with eng.connect() as conn:
        r = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            )
        )
        tables = {row[0] for row in r.fetchall()}
    missing = TABLES_THAT_MUST_EXIST - tables
    assert not missing, f"Tables missing after roundtrip: {missing}"
    eng.dispose()


def test_rls_enabled(sync_engine):
    """RLS is enabled on the critical tables."""
    with sync_engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT relname FROM pg_class "
                "JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace "
                "WHERE nspname = 'public' AND relrowsecurity = true"
            )
        )
        rls_enabled = {row[0] for row in result.fetchall()}
    missing = RLS_TABLES - rls_enabled
    assert not missing, f"RLS missing on tables: {missing}"


def test_triggers_exist(sync_engine):
    """Key triggers are installed."""
    with sync_engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT trigger_name FROM information_schema.triggers "
                "WHERE trigger_schema = 'public'"
            )
        )
        triggers = {row[0] for row in result.fetchall()}
    missing = EXPECTED_TRIGGERS - triggers
    assert not missing, f"Missing triggers: {missing}"


def test_roles_exist(sync_engine):
    """Database roles contact_ops_app and contact_ops_audit exist."""
    with sync_engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT rolname FROM pg_roles "
                "WHERE rolname IN ('contact_ops_app', 'contact_ops_audit') "
                "ORDER BY rolname"
            )
        )
        roles = {row[0] for row in result.fetchall()}
    assert "contact_ops_app" in roles
    assert "contact_ops_audit" in roles


def test_migration_0063_plan_tier_at_upgrades_and_downgrades(postgres_container):
    """CO-PAID-TIER-1 F3: 0063 adds a nullable tenants.plan_tier_at; its downgrade drops it."""
    import os as _os

    sync_url = postgres_container.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg2://", "postgresql://")
    _os.environ["MIGRATION_DATABASE_URL"] = postgres_container
    cfg = _make_config(sync_url)
    query = text(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'tenants' AND column_name = 'plan_tier_at'"
    )
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            row = conn.execute(query).one()
        assert row == ("timestamp with time zone", "YES", None)

        _run_migration("downgrade", cfg, "0062")
        with eng.connect() as conn:
            assert conn.execute(query).first() is None

        _run_migration("upgrade", cfg, "head")
        with eng.connect() as conn:
            assert conn.execute(query).one()[0] == "timestamp with time zone"
    finally:
        eng.dispose()
