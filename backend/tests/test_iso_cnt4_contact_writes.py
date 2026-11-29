"""ISO-CNT-4: contact-child writes are fenced to the person's owning tenant.

Following the pattern of ``test_contact_writes_rls.py`` (real MCPContext, audit
transport mocked, expect ToolError, re-read the target), but pointed at the
application gate: a caller with a real tenant-A context tries to add a child
(email / phone / address / employment) to, or update a child of, a person owned
by tenant B. Every call must answer PERSON_NOT_FOUND and write nothing.

The session connects as the superuser, so the only fence is ``load_person``
(used directly by the add tools and via ``_load_email`` / ``_load_phone`` /
``_load_address`` / ``_load_employment`` by the update tools); removing that gate
turns every assertion red (see REPORT.md).

Requires the testcontainers/CI Postgres (Docker); not runnable without it.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from contact_ops.mcp.errors import PERSON_NOT_FOUND, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import addresses, emails, employment, orgs, phones
from contact_ops.models import Email, Organization, PersonOrgRole, Phone, PostalAddress

from .test_person_names import person_name_setup  # noqa: F811

_SCOPES = "person:write email:write phone:write address:write org:write"
_CHILD_MODEL = {
    "email": Email,
    "phone": Phone,
    "address": PostalAddress,
    "employment": PersonOrgRole,
}


def _ctx(tenant_id: uuid.UUID, db) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="iso-cnt-4",
        actor_chain={"sub": "iso-cnt-4"},
        human_authority="iso-cnt-4",
        db=db,
        audit_db=db,
        request_id="iso-cnt-4",
        claims={"realm_access": {"roles": ["ADMIN"]}, "scope": _SCOPES},
    )


async def _count_children(db, kind: str, person_id: uuid.UUID) -> int:
    model = _CHILD_MODEL[kind]
    return int(
        await db.scalar(select(func.count()).select_from(model).where(model.person_id == person_id))
        or 0
    )


async def _add_input(kind: str, person_id: uuid.UUID, org_id: uuid.UUID):
    if kind == "email":
        return emails.AddEmailInput(person_id=person_id, address=f"add-{uuid.uuid4()}@example.com")
    if kind == "phone":
        return phones.AddPhoneInput(person_id=person_id, e164="+14155550100")
    if kind == "address":
        return addresses.AddAddressInput(
            subject_kind="person", subject_id=person_id, street_address="1 Nowhere Ln"
        )
    return employment.SetEmploymentInput(person_id=person_id, org_id=org_id, role_type="employee")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["email", "phone", "address", "employment"])
async def test_add_child_to_foreign_person_fails(kind, db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    for module in (emails, phones, addresses, employment, orgs):
        monkeypatch.setattr(module, "emit_action_event", AsyncMock(return_value=None))

    # An org in tenant A so the employment add reaches the person gate.
    org_a = await orgs.create_organization(
        _ctx(s["tenant_a"], db_session),
        orgs.CreateOrganizationInput(legal_name="ISO4 Org", domain="iso4-org.example.com"),
    )
    await db_session.flush()

    assert await _count_children(db_session, kind, s["person_b"]) == 0
    foreign = _ctx(s["tenant_a"], db_session)
    req = await _add_input(kind, s["person_b"], org_a.org_id)

    with pytest.raises(ToolError) as exc:
        if kind == "email":
            await emails.add_email(foreign, req)
        elif kind == "phone":
            await phones.add_phone(foreign, req)
        elif kind == "address":
            await addresses.add_address(foreign, req)
        else:
            await employment.set_employment(foreign, req)
    assert exc.value.code == PERSON_NOT_FOUND

    # Nothing was written against tenant B's person.
    db_session.expunge_all()
    assert await _count_children(db_session, kind, s["person_b"]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["email", "phone", "address", "employment"])
async def test_update_foreign_child_fails(kind, db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    for module in (emails, phones, addresses, employment, orgs):
        monkeypatch.setattr(module, "emit_action_event", AsyncMock(return_value=None))

    owner = _ctx(s["tenant_b"], db_session)
    # Seed a child on tenant B's person, as tenant B.
    if kind == "email":
        seeded = await emails.add_email(
            owner, emails.AddEmailInput(person_id=s["person_b"], address="REMOVED")
        )
        child_id, model, attr = seeded.email_id, Email, "address"
    elif kind == "phone":
        seeded = await phones.add_phone(
            owner, phones.AddPhoneInput(person_id=s["person_b"], e164="+14155550100")
        )
        child_id, model, attr = seeded.phone_id, Phone, "e164"
    elif kind == "address":
        seeded = await addresses.add_address(
            owner,
            addresses.AddAddressInput(
                subject_kind="person", subject_id=s["person_b"], street_address="2 Seed St"
            ),
        )
        child_id, model, attr = seeded.address_id, PostalAddress, "street_address"
    else:
        org_b = await orgs.create_organization(
            owner, orgs.CreateOrganizationInput(legal_name="ISO4 B", domain="iso4-b.example.com")
        )
        seeded = await employment.set_employment(
            owner,
            employment.SetEmploymentInput(
                person_id=s["person_b"], org_id=org_b.org_id, role_type="employee"
            ),
        )
        child_id, model, attr = seeded.employment_id, PersonOrgRole, "title"
    await db_session.flush()

    row = await db_session.get(model, child_id)
    assert row is not None
    before_value = getattr(row, attr)
    before_updated = row.updated_at
    db_session.expunge_all()

    foreign = _ctx(s["tenant_a"], db_session)
    etag = before_updated.isoformat() if before_updated else str(child_id)
    with pytest.raises(ToolError) as exc:
        if kind == "email":
            await emails.update_email(
                foreign, emails.UpdateEmailInput(email_id=child_id, etag=etag, label="hijack")
            )
        elif kind == "phone":
            await phones.update_phone(
                foreign, phones.UpdatePhoneInput(phone_id=child_id, etag=etag, label="hijack")
            )
        elif kind == "address":
            await addresses.update_address(
                foreign,
                addresses.UpdateAddressInput(address_id=child_id, etag=etag, street_address="Bad"),
            )
        else:
            await employment.update_employment(
                foreign,
                employment.UpdateEmploymentInput(employment_id=child_id, etag=etag, title="Bad"),
            )
    assert exc.value.code == PERSON_NOT_FOUND

    # Tenant B's child row is untouched.
    db_session.expunge_all()
    after = await db_session.get(model, child_id)
    assert after is not None
    assert getattr(after, attr) == before_value
    assert after.updated_at == before_updated
