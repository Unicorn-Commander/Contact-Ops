"""import-job-reaper -- fail import jobs orphaned by a dead worker (CO-SILENT-P2).

``import_contacts`` runs as an in-process asyncio task. If the API process
dies mid-import the ``import_jobs`` row stays ``running`` forever: the status
endpoint lies and the user waits on a job no worker will ever finish. The
reaper marks jobs still ``running`` for longer than
``IMPORT_JOB_REAPER_MAX_AGE_HOURS`` (default 6h, generous by design) as
``failed`` with reason ``worker stopped``.

Runs at API startup (one pass over jobs orphaned by the previous process)
and from the existing Celery beat schedule (``runtime.make_celery_app``);
no new service.

PER-TENANT UNDER RLS (shape mirrored from ``inbox_snooze_flipper``): the
runtime role is NOBYPASSRLS, so the task enumerates tenants via the admin
DSN (``MIGRATION_DATABASE_URL``, enumeration ONLY) and reaps RLS-bound under
the app role per tenant.

Registered by ``contact_ops.agents.runtime`` as part of the beat schedule.
The task name is the standard ``contact_ops.agents.tasks.run_*`` prefix.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from celery import shared_task
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from contact_ops.core.config import Settings, get_settings
from contact_ops.core.database import bind_session_context
from contact_ops.importers.job_runner import reap_stale_import_jobs

logger = structlog.get_logger(__name__)


def _admin_async_url(settings: Settings) -> str | None:
    """The migration/admin DSN, normalised to the asyncpg driver.

    Enumerating ALL tenants is a cross-tenant read; the runtime role is
    NOBYPASSRLS so with no GUC bound it sees ZERO tenants. Mirrors
    ``inbox_snooze_flipper._admin_async_url``.
    """
    raw = settings.MIGRATION_DATABASE_URL
    if not raw:
        return None
    _scheme, _, rest = raw.partition("://")
    if not rest:
        return raw
    return f"postgresql+asyncpg://{rest}"


async def _enumerate_tenant_ids(settings: Settings) -> list[str]:
    """Return every tenant id, read via the admin (BYPASSRLS) DSN.

    Fails soft (empty list + warning) when no admin DSN is configured, so a
    tick that cannot enumerate reaps nothing rather than erroring the beat.
    """
    admin_url = _admin_async_url(settings)
    if not admin_url:
        logger.warning(
            "import_job_reaper_no_admin_dsn",
            reason="MIGRATION_DATABASE_URL unset; runtime role cannot enumerate "
            "tenants under RLS -- reaper no-ops",
        )
        return []
    engine = create_async_engine(admin_url)
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT id FROM tenants"))).all()
    finally:
        await engine.dispose()
    return [str(r[0]) for r in rows]


async def reap_all_tenants(settings: Settings | None = None) -> dict[str, int]:
    """Reap stale running import jobs across every tenant, RLS-bound.

    Each tenant's reap is its own committed unit; one tenant's failure logs
    and is skipped without aborting the pass. Returns ``{"reaped": <count>}``
    summed across tenants.
    """
    cfg = settings or get_settings()
    tenant_ids = await _enumerate_tenant_ids(cfg)
    if not tenant_ids:
        return {"reaped": 0}

    app_engine = create_async_engine(cfg.DATABASE_URL)
    session_maker = async_sessionmaker(
        bind=app_engine, class_=AsyncSession, expire_on_commit=False
    )

    reaped = 0
    try:
        for tenant_id in tenant_ids:
            try:
                async with session_maker() as session:
                    await bind_session_context(
                        session,
                        tenant_id,
                        "service:import-job-reaper",
                        cfg,
                    )
                    reaped += await reap_stale_import_jobs(
                        session,
                        max_age_hours=cfg.IMPORT_JOB_REAPER_MAX_AGE_HOURS,
                    )
                    await session.commit()
            except Exception:  # noqa: BLE001 -- one tenant must not abort the pass
                logger.exception("import_job_reaper_tenant_failed", tenant_id=tenant_id)
    finally:
        await app_engine.dispose()

    return {"reaped": reaped}


@shared_task(  # type: ignore[misc]
    name="contact_ops.agents.tasks.run_import_job_reaper",
    bind=True,
    acks_late=True,
)
def run_import_job_reaper(
    self: Any, agent_slug: str = "import-job-reaper"
) -> dict[str, int]:
    """Celery beat entry: fail import jobs still ``running`` past the age limit.

    Returns ``{"reaped": <count>}`` summed across tenants. Idempotent.
    """
    settings = get_settings()
    summary = asyncio.run(reap_all_tenants(settings))
    if summary["reaped"] > 0:
        logger.info("import_job_reaper.reaped", count=summary["reaped"])
    return summary


__all__ = ["reap_all_tenants", "run_import_job_reaper"]
