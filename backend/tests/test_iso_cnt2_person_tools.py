"""ISO-CNT-2: get_person / update_person / archive_person are tenant-fenced.

A caller with a real tenant-A context (ADMIN + person scopes, so RBAC is never
the reason for a refusal) targets a person owned by tenant B. Each tool must
answer PERSON_NOT_FOUND, and tenant B's person must be unchanged and not
archived afterwards.

The session connects as the superuser, so the only fence is ``load_person``'s
``canonical_owner_tenant_id != ctx.tenant_id`` gate; removing it turns every
assertion red (see REPORT.md).

Requires the testcontainers/CI Postgres (Docker); not runnable without it.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from contact_ops.mcp.errors import PERSON_NOT_FOUND, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import people
from contact_ops.models import MergeStatus, Person

from .test_person_names import person_name_setup  # noqa: F401

_SCOPES = "person:read person:write person:archive"


def _ctx(tenant_id: uuid.UUID, db) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="iso-cnt-2",
        actor_chain={"sub": "iso-cnt-2"},
        human_authority="iso-cnt-2",
        db=db,
        audit_db=db,
        request_id="iso-cnt-2",
        claims={"realm_access": {"roles": ["ADMIN"]}, "scope": _SCOPES},
    )


@pytest.mark.asyncio
async def test_person_reads_and_writes_reject_foreign_tenant(
    db_session, person_name_setup, monkeypatch  # noqa: F811
):
    s = person_name_setup
    monkeypatch.setattr(people, "emit_action_event", AsyncMock(return_value=None))

    person_b = await db_session.get(Person, s["person_b"])
    assert person_b is not None and person_b.canonical_owner_tenant_id == s["tenant_b"]
    before_name = person_b.display_name
    before_status = person_b.merge_status
    db_session.expunge_all()

    foreign = _ctx(s["tenant_a"], db_session)

    with pytest.raises(ToolError) as exc:
        await people.get_person(foreign, people.GetPersonInput(person_id=s["person_b"]))
    assert exc.value.code == PERSON_NOT_FOUND

    with pytest.raises(ToolError) as exc:
        await people.update_person(
            foreign,
            people.UpdatePersonInput(
                person_id=s["person_b"], etag="whatever", display_name="Hijacked"
            ),
        )
    assert exc.value.code == PERSON_NOT_FOUND

    with pytest.raises(ToolError) as exc:
        await people.archive_person(
            foreign, people.ArchivePersonInput(person_id=s["person_b"], reason="other")
        )
    assert exc.value.code == PERSON_NOT_FOUND

    # Tenant B's person is unchanged and not archived.
    db_session.expunge_all()
    after = await db_session.get(Person, s["person_b"])
    assert after is not None
    assert after.display_name == before_name
    assert after.merge_status == before_status
    assert after.merge_status != MergeStatus.archived


@pytest.mark.asyncio
async def test_person_owner_can_still_act(db_session, person_name_setup, monkeypatch):  # noqa: F811
    """Positive control: the owning tenant reads its own person fine."""
    s = person_name_setup
    monkeypatch.setattr(people, "emit_action_event", AsyncMock(return_value=None))
    out = await people.get_person(
        _ctx(s["tenant_b"], db_session), people.GetPersonInput(person_id=s["person_b"])
    )
    assert out.person_id == s["person_b"]
