"""ISO-CNT-1: org tools are fenced to the owning tenant (cross-tenant reads/writes).

A caller holding a real tenant-B context (ADMIN role, full org scopes, so RBAC
is never the reason a call is refused) acts on an organization that lives in
tenant A. Every org tool must answer ORG_NOT_FOUND or return an empty result,
and tenant A's organization row must be untouched afterwards.

These exercise the application-level tenant gate (``_load_org`` and the
``canonical_owner_tenant_id == ctx.tenant_id`` filters), not Postgres RLS: the
session connects as the superuser, so the ONLY thing hiding tenant A's org from
tenant B is the tool's own tenant check. Removing that check turns every
assertion below red (see REPORT.md).

Requires the testcontainers/CI Postgres (Docker) that conftest spins up; they
do not run in a Docker-less environment.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from contact_ops.mcp.errors import ORG_NOT_FOUND, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import orgs
from contact_ops.models import MergeStatus, Organization

from .test_person_names import person_name_setup  # noqa: F401

_SCOPES = "org:read org:write org:archive"


def _ctx(tenant_id: uuid.UUID) -> MCPContext:
    # A real tenant context with enough privilege that only the tenant gate can
    # stop it: ADMIN clears every require_role, and the scope string satisfies
    # every require_scopes the org tools ask for.
    return MCPContext(
        tenant_id=tenant_id,
        user_id="iso-cnt-1",
        actor_chain={"sub": "iso-cnt-1"},
        human_authority="iso-cnt-1",
        db=None,  # set per-call below
        audit_db=None,
        request_id="iso-cnt-1",
        claims={"realm_access": {"roles": ["ADMIN"]}, "scope": _SCOPES},
    )


@pytest.mark.asyncio
async def test_org_tools_reject_foreign_tenant(db_session, person_name_setup, monkeypatch):  # noqa: F811
    s = person_name_setup
    monkeypatch.setattr(orgs, "emit_action_event", AsyncMock(return_value=None))

    def ctx(tenant_id: uuid.UUID) -> MCPContext:
        c = _ctx(tenant_id)
        c.db = db_session
        c.audit_db = db_session
        return c

    # Create the organization in tenant A.
    created = await orgs.create_organization(
        ctx(s["tenant_a"]),
        orgs.CreateOrganizationInput(
            legal_name="Acme Tenant A",
            domain="acme-tenant-a.example.com",
            industry="widgets",
        ),
    )
    org_id = created.org_id
    await db_session.flush()
    before = await db_session.get(Organization, org_id)
    assert before is not None and before.canonical_owner_tenant_id == s["tenant_a"]
    before_name = before.display_name
    before_etag = before.etag
    db_session.expunge_all()

    foreign = ctx(s["tenant_b"])

    # get / update / archive must all answer ORG_NOT_FOUND for tenant B.
    with pytest.raises(ToolError) as exc:
        await orgs.get_organization(foreign, orgs.GetOrganizationInput(org_id=org_id))
    assert exc.value.code == ORG_NOT_FOUND

    with pytest.raises(ToolError) as exc:
        await orgs.update_organization(
            foreign,
            orgs.UpdateOrganizationInput(org_id=org_id, etag=before_etag, display_name="Hijacked"),
        )
    assert exc.value.code == ORG_NOT_FOUND

    with pytest.raises(ToolError) as exc:
        await orgs.archive_organization(
            foreign, orgs.ArchiveOrganizationInput(org_id=org_id, reason="other")
        )
    assert exc.value.code == ORG_NOT_FOUND

    # list / search / find must never surface tenant A's org to tenant B.
    listed = await orgs.list_organizations(foreign, orgs.ListOrganizationsInput(limit=100))
    assert str(org_id) not in {str(item["org_id"]) for item in listed.items}

    searched = await orgs.search_organizations(
        foreign, orgs.SearchOrganizationsInput(query="Acme Tenant A", limit=100)
    )
    assert str(org_id) not in {str(item["org_id"]) for item in searched.items}

    found = await orgs.find_organization_by_identifier(
        foreign,
        orgs.FindOrganizationByIdentifierInput(
            identifiers=[
                orgs.IdentifierProbe(namespace="domain", value="acme-tenant-a.example.com")
            ]
        ),
    )
    assert str(org_id) not in {str(m["org_id"]) for m in found.matches}

    # Tenant A's organization is unchanged: not renamed, not archived, same etag.
    db_session.expunge_all()
    after = await db_session.get(Organization, org_id)
    assert after is not None
    assert after.display_name == before_name
    assert after.merge_status == MergeStatus.canonical
    assert after.etag == before_etag


@pytest.mark.asyncio
async def test_org_owner_can_still_act(db_session, person_name_setup, monkeypatch):  # noqa: F811
    """Positive control: the same calls succeed for the owning tenant, so the
    foreign-tenant refusals above are about tenancy, not a broken tool."""
    s = person_name_setup
    monkeypatch.setattr(orgs, "emit_action_event", AsyncMock(return_value=None))

    def ctx(tenant_id: uuid.UUID) -> MCPContext:
        c = _ctx(tenant_id)
        c.db = db_session
        c.audit_db = db_session
        return c

    created = await orgs.create_organization(
        ctx(s["tenant_a"]),
        orgs.CreateOrganizationInput(legal_name="Owner Org", domain="owner-org.example.com"),
    )
    await db_session.flush()
    org = await db_session.get(Organization, created.org_id)
    out = await orgs.get_organization(
        ctx(s["tenant_a"]), orgs.GetOrganizationInput(org_id=created.org_id)
    )
    assert str(out.organization["org_id"]) == str(created.org_id)
    assert await db_session.scalar(
        select(Organization.id).where(Organization.id == created.org_id)
    ) == created.org_id
    assert org is not None
