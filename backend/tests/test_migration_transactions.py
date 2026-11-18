"""Each Alembic revision runs in its own transaction.

Current Postgres 16 minors (seen on 16.16) refuse a PL/pgSQL trigger that saw
a table's old row type earlier in the SAME transaction ("using outdated tuple descriptor when
deforming row type"). With the whole chain in one transaction, ``touch_updated``
fires on ``tenants`` in an early revision, a later revision adds a column to
``tenants`` (0041), and that revision's own UPDATE then fails, so a fresh
database never reaches head. One transaction per revision closes the window.

Offline (``--sql``) mode renders the transaction boundaries, so this needs no
database: one BEGIN/COMMIT pair per revision in the range.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

from alembic import command
from alembic.config import Config

_FAKE_URL = "${CONTACT_OPS_DATABASE_URL}"


def _offline_sql(revision_range: str, monkeypatch) -> str:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("MIGRATION_DATABASE_URL", _FAKE_URL)
    alemsrc = Path(__file__).resolve().parent.parent / "alembic"
    buf = io.StringIO()
    cfg = Config(str(alemsrc.parent / "alembic.ini"), output_buffer=buf)
    cfg.set_main_option("script_location", str(alemsrc))
    command.upgrade(cfg, revision_range, sql=True)
    return buf.getvalue()


def _count(statement: str, sql: str) -> int:
    return len(re.findall(rf"^{statement};\s*$", sql, flags=re.MULTILINE))


def test_each_revision_commits_on_its_own(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sql = _offline_sql("0038:0041", monkeypatch)
    # 0039, 0040, 0041: three revisions, three transactions.
    assert _count("BEGIN", sql) == 3
    assert _count("COMMIT", sql) == 3


def test_the_column_add_and_its_backfill_commit_together(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """0041's ALTER and its UPDATE stay in ONE transaction (no half-applied revision)."""
    sql = _offline_sql("0040:0041", monkeypatch)
    alter = sql.index("ADD COLUMN plan_tier")
    update = sql.index("UPDATE tenants SET plan_tier = 'enterprise'")
    assert sql.rfind("BEGIN;", 0, alter) == sql.rfind("BEGIN;", 0, update)
    assert sql.find("COMMIT;", alter) == sql.find("COMMIT;", update)
