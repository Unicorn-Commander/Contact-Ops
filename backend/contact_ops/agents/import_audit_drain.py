"""Retry durable import audit writes on the existing Celery beat runtime."""

from __future__ import annotations

import asyncio
import uuid

import structlog
from celery import shared_task
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from contact_ops.agents.import_job_reaper import _enumerate_tenant_ids
from contact_ops.core.config import Settings, get_settings
from contact_ops.importers.audit_outbox import drain_audit_outbox

logger = structlog.get_logger(__name__)


async def drain_all_tenants(settings: Settings | None = None) -> dict[str, int]:
    cfg = settings or get_settings()
    app_engine = create_async_engine(cfg.DATABASE_URL)
    audit_engine = create_async_engine(cfg.AUDIT_DATABASE_URL or cfg.DATABASE_URL)
    delivered = 0
    try:
        for tenant in await _enumerate_tenant_ids(cfg):
            try:
                async with AsyncSession(app_engine) as db, AsyncSession(audit_engine) as audit:
                    delivered += await drain_audit_outbox(db, audit, uuid.UUID(tenant))
            except Exception:  # noqa: BLE001 - retry next tick without losing the outbox.
                logger.critical("import_audit_retry_failed", tenant_id=tenant, exc_info=True)
    finally:
        await app_engine.dispose()
        await audit_engine.dispose()
    return {"delivered": delivered}


@shared_task(name="contact_ops.agents.tasks.run_import_audit_drain", acks_late=True)
def run_import_audit_drain() -> dict[str, int]:
    return asyncio.run(drain_all_tenants())
