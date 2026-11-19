"""Org-tenant membership writes driven by Ops-Center provisioning (contract D).

One function, :func:`admit_member`, makes a person an ACTIVE member of one org
tenant with a role, for the provisioning POST (the owner) and for sign-in
admission. The rules (GATE-327 A, #46's authority_at watermark, migration
0057):

  * no row: a new ACTIVE row with the role, ``authority_at = at``;
  * an ACTIVE row: its role is changed only when ``at`` is STRICTLY later than
    ``authority_at`` (NULL: any dated write may act), and the change stamps
    ``authority_at = at``. A demotion that would leave the tenant without an
    active admin is skipped;
  * a ``suspended`` or ``revoked`` row is a Contact-Ops admin's decision and is
    never lifted here;
  * a row the org-claim check ended (``ended_claim``) or Ops-Center's member
    removal ended (``removed``, migration 0059) is re-activated only when
    ``at`` is later than its ``authority_at`` (or, for a row ended before 0057,
    its ``claim_ended_at``), so an answer read before the end cannot undo it.

Every write and its ``action_event`` share the caller's transaction; the
caller commits both or rolls both back. The session must already be bound to
THIS tenant (``app.tenant_id``) and the person (``app.uc_uid``): RLS then
refuses any write to another tenant's rows.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import text

# The Ops-Center actor recorded on provisioning-driven membership events.
OPS_CENTER_ACTOR: dict[str, Any] = {"sub": "ops-center"}

Change = Literal["added", "reactivated", "role_changed"]


async def insert_membership_event(
    db: Any,
    *,
    tenant_id: str,
    uc_uid: str,
    event_type: str,
    payload: dict[str, Any],
    actor: dict[str, Any],
    actor_type: str,
    source: str,
) -> None:
    """Insert one membership ``action_event`` on ``db`` (never commits).

    Same shape as the org-claim check's events: aggregate is the tenant,
    ``human_authority`` is the person whose membership changed.
    """
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    try:
        human_authority: str | None = str(uuid.UUID(uc_uid))
    except ValueError:
        human_authority = None
    await db.execute(
        text(
            """
            INSERT INTO action_event (
                event_type, event_version,
                tenant_id, aggregate_type, aggregate_id,
                payload, actor, actor_type,
                human_authority,
                evidence, status,
                content_hash
            ) VALUES (
                :event_type, 1,
                CAST(:tenant_id AS uuid), 'tenant'::entity_kind,
                CAST(:tenant_id AS uuid),
                CAST(:payload AS jsonb), CAST(:actor AS jsonb),
                CAST(:actor_type AS actor_type),
                CAST(:human_authority AS uuid),
                CAST(:evidence AS jsonb), 'applied'::event_status,
                :content_hash
            )
            """
        ),
        {
            "event_type": event_type,
            "tenant_id": tenant_id,
            "payload": payload_json,
            "actor": json.dumps(actor, sort_keys=True, separators=(",", ":")),
            "actor_type": actor_type,
            "human_authority": human_authority,
            "evidence": json.dumps({"source": source}, sort_keys=True, separators=(",", ":")),
            "content_hash": hashlib.sha256(payload_json.encode("utf-8")).digest(),
        },
    )


async def _would_remove_last_admin(db: Any, *, tenant_id: str, uc_uid: str) -> bool:
    """True when ``uc_uid`` is the tenant's only ACTIVE admin.

    Locks the tenant's active admin rows first, so two concurrent demotions
    serialize on the count instead of both seeing two admins.
    """
    others = (
        await db.execute(
            text(
                """
                SELECT count(*) FROM (
                    SELECT 1 FROM user_tenant_membership
                    WHERE tenant_id = CAST(:t AS uuid) AND role = 'admin'
                      AND status = 'active' AND user_uc_uid <> :u
                    FOR UPDATE
                ) admins
                """
            ),
            {"t": tenant_id, "u": uc_uid},
        )
    ).scalar_one()
    return int(others) == 0


async def admit_member(
    db: Any,
    *,
    tenant_id: str,
    uc_uid: str,
    role: str,
    at: datetime,
    added_by: str,
    actor: dict[str, Any],
    actor_type: str,
    source: str,
    evidence: dict[str, Any] | None = None,
) -> Change | None:
    """Create or refresh ``uc_uid``'s ACTIVE membership of ``tenant_id``.

    Returns what changed, or None when nothing was written (see the module
    docstring for the rules). ``at`` dates this authority.
    """
    role = "admin" if role == "admin" else "member"
    row = (
        await db.execute(
            text(
                """
                SELECT status, role, authority_at, claim_ended_at
                FROM user_tenant_membership
                WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)
                FOR UPDATE
                """
            ),
            {"u": uc_uid, "t": tenant_id},
        )
    ).first()

    change: Change | None = None
    previous: dict[str, Any] = {}
    if row is None:
        has_default = bool(
            (
                await db.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM user_tenant_membership "
                        "WHERE user_uc_uid = :u AND status = 'active' AND is_default)"
                    ),
                    {"u": uc_uid},
                )
            ).scalar()
        )
        inserted = (
            await db.execute(
                text(
                    """
                    INSERT INTO user_tenant_membership (
                        user_uc_uid, tenant_id, role, status, is_default,
                        consent_basis, added_by, authority_at
                    ) VALUES (
                        :u, CAST(:t AS uuid), :role, 'active', :is_default,
                        'self_provided', :added_by, :at
                    )
                    ON CONFLICT (user_uc_uid, tenant_id) DO NOTHING
                    RETURNING 1
                    """
                ),
                {
                    "u": uc_uid,
                    "t": tenant_id,
                    "role": role,
                    "is_default": not has_default,
                    "added_by": added_by,
                    "at": at,
                },
            )
        ).first()
        if inserted is not None:
            change = "added"
    else:
        status, current_role, authority_at, ended_at = row[0], row[1], row[2], row[3]
        previous = {"previous_status": status, "previous_role": current_role}
        if status == "active":
            newer = authority_at is None or at > authority_at
            if current_role != role and newer:
                demoting = current_role == "admin"
                if not (
                    demoting
                    and await _would_remove_last_admin(db, tenant_id=tenant_id, uc_uid=uc_uid)
                ):
                    await db.execute(
                        text(
                            """
                            UPDATE user_tenant_membership
                            SET role = :role, authority_at = :at, updated_at = now()
                            WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)
                            """
                        ),
                        {"u": uc_uid, "t": tenant_id, "role": role, "at": at},
                    )
                    change = "role_changed"
        elif status in ("ended_claim", "removed"):
            # No known end time is no proof the answer is newer: refuse.
            watermark = authority_at if authority_at is not None else ended_at
            if watermark is not None and at > watermark:
                await db.execute(
                    text(
                        """
                        UPDATE user_tenant_membership
                        SET status = 'active', role = :role, authority_at = :at,
                            updated_at = now()
                        WHERE user_uc_uid = :u AND tenant_id = CAST(:t AS uuid)
                        """
                    ),
                    {"u": uc_uid, "t": tenant_id, "role": role, "at": at},
                )
                change = "reactivated"
        # suspended / revoked: a Contact-Ops admin's decision stands.

    if change is not None:
        await insert_membership_event(
            db,
            tenant_id=tenant_id,
            uc_uid=uc_uid,
            event_type=f"tenant.membership_{change}",
            payload={
                "user_uc_uid": uc_uid,
                "status": "active",
                "role": role,
                "authority_at": at.isoformat(),
                **previous,
                **(evidence or {}),
            },
            actor=actor,
            actor_type=actor_type,
            source=source,
        )
    return change
