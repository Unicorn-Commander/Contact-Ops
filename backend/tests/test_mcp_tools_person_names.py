from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from contact_ops.mcp.errors import (
    INSUFFICIENT_ROLE,
    INSUFFICIENT_SCOPE,
    PERSON_NOT_FOUND,
    ToolError,
)
from contact_ops.mcp.registry import MCPContext, get_tool
from contact_ops.mcp.tools import register_all_tools
from contact_ops.mcp.tools.person_names import (
    AddPersonNameInput,
    ListPersonNamesInput,
    add_person_name,
    list_person_names,
)


def _ctx(role: str = "CLIENT", scopes: str = "") -> MCPContext:
    tenant_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    return MCPContext(
        tenant_id=tenant_id,
        user_id="test-user",
        actor_chain={"sub": "test-user"},
        human_authority=str(tenant_id),
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test-request",
        claims={"realm_access": {"roles": [role]}, "scope": scopes},
    )


def test_person_name_tools_registered() -> None:
    register_all_tools()
    for name in {
        "add_person_name",
        "remove_person_name",
        "update_person_name",
        "set_primary_person_name",
        "list_person_names",
    }:
        assert get_tool(name) is not None


def test_add_person_name_input_validation() -> None:
    with pytest.raises(ValueError):
        AddPersonNameInput(person_id=uuid.uuid4(), name_type="aka", value="")


def test_add_person_name_rejects_invalid_name_type() -> None:
    with pytest.raises(ValueError):
        AddPersonNameInput(person_id=uuid.uuid4(), name_type="not-a-type", value="x")


@pytest.mark.asyncio
async def test_add_person_name_rbac_rejects_client() -> None:
    req = AddPersonNameInput(person_id=uuid.uuid4(), name_type="aka", value="Bob Smith")
    with pytest.raises(ToolError) as exc:
        await add_person_name(_ctx(), req)
    assert exc.value.code == INSUFFICIENT_ROLE


@pytest.mark.asyncio
async def test_list_person_names_rbac_rejects_missing_scope() -> None:
    req = ListPersonNamesInput(person_id=uuid.uuid4())
    # CLIENT role passes the role gate but lacks the required name:read scope.
    with pytest.raises(ToolError) as exc:
        await list_person_names(_ctx(role="CLIENT", scopes=""), req)
    assert exc.value.code == INSUFFICIENT_SCOPE


@pytest.mark.asyncio
async def test_add_person_name_rejects_foreign_source_before_insert() -> None:
    person_id = uuid.uuid4()
    source_id = uuid.uuid4()
    tenant_id = uuid.UUID("00000000-0000-0000-0000-000000000001")

    class FakeDb:
        def __init__(self) -> None:
            self.added: list[object] = []

        async def get(self, model, _id):
            return SimpleNamespace(
                id=person_id,
                canonical_owner_tenant_id=tenant_id,
                merge_status=None,
                nicknames=[],
            ) if model.__name__ == "Person" else None

        async def refresh(self, *_args, **_kwargs):
            return None

        async def scalar(self, statement):
            return None

        def add(self, row):
            self.added.append(row)

    db = FakeDb()
    ctx = _ctx(role="STAFF", scopes="name:write")
    ctx.tenant_id = tenant_id
    ctx.db = db
    with pytest.raises(ToolError) as exc:
        await add_person_name(
            ctx,
            AddPersonNameInput(
                person_id=person_id,
                name_type="aka",
                value="Foreign Source Name",
                source_id=source_id,
            ),
        )
    assert exc.value.code == PERSON_NOT_FOUND
    assert db.added == []
