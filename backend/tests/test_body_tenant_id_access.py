"""CNT59-R2-5: a body tenant_id other than the caller's requires ADMIN.

One test per file the review named. Tools that still take a body
``tenant_id`` (acl, imports, tenancy) go through
``rbac.require_tenant_access``: a non-ADMIN asking for another tenant gets
TENANT_MISMATCH (403). Tools whose body ``tenant_id`` was dropped in
CNT56-R3-7 (agent_admin, compliance, customer_reader) must keep acting on
the JWT tenant whatever the body says. No DB, no network.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from contact_ops.mcp.errors import TENANT_MISMATCH, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import acl, agent_admin, compliance, customer_reader, imports, tenancy

OWN = uuid.UUID("00000000-0000-4000-8000-0000000c0001")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000c0002")
PERSON = uuid.UUID("00000000-0000-4000-8000-0000000c0003")


class _NoDB:
    """Any DB use means the tenant gate was passed."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"reached the DB ({name}): gate passed")


class _NoMembership:
    async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        class Result:
            @staticmethod
            def scalar_one_or_none() -> None:
                return None

        return Result()

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"reached the DB ({name}): gate passed")


def _ctx(role: str, scopes: str, db: Any = None) -> MCPContext:
    return MCPContext(
        tenant_id=OWN,
        user_id="fictional-user-555-0103",
        actor_chain={"sub": "fictional-user-555-0103"},
        human_authority="fictional-user-555-0103",
        db=cast(Any, db if db is not None else _NoDB()),
        audit_db=cast(Any, _NoDB()),
        request_id="test",
        claims={"realm_access": {"roles": [role]}, "scope": scopes},
    )


# ---- acl.py: set_visibility -------------------------------------------------


async def test_acl_set_visibility_other_tenant_needs_admin() -> None:
    req = acl.SetVisibilityInput(person_id=PERSON, tenant_id=OTHER)
    with pytest.raises(ToolError) as exc:
        await acl.set_visibility(_ctx("STAFF", "membership:write"), req)
    assert exc.value.code == TENANT_MISMATCH
    # ADMIN passes the tenant gate and reaches the membership read.
    with pytest.raises(AssertionError, match="gate passed"):
        await acl.set_visibility(_ctx("ADMIN", "membership:write"), req)
    # Own tenant passes for STAFF too.
    own = acl.SetVisibilityInput(person_id=PERSON, tenant_id=OWN)
    with pytest.raises(AssertionError, match="gate passed"):
        await acl.set_visibility(_ctx("STAFF", "membership:write"), own)


# ---- imports.py: import_contacts --------------------------------------------


async def test_imports_other_tenant_non_admin_gets_tenant_mismatch() -> None:
    req = imports.ImportContactsInput(source="vcard", file_uri="contacts.vcf", tenant_id=OTHER)
    with pytest.raises(ToolError) as exc:
        await imports.import_contacts(_ctx("STAFF", "person:write person:bulk"), req)
    assert exc.value.code == TENANT_MISMATCH


# ---- tenancy.py: get_tenant -------------------------------------------------


async def test_tenancy_get_tenant_other_tenant_needs_admin(monkeypatch) -> None:
    req = tenancy.GetTenantInput(tenant_id=OTHER)
    with pytest.raises(ToolError) as exc:
        await tenancy.get_tenant(_ctx("STAFF", "tenant:read", db=_NoMembership()), req)
    assert exc.value.code == TENANT_MISMATCH
    tenant = SimpleNamespace(id=OTHER)
    monkeypatch.setattr(tenancy, "_load_tenant", AsyncMock(return_value=tenant))
    monkeypatch.setattr(tenancy, "_tenant_summary", lambda _tenant: {"tenant_id": str(OTHER)})
    db = SimpleNamespace(scalar=AsyncMock(side_effect=[3, 2]))
    out = await tenancy.get_tenant(_ctx("ADMIN", "tenant:read", db=db), req)
    assert out.tenant == {"tenant_id": str(OTHER)}
    assert (out.person_count, out.organization_count) == (3, 2)


# ---- agent_admin.py: get_agent_trust ----------------------------------------


class _CaptureDB:
    def __init__(self) -> None:
        self.params: list[dict[str, Any]] = []

    async def execute(self, _stmt: Any, params: dict[str, Any]) -> Any:
        self.params.append(params)

        class _R:
            def mappings(self) -> _R:
                return self

            def first(self) -> None:
                return None

        return _R()


async def test_agent_admin_get_agent_trust_ignores_body_tenant() -> None:
    assert "tenant_id" not in agent_admin.GetAgentTrustInput.model_fields
    payload = agent_admin.GetAgentTrustInput.model_validate(
        {"agent_slug": "dedup", "tenant_id": str(OTHER)}
    )
    db = _CaptureDB()
    out = await agent_admin._handle_get_agent_trust(_ctx("STAFF", "", db=db), payload)
    assert out.found is False
    assert db.params == [{"slug": "dedup", "tenant": str(OWN), "visibility": "private"}]


# ---- compliance.py: export_tenant_data / erase_tenant_account ---------------


def test_compliance_tenant_tools_refuse_a_body_tenant_id() -> None:
    with pytest.raises(ValidationError):
        compliance.ExportTenantDataInput.model_validate({"tenant_id": str(OTHER)})
    with pytest.raises(ValidationError):
        compliance.EraseTenantAccountInput.model_validate(
            {
                "confirmation_phrase": "ERASE ENTIRE TENANT ACCOUNT PERMANENTLY",
                "tenant_id": str(OTHER),
            }
        )


# ---- customer_reader.py: connect_customer_ops_reader ------------------------


def test_customer_reader_refuses_a_body_tenant_id() -> None:
    with pytest.raises(ValidationError):
        customer_reader.ConnectCustomerReaderInput.model_validate(
            {"reader_proof": "x" * 32, "tenant_id": str(OTHER)}
        )
