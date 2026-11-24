"""DB-backed tests for the plan-tier lifecycle (Postgres testcontainer).

Covers the writes the pure ``test_billing_plan_tier_map.py`` cannot:
  * an operator moving a tenant free -> pro writes ``tenants.plan_tier`` AND an
    append-only ``action_event`` (the money audit trail);
  * a Lago-webhook-sourced change flips ``plan_tier`` and records source in the
    audit event's actor/evidence;
  * termination drops a paid tenant back to free;
  * an idempotent no-op (already on the tier) writes nothing.

All writes go through :func:`set_tenant_plan_tier` with the superuser
``db_session`` injected (the real admin/BYPASSRLS analogue) so the actual UPDATE
+ audit INSERT run against the migrated schema.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from contact_ops.billing.catalog import tier_for_lago_plan_code
from contact_ops.billing.plan_admin import (
    PlanTierError,
    set_tenant_plan_tier,
)


async def _insert_tenant(session: AsyncSession, tenant_id: uuid.UUID, tier: str = "free") -> None:
    await session.execute(
        text(
            """
            INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                qdrant_namespace, garage_bucket_prefix, plan_tier)
            VALUES (:id, :slug, 'brand', 'Plan Test', :owner,
                :ns, :bkt, :tier)
            """
        ),
        {
            "id": tenant_id,
            "slug": f"plan-{tenant_id.hex[:12]}",
            "owner": tenant_id,
            "ns": f"ns-{tenant_id.hex[:8]}",
            "bkt": f"bkt-{tenant_id.hex[:8]}",
            "tier": tier,
        },
    )


async def _plan_tier(session: AsyncSession, tenant_id: uuid.UUID) -> str:
    return await session.scalar(
        text("SELECT plan_tier FROM tenants WHERE id = :id"), {"id": tenant_id}
    )


async def _plan_events(session: AsyncSession, tenant_id: uuid.UUID) -> list[dict]:
    rows = await session.execute(
        text(
            """
            SELECT event_type, actor_type::text AS actor_type, actor, payload,
                   evidence, status::text AS status
            FROM action_event
            WHERE tenant_id = :id AND event_type = 'tenant.plan_tier_change'
            ORDER BY proposed_at ASC, event_id ASC
            """
        ),
        {"id": tenant_id},
    )
    return [dict(r) for r in rows.mappings().all()]


@pytest.mark.asyncio
async def test_operator_moves_free_to_pro_is_audited(db_session: AsyncSession):
    tid = uuid.UUID("00000000-0000-0000-0000-0000000a0001")
    await _insert_tenant(db_session, tid, tier="free")

    change = await set_tenant_plan_tier(
        tenant_id=tid,
        new_tier="pro",
        settings=None,  # unused: session injected
        actor="operator:aaron",
        reason="manual upgrade",
        source="operator_cli",
        session=db_session,
    )

    assert change.changed is True
    assert change.before == "free"
    assert change.after == "pro"
    assert change.event_id is not None
    assert await _plan_tier(db_session, tid) == "pro"

    events = await _plan_events(db_session, tid)
    assert len(events) == 1
    ev = events[0]
    assert ev["status"] == "applied"
    assert ev["actor_type"] == "human"
    assert ev["actor"]["source"] == "operator_cli"
    assert ev["payload"]["before"]["plan_tier"] == "free"
    assert ev["payload"]["after"]["plan_tier"] == "pro"
    assert ev["evidence"]["reason"] == "manual upgrade"


@pytest.mark.asyncio
async def test_lago_webhook_activation_flips_plan_tier(db_session: AsyncSession):
    tid = uuid.UUID("00000000-0000-0000-0000-0000000a0002")
    await _insert_tenant(db_session, tid, tier="free")

    # Resolve the tier exactly as the webhook does.
    tier = tier_for_lago_plan_code("professional")
    assert tier == "pro"

    change = await set_tenant_plan_tier(
        tenant_id=tid,
        new_tier=tier,
        settings=None,
        actor="lago_webhook",
        reason="lago subscription.created plan_code=professional",
        source="lago_webhook",
        session=db_session,
    )

    assert change.changed is True
    assert await _plan_tier(db_session, tid) == "pro"
    events = await _plan_events(db_session, tid)
    assert len(events) == 1
    # A payment event is an external system in the audit trail.
    assert events[0]["actor_type"] == "external_system"
    assert events[0]["evidence"]["source"] == "lago_webhook"


@pytest.mark.asyncio
async def test_lago_termination_downgrades_to_free(db_session: AsyncSession):
    tid = uuid.UUID("00000000-0000-0000-0000-0000000a0003")
    await _insert_tenant(db_session, tid, tier="pro")

    change = await set_tenant_plan_tier(
        tenant_id=tid,
        new_tier="free",  # termination target
        settings=None,
        actor="lago_webhook",
        reason="lago subscription.terminated plan_code=professional",
        source="lago_webhook",
        session=db_session,
    )

    assert change.before == "pro"
    assert change.after == "free"
    assert await _plan_tier(db_session, tid) == "free"


@pytest.mark.asyncio
async def test_setting_same_tier_is_noop_with_no_event(db_session: AsyncSession):
    tid = uuid.UUID("00000000-0000-0000-0000-0000000a0004")
    await _insert_tenant(db_session, tid, tier="pro")

    change = await set_tenant_plan_tier(
        tenant_id=tid,
        new_tier="pro",
        settings=None,
        actor="operator:aaron",
        reason="noop",
        source="operator_cli",
        session=db_session,
    )

    assert change.changed is False
    assert change.event_id is None
    assert await _plan_tier(db_session, tid) == "pro"
    assert await _plan_events(db_session, tid) == []


@pytest.mark.asyncio
async def test_unknown_tenant_raises(db_session: AsyncSession):
    with pytest.raises(PlanTierError):
        await set_tenant_plan_tier(
            tenant_id=uuid.UUID("00000000-0000-0000-0000-0000000affff"),
            new_tier="pro",
            settings=None,
            actor="operator:aaron",
            reason="x",
            source="operator_cli",
            session=db_session,
        )


@pytest.mark.asyncio
async def test_invalid_tier_rejected_before_db(db_session: AsyncSession):
    tid = uuid.UUID("00000000-0000-0000-0000-0000000a0006")
    await _insert_tenant(db_session, tid, tier="free")
    with pytest.raises(PlanTierError):
        await set_tenant_plan_tier(
            tenant_id=tid,
            new_tier="platinum",  # not a valid tier
            settings=None,
            actor="operator:aaron",
            reason="x",
            source="operator_cli",
            session=db_session,
        )
    # Unchanged.
    assert await _plan_tier(db_session, tid) == "free"


@pytest.mark.asyncio
async def test_audit_chain_links_to_prior_event(db_session: AsyncSession):
    """Two consecutive changes hash-chain: the 2nd event's prev == 1st's hash."""
    tid = uuid.UUID("00000000-0000-0000-0000-0000000a0007")
    await _insert_tenant(db_session, tid, tier="free")

    await set_tenant_plan_tier(
        tenant_id=tid, new_tier="pro", settings=None, actor="op",
        reason="up", source="operator_cli", session=db_session,
    )
    await set_tenant_plan_tier(
        tenant_id=tid, new_tier="enterprise", settings=None, actor="op",
        reason="up2", source="operator_cli", session=db_session,
    )

    rows = await db_session.execute(
        text(
            """
            SELECT content_hash, prev_event_hash
            FROM action_event
            WHERE tenant_id = :id AND event_type = 'tenant.plan_tier_change'
            ORDER BY proposed_at ASC, event_id ASC
            """
        ),
        {"id": tid},
    )
    events = rows.mappings().all()
    assert len(events) == 2
    assert events[1]["prev_event_hash"] == events[0]["content_hash"]


# --- Lago webhook dedupe: real INSERT ... ON CONFLICT (CNT57-R2-1/R2-4/R2-5) ---


async def _dedupe_row_count(session: AsyncSession) -> int:
    return (
        await session.scalar(text("SELECT count(*) FROM lago_webhook_events"))
        or 0
    )


async def _dedupe_first_seen(
    session: AsyncSession, event_key: str
) -> datetime | None:
    return await session.scalar(
        text("SELECT first_seen FROM lago_webhook_events WHERE event_key = :k"),
        {"k": event_key},
    )


@pytest.mark.asyncio
async def test_dedupe_first_insert_succeeds(db_session: AsyncSession):
    """CNT57-R2-5: the real INSERT ... ON CONFLICT path inserts a new key.

    No explicit commit: the ``db_session`` fixture rolls back at the end, so
    the table is clean for the next test.
    """
    from contact_ops.api.webhooks import _claim_lago_event

    # Clean slate (previous test's rollback may not have flushed).
    await db_session.execute(text("DELETE FROM lago_webhook_events"))
    key = "a" * 64
    assert await _claim_lago_event(db_session, key) is True
    assert await _dedupe_row_count(db_session) == 1
    assert await _dedupe_first_seen(db_session, key) is not None


@pytest.mark.asyncio
async def test_dedupe_duplicate_is_rejected(db_session: AsyncSession):
    """CNT57-R2-5: a second insert of the same key within 24h is a no-op."""
    from contact_ops.api.webhooks import _claim_lago_event

    await db_session.execute(text("DELETE FROM lago_webhook_events"))
    key = "b" * 64
    assert await _claim_lago_event(db_session, key) is True
    # Second delivery of the same event: duplicate.
    assert await _claim_lago_event(db_session, key) is False
    assert await _dedupe_row_count(db_session) == 1


@pytest.mark.asyncio
async def test_dedupe_stale_key_is_refreshed(db_session: AsyncSession):
    """CNT57-R2-4: a key older than 24h is treated as new (refreshed)."""
    from datetime import datetime, timezone

    from contact_ops.api.webhooks import _claim_lago_event

    await db_session.execute(text("DELETE FROM lago_webhook_events"))
    key = "c" * 64
    assert await _claim_lago_event(db_session, key) is True

    # Age the row past the 24h TTL.
    await db_session.execute(
        text(
            "UPDATE lago_webhook_events SET first_seen = now() - interval '25 hours' "
            "WHERE event_key = :k"
        ),
        {"k": key},
    )

    # Re-claim: the stale row should be refreshed (treated as new).
    assert await _claim_lago_event(db_session, key) is True
    # first_seen should now be recent (not 25h old).
    first_seen = await _dedupe_first_seen(db_session, key)
    assert first_seen is not None
    assert (datetime.now(timezone.utc) - first_seen).total_seconds() < 60


async def _age_rows(session: AsyncSession, n: int, prefix: str) -> None:
    await session.execute(
        text(
            "INSERT INTO lago_webhook_events (event_key, first_seen) "
            "SELECT :p || lpad(g::text, 64 - length(:p), '0'), "
            "now() - interval '8 days' - make_interval(secs => g) "
            "FROM generate_series(1, :n) g"
        ),
        {"p": prefix, "n": n},
    )


@pytest.mark.asyncio
async def test_dedupe_claim_does_not_prune(db_session: AsyncSession):
    """CNT57-R5-5: the claim is one INSERT; it never deletes expired rows."""
    from contact_ops.api.webhooks import _claim_lago_event

    await db_session.execute(text("DELETE FROM lago_webhook_events"))
    await _age_rows(db_session, 3, "f")
    assert await _claim_lago_event(db_session, "e" * 64) is True
    assert await _dedupe_row_count(db_session) == 4


@pytest.mark.asyncio
async def test_dedupe_prune_removes_only_rows_older_than_7d(db_session: AsyncSession):
    """CNT57-R2-4 / R5-5: expired rows go, recent rows stay."""
    from contact_ops.api.webhooks import _claim_lago_event, _prune_lago_events

    await db_session.execute(text("DELETE FROM lago_webhook_events"))
    await _age_rows(db_session, 1, "d")
    new_key = "e" * 64
    assert await _claim_lago_event(db_session, new_key) is True

    assert await _prune_lago_events(db_session) == 1
    assert await _dedupe_row_count(db_session) == 1
    assert await _dedupe_first_seen(db_session, new_key) is not None


@pytest.mark.asyncio
async def test_dedupe_prune_is_capped_oldest_first(db_session: AsyncSession):
    """CNT57-R5-5: one prune deletes at most the cap, oldest rows first."""
    from contact_ops.api.webhooks import _LAGO_DEDUPE_PRUNE_LIMIT, _prune_lago_events

    await db_session.execute(text("DELETE FROM lago_webhook_events"))
    backlog = _LAGO_DEDUPE_PRUNE_LIMIT + 50
    await _age_rows(db_session, backlog, "a")

    assert await _prune_lago_events(db_session) == _LAGO_DEDUPE_PRUNE_LIMIT
    assert await _dedupe_row_count(db_session) == 50
    # generate_series g = 1 is the newest aged row (smallest extra offset), so
    # the survivors are g = 1..50: the oldest rows were removed first.
    youngest = await db_session.scalar(
        text("SELECT max(first_seen) FROM lago_webhook_events")
    )
    oldest_left = await db_session.scalar(
        text("SELECT min(first_seen) FROM lago_webhook_events")
    )
    assert youngest is not None and oldest_left is not None
    assert (youngest - oldest_left).total_seconds() == pytest.approx(49, abs=1)

    assert await _prune_lago_events(db_session) == 50
    assert await _dedupe_row_count(db_session) == 0


# --- Migration 0062 upgrade/downgrade (CNT57-R2-5) ---------------------------


@pytest.mark.asyncio
async def test_migration_0062_upgrade_creates_table_with_first_seen(db_session: AsyncSession):
    """CNT57-R2-5: migration 0062 creates lago_webhook_events with first_seen.

    The full chain is already applied by the ``db_session`` fixture, so this
    test verifies the resulting schema: the table exists, has a ``first_seen``
    column, and the index for the prune is present.
    """
    cols = (
        await db_session.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'lago_webhook_events' "
                "ORDER BY ordinal_position"
            )
        )
    ).scalars().all()
    assert "event_key" in cols
    assert "first_seen" in cols

    idx = (
        await db_session.execute(
            text(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'lago_webhook_events'"
            )
        )
    ).scalars().all()
    assert "lago_webhook_events_pkey" in idx
    assert "lago_webhook_events_first_seen_idx" in idx


@pytest.mark.asyncio
async def test_migration_0062_runtime_role_has_no_privilege(db_session: AsyncSession):
    """CNT57-R5-2: only the admin role touches lago_webhook_events.

    The claim (INSERT ... ON CONFLICT DO UPDATE) and the prune (DELETE) run on
    the admin engine, so contact_ops_app holds no privilege at all, including
    the ones 0017's default privileges would otherwise grant.
    """
    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        held = (
            await db_session.execute(
                text(
                    "SELECT has_table_privilege('contact_ops_app', "
                    "'lago_webhook_events', :p)"
                ),
                {"p": priv},
            )
        ).scalar()
        assert held is False, priv
