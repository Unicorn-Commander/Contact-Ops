"""CO-SILENT-P2: the import-job reaper fails jobs stuck in "running".

An import_contacts job runs as an in-process task; if the process dies
mid-import the row stays "running" forever. The reaper fails jobs still
"running" past the age limit with reason "worker stopped" and leaves
recent running jobs (and every other status) untouched.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.core.config import get_settings
from contact_ops.importers.job_runner import reap_stale_import_jobs

_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000042")


@pytest.fixture
async def tenant(db_session: AsyncSession) -> uuid.UUID:
    await db_session.execute(
        sa.text(
            """
            INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                hipaa_mode, qdrant_namespace, garage_bucket_prefix)
            VALUES (:id, 'reaper-org', 'brand', 'Reaper Tenant',
                :owner, false, 'reaper-ns', 'reaper-bkt')
            """
        ),
        {"id": _TENANT_ID, "owner": _TENANT_ID},
    )
    return _TENANT_ID


async def _insert_job(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    status: str,
    age: timedelta,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    await db.execute(
        sa.text(
            """
            INSERT INTO import_jobs (id, tenant_id, source, source_uri, status,
                progress, stats, error_log, started_at)
            VALUES (:id, :tenant_id, 'vcard', 'file://fixture.vcf', :status,
                0.5, '{"created": 0, "merged": 0, "candidates": 0, "errors": 0}',
                '[]', now() - CAST(:age AS interval))
            """
        ),
        {
            "id": job_id,
            "tenant_id": tenant_id,
            "status": status,
            "age": age,
        },
    )
    return job_id


async def _row(db: AsyncSession, job_id: uuid.UUID) -> dict:
    row = (
        await db.execute(
            sa.text(
                "SELECT status, error_log, completed_at IS NOT NULL AS done "
                "FROM import_jobs WHERE id = :id"
            ),
            {"id": job_id},
        )
    ).mappings().one()
    return dict(row)


async def test_old_running_job_is_failed_with_worker_stopped(
    db_session: AsyncSession, tenant: uuid.UUID
) -> None:
    stale = await _insert_job(
        db_session, tenant, status="running", age=timedelta(hours=7)
    )

    reaped = await reap_stale_import_jobs(db_session, max_age_hours=6.0)
    assert reaped == 1

    row = await _row(db_session, stale)
    assert row["status"] == "failed"
    assert "worker stopped" in row["error_log"]
    assert row["done"] is True


async def test_recent_running_job_is_untouched(
    db_session: AsyncSession, tenant: uuid.UUID
) -> None:
    fresh = await _insert_job(
        db_session, tenant, status="running", age=timedelta(minutes=1)
    )
    queued = await _insert_job(
        db_session, tenant, status="queued", age=timedelta(hours=7)
    )

    reaped = await reap_stale_import_jobs(db_session, max_age_hours=6.0)
    assert reaped == 0

    assert (await _row(db_session, fresh))["status"] == "running"
    assert (await _row(db_session, queued))["status"] == "queued"


def test_default_max_age_is_six_hours() -> None:
    assert get_settings().IMPORT_JOB_REAPER_MAX_AGE_HOURS == 6.0
