"""Shared helpers for MCP tool implementations."""
# ruff: noqa: I001

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from contact_ops.mcp.errors import PERSON_MERGED, PERSON_NOT_FOUND, ToolError
from contact_ops.mcp.registry import MCPContext, ToolDef, register_tool
from contact_ops.mcp.rbac import require_role, require_scopes
from contact_ops.models import Person
from contact_ops.models.enums import ContactCategory, MergeStatus
from contact_ops.services.contact_category import (
    CategoryScopeDenied,
    assert_personal_subject_readable,
    readable_category_filter,
)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="allow")


class PersonSummary(BaseModel):
    person_id: uuid.UUID
    display_name: str
    primary_email: str | None = None
    current_org_id: uuid.UUID | None = None
    current_org_name: str | None = None
    last_interaction_at: datetime | None = None
    communication_strength: float | None = None
    tags: list[str] = Field(default_factory=list)
    etag: str | None = None
    category: str | None = None


def stable_hash(model: BaseModel) -> bytes:
    payload = model.model_dump(mode="json", exclude_none=True)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).digest()


def now_utc() -> datetime:
    return datetime.now(UTC)


async def load_person(
    ctx: MCPContext, person_id: uuid.UUID, *, for_read: bool = False
) -> Person:
    person = await ctx.db.get(Person, person_id)
    if person is None or person.canonical_owner_tenant_id != ctx.tenant_id:
        raise ToolError(PERSON_NOT_FOUND, "person not found", retryable=False)
    if for_read:
        assert_person_readable(ctx, person)  # before PERSON_MERGED: no hint for a hidden id
    if person.merge_status == MergeStatus.merged_into:
        raise ToolError(
            PERSON_MERGED,
            "person has been merged into another record",
            retryable=False,
            hint=str(person.merged_into_id) if person.merged_into_id else None,
        )
    return person


def read_category_filter(ctx: MCPContext) -> ContactCategory | None:
    """PROSPECT for a service without contacts:read_personal, else no restriction.

    Thin test contexts carry no claims; by the category rule that is a person.
    """
    return readable_category_filter(
        getattr(ctx, "claims", None) or {},
        getattr(ctx, "actor_chain", None),
        getattr(ctx, "human_authority", None),
    )


def assert_person_readable(ctx: MCPContext, person: Person) -> None:
    """Refuse a PERSONAL person to a service without contacts:read_personal.

    Answers exactly like an unknown id (PERSON_NOT_FOUND), so a point read is
    not an existence oracle for PERSONAL ids.
    """
    try:
        assert_personal_subject_readable(
            getattr(ctx, "claims", None) or {},
            person.category,
            getattr(ctx, "actor_chain", None),
            getattr(ctx, "human_authority", None),
        )
    except CategoryScopeDenied as exc:
        raise ToolError(PERSON_NOT_FOUND, "person not found", retryable=False) from exc


async def personal_ids_among(ctx: MCPContext, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """Ids, out of ``ids``, that are PERSONAL people the caller may not read.

    Empty for a human or a service holding ``contacts:read_personal`` (no query
    runs). This is the one fence helper for readers that return person data
    keyed by id (graph rows, proposals, notes, voice matches).
    """
    if read_category_filter(ctx) is None:
        return set()
    wanted = set(ids)
    if not wanted:
        return set()
    rows = await ctx.db.execute(
        select(Person.id).where(
            Person.id.in_(wanted),
            Person.canonical_owner_tenant_id == ctx.tenant_id,
            Person.category == ContactCategory.PERSONAL,
        )
    )
    return {row[0] for row in rows}


_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def uuids_in(value: Any) -> set[uuid.UUID]:
    """Every UUID appearing anywhere in a nested result, including inside strings."""
    return {uuid.UUID(m) for m in _UUID_RE.findall(str(value))}


def person_summary(
    person: Person,
    primary_email: str | None = None,
    tags: list[str] | None = None,
    current_org_name: str | None = None,
) -> PersonSummary:
    return PersonSummary(
        person_id=person.id,
        display_name=person.display_name,
        primary_email=primary_email,
        current_org_id=person.current_org_id,
        current_org_name=current_org_name,
        last_interaction_at=person.last_interaction_at,
        communication_strength=float(person.communication_strength_score or 0),
        tags=tags or [],
        etag=person.etag,
        category=person.category.value if hasattr(person.category, "value") else person.category,
    )


def register(
    *,
    name: str,
    description: str,
    input_model: type[BaseModel],
    output_model: type[BaseModel],
    handler: Any,
    required_role: str,
    required_scopes: tuple[str, ...],
    annotations: dict[str, bool],
    idempotency: str,
) -> None:
    register_tool(
        ToolDef(
            name=name,
            description=description,
            input_model=input_model,
            output_model=output_model,
            handler=handler,
            required_role=required_role,
            required_scopes=required_scopes,
            annotations=annotations,
            idempotency=idempotency,
        )
    )


def enforce_tool_rbac(ctx: MCPContext, tool: ToolDef) -> None:
    require_role(ctx, tool.required_role)
    require_scopes(ctx, tool.required_scopes)


async def primary_email_for(ctx: MCPContext, person_id: uuid.UUID) -> str | None:
    from contact_ops.models import Email

    return cast(
        str | None,
        await ctx.db.scalar(
            select(Email.address)
            .where(Email.person_id == person_id)
            .order_by(Email.is_primary.desc(), Email.created_at.asc())
            .limit(1)
        ),
    )
