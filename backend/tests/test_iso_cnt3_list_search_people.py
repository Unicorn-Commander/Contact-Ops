"""ISO-CNT-3: list_people / search_people never leak a foreign tenant's person.

A person seeded in tenant B (with an email, so a narrowing list filter matches
it) must never appear when tenant A lists or searches, including a search for
that person's exact display name.

The session connects as the superuser, so the only fence is the
``Person.canonical_owner_tenant_id == ctx.tenant_id`` predicate in
``_apply_list_filters``; removing it turns both assertions red (see REPORT.md).

Requires the testcontainers/CI Postgres (Docker); not runnable without it.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import emails, people

from .test_person_names import person_name_setup  # noqa: F401

_SCOPES = "person:read person:write email:write"


def _ctx(tenant_id: uuid.UUID, db) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="iso-cnt-3",
        actor_chain={"sub": "iso-cnt-3"},
        human_authority="iso-cnt-3",
        db=db,
        audit_db=db,
        request_id="iso-cnt-3",
        claims={"realm_access": {"roles": ["ADMIN"]}, "scope": _SCOPES},
    )


@pytest.mark.asyncio
async def test_foreign_person_absent_from_list_and_search(
    db_session, person_name_setup, monkeypatch  # noqa: F811
):
    s = person_name_setup
    monkeypatch.setattr(emails, "emit_action_event", AsyncMock(return_value=None))
    monkeypatch.setattr(people, "emit_action_event", AsyncMock(return_value=None))

    # Seed an email on tenant B's person, as tenant B, so a has_email list
    # filter and an exact-name search would both match it if tenancy leaked.
    await emails.add_email(
        _ctx(s["tenant_b"], db_session),
        emails.AddEmailInput(person_id=s["person_b"], address="REMOVED"),
    )
    await db_session.flush()

    foreign = _ctx(s["tenant_a"], db_session)

    listed = await people.list_people(foreign, people.ListPeopleInput(has_email=True, limit=100))
    assert s["person_b"] not in {item.person_id for item in listed.items}

    searched = await people.search_people(
        foreign, people.SearchPeopleInput(query="Person B", limit=100)
    )
    assert s["person_b"] not in {item.person_id for item in searched.items}


@pytest.mark.asyncio
async def test_owning_tenant_sees_its_person(
    db_session, person_name_setup, monkeypatch  # noqa: F811
):
    """Positive control: tenant B lists/searches its own person, so the empty
    tenant-A results above are about tenancy, not a broken reader."""
    s = person_name_setup
    monkeypatch.setattr(emails, "emit_action_event", AsyncMock(return_value=None))
    monkeypatch.setattr(people, "emit_action_event", AsyncMock(return_value=None))
    await emails.add_email(
        _ctx(s["tenant_b"], db_session),
        emails.AddEmailInput(person_id=s["person_b"], address="REMOVED"),
    )
    await db_session.flush()
    owner = _ctx(s["tenant_b"], db_session)
    listed = await people.list_people(owner, people.ListPeopleInput(has_email=True, limit=100))
    assert s["person_b"] in {item.person_id for item in listed.items}
    searched = await people.search_people(
        owner, people.SearchPeopleInput(query="Person B", limit=100)
    )
    assert s["person_b"] in {item.person_id for item in searched.items}
