"""Durable import audit delivery through the existing tenant-scoped outbox.

The app transaction stores the exact audit row before committing a contact.
Delivery commits the audit store before deleting the outbox row. Replaying an
already committed event is harmless, including after a lost commit response.
"""

from __future__ import annotations

import json
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.agents.outbox import EventOutbox
from contact_ops.core.database import bind_session_context

CHANNEL = "import.audit"


async def stage_audit_event(
    db: AsyncSession, audit: AsyncSession, tenant_id: uuid.UUID, event_id: uuid.UUID
) -> None:
    # PostgreSQL encodes UUIDs, timestamps, enums and bytea losslessly as JSON.
    payload = await audit.scalar(
        text("SELECT to_jsonb(a) FROM action_event a WHERE event_id=:id"), {"id": event_id}
    )
    await EventOutbox(engine=db.bind).publish(
        db=db, channel=CHANNEL, tenant_id=tenant_id, payload=payload
    )


async def drain_audit_outbox(
    db: AsyncSession, audit: AsyncSession, tenant_id: uuid.UUID, *, limit: int = 100
) -> int:
    """Deliver one tenant batch; owns both sessions' commits and rollbacks.

    Call with dedicated sessions, never inside a caller's savepoint. Failure
    leaves the outbox pending. Row locks serialize competing drains until the
    audit commit and app acknowledgement have both completed.
    """
    try:
        await bind_session_context(db, str(tenant_id), "service:import-audit")
        await bind_session_context(audit, str(tenant_id), "service:import-audit")
        rows = (
            (
                await db.execute(
                    text(
                        "SELECT id, payload FROM event_outbox "
                        "WHERE channel=:channel AND tenant_id=:tenant "
                        "ORDER BY id LIMIT :limit FOR UPDATE SKIP LOCKED"
                    ),
                    {"channel": CHANNEL, "tenant": tenant_id, "limit": limit},
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            await audit.execute(
                text(
                    "INSERT INTO action_event "
                    "SELECT (jsonb_populate_record(NULL::action_event, CAST(:payload AS jsonb))).* "
                    "ON CONFLICT (event_id) DO NOTHING"
                ),
                {"payload": json.dumps(row["payload"])},
            )
        await audit.commit()
        for row in rows:
            await db.execute(text("DELETE FROM event_outbox WHERE id=:id"), {"id": row["id"]})
        await db.commit()
        return len(rows)
    except Exception:
        await db.rollback()
        await audit.rollback()
        raise
