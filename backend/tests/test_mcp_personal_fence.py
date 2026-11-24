"""PERSONAL fence on the MCP readers that skipped it (CNT-MCP-PERSONAL-1).

The session has no database here: a small stand-in session returns seeded
rows and applies the category predicate the way Postgres would when the
compiled statement carries one. A reader that forgets the predicate therefore
returns PERSONAL rows, which is what these tests catch.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from contact_ops.mcp.errors import PERSON_NOT_FOUND, ToolError
from contact_ops.mcp.tools.people import IdentityLinkSearchInput, search_people_for_identity_link
from contact_ops.models import Person
from contact_ops.models.enums import ContactCategory, MergeStatus, PersonKind
from contact_ops.services.contact_category import READ_PERSONAL_SCOPE

TENANT = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
HUMAN_ISS = "https://test-keycloak.invalid/realms/uchub"


def make_person(name: str, category: ContactCategory) -> Person:
    return Person(
        id=uuid.uuid4(),
        display_name=name,
        category=category,
        kind=PersonKind.individual,
        canonical_owner_tenant_id=TENANT,
        merge_status=MergeStatus.canonical,
        etag="e",
    )


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)

    def scalars(self) -> "_Rows":
        return self

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class FakeDB:
    """execute() returns the queued rows, filtered by the statement's category bind."""

    def __init__(self, people: list[Person], results: list[list[Any]] | None = None) -> None:
        self.people = {p.id: p for p in people}
        self.results = list(results or [])
        self.statements: list[str] = []

    async def get(self, model: Any, ident: Any) -> Any:
        return self.people.get(ident) if model is Person else None

    async def execute(self, stmt: Any) -> _Rows:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.statements.append(sql)
        rows = self.results.pop(0) if self.results else []
        wanted = [v for v in compiled.params.values() if isinstance(v, ContactCategory)]
        if "persons.category" in sql and wanted:
            rows = [r for r in rows if self._category_of(r) in wanted]
        return _Rows(rows)

    def _category_of(self, row: Any) -> ContactCategory:
        if isinstance(row, Person):
            return row.category
        if isinstance(row, tuple) and isinstance(row[0], Person):
            return row[0].category
        return self.people[row.person_id].category


def make_ctx(db: FakeDB, kind: str, scopes: str = "person:read") -> SimpleNamespace:
    if kind == "human":
        claims: dict[str, Any] = {"sub": "owner", "iss": HUMAN_ISS, "scope": scopes}
        chain: dict[str, Any] = {"sub": "owner"}
    else:
        claims = {
            "sub": "pat-user",
            "pat_id": str(uuid.uuid4()),
            "iss": "contact-ops:personal-access-token",
            "scope": scopes,
        }
        chain = {"sub": "pat-user", "act": {"sub": "pat"}}
    return SimpleNamespace(
        tenant_id=TENANT,
        user_id="u",
        actor_chain=chain,
        human_authority="owner",
        db=db,
        audit_db=db,
        request_id="t",
        claims={**claims, "realm_access": {"roles": ["STAFF"]}},
    )


# CNT-MCP-PERSONAL-1a


async def _link_search(kind: str, scopes: str) -> list[str]:
    personal = make_person("Pat Personal", ContactCategory.PERSONAL)
    prospect = make_person("Pat Prospect", ContactCategory.PROSPECT)
    db = FakeDB([personal, prospect], [[(personal, "REMOVED"), (prospect, "REMOVED")]])
    out = await search_people_for_identity_link(
        make_ctx(db, kind, scopes), IdentityLinkSearchInput(query="pat")
    )
    return [item.display_name for item in out.items]


@pytest.mark.asyncio
async def test_identity_link_search_service_without_scope_sees_prospect_only() -> None:
    assert await _link_search("service", "person:read") == ["Pat Prospect"]


@pytest.mark.asyncio
async def test_identity_link_search_service_with_scope_sees_personal() -> None:
    names = await _link_search("service", f"person:read {READ_PERSONAL_SCOPE}")
    assert sorted(names) == ["Pat Personal", "Pat Prospect"]


@pytest.mark.asyncio
async def test_identity_link_search_human_unchanged() -> None:
    names = await _link_search("human", "person:read")
    assert sorted(names) == ["Pat Personal", "Pat Prospect"]


# CNT-MCP-PERSONAL-1b


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["get_person", "list_person_names", "list_identifiers", "suggest_relationships"])
async def test_person_readers_refuse_personal_for_service_without_scope(reader: str) -> None:
    personal = make_person("Pat Personal", ContactCategory.PERSONAL)
    db = FakeDB([personal])
    ctx = make_ctx(db, "service", "person:read name:read identifier:read relationship:read proposal:read")
    with pytest.raises(ToolError) as exc:
        await _call_reader(reader, ctx, personal.id)
    assert exc.value.code == PERSON_NOT_FOUND
    assert db.statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["get_person", "list_person_names", "list_identifiers", "suggest_relationships"])
async def test_person_readers_serve_prospect_to_service_without_scope(reader: str) -> None:
    prospect = make_person("Pat Prospect", ContactCategory.PROSPECT)
    ctx = make_ctx(FakeDB([prospect]), "service", "person:read name:read identifier:read relationship:read proposal:read")
    await _call_reader(reader, ctx, prospect.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,scope", [("service", READ_PERSONAL_SCOPE), ("human", "")])
@pytest.mark.parametrize("reader", ["get_person", "list_person_names", "list_identifiers", "suggest_relationships"])
async def test_person_readers_serve_personal_with_scope_or_human(reader: str, kind: str, scope: str) -> None:
    personal = make_person("Pat Personal", ContactCategory.PERSONAL)
    scopes = f"person:read name:read identifier:read relationship:read proposal:read {scope}"
    await _call_reader(reader, make_ctx(FakeDB([personal]), kind, scopes), personal.id)


async def _call_reader(reader: str, ctx: Any, person_id: uuid.UUID) -> Any:
    from contact_ops.mcp.tools import identifiers, people, person_names, relationships

    if reader == "get_person":
        return await people.get_person(ctx, people.GetPersonInput(person_id=person_id))
    if reader == "list_person_names":
        return await person_names.list_person_names(ctx, person_names.ListPersonNamesInput(person_id=person_id))
    if reader == "list_identifiers":
        return await identifiers.list_identifiers(
            ctx, identifiers.ListIdentifiersInput(subject_kind="person", subject_id=person_id)
        )
    return await relationships.suggest_relationships(
        ctx, relationships.SuggestRelationshipsInput(person_id=person_id)
    )


# CNT-MCP-PERSONAL-1c


def make_edge(left: uuid.UUID, right: uuid.UUID) -> Any:
    from contact_ops.models import PersonPersonRelation
    from contact_ops.models.enums import RelationType

    return PersonPersonRelation(
        id=uuid.uuid4(),
        from_person_id=left,
        to_person_id=right,
        relation_type=RelationType.colleague_of,
        tenant_visibility=TENANT,
    )


async def _relationships(kind: str, scopes: str, anchor_cat: ContactCategory) -> list[str]:
    from contact_ops.mcp.tools.relationships import ListRelationshipsInput, list_relationships

    anchor = make_person("Anchor", anchor_cat)
    prospect = make_person("Other Prospect", ContactCategory.PROSPECT)
    personal = make_person("Other Personal", ContactCategory.PERSONAL)
    edges = [make_edge(anchor.id, prospect.id), make_edge(anchor.id, personal.id)]
    db = FakeDB([anchor, prospect, personal], [edges])
    out = await list_relationships(
        make_ctx(db, kind, f"relationship:read {scopes}"),
        ListRelationshipsInput(person_id=anchor.id),
    )
    return [item.other_person_summary.display_name for item in out.items]


@pytest.mark.asyncio
async def test_list_relationships_skips_personal_other_for_service_without_scope() -> None:
    assert await _relationships("service", "", ContactCategory.PROSPECT) == ["Other Prospect"]


@pytest.mark.asyncio
async def test_list_relationships_refuses_personal_anchor_for_service_without_scope() -> None:
    with pytest.raises(ToolError) as exc:
        await _relationships("service", "", ContactCategory.PERSONAL)
    assert exc.value.code == PERSON_NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,scope", [("service", READ_PERSONAL_SCOPE), ("human", "")])
async def test_list_relationships_returns_personal_with_scope_or_human(kind: str, scope: str) -> None:
    names = await _relationships(kind, scope, ContactCategory.PROSPECT)
    assert sorted(names) == ["Other Personal", "Other Prospect"]


# CNT-MCP-PERSONAL-1d


def make_role(person_id: uuid.UUID, org_id: uuid.UUID) -> Any:
    from datetime import UTC, datetime

    from contact_ops.models import PersonOrgRole
    from contact_ops.models.enums import RoleType, SeniorityLevel

    return PersonOrgRole(
        id=uuid.uuid4(),
        person_id=person_id,
        organization_id=org_id,
        role_type=RoleType.employee,
        seniority=SeniorityLevel.unknown,
        is_primary=False,
        updated_at=datetime.now(UTC),
    )


def _employment_db() -> tuple[FakeDB, Person, Person, uuid.UUID]:
    from contact_ops.models import Organization

    org = Organization(id=uuid.uuid4(), display_name="Example Co", canonical_owner_tenant_id=TENANT)
    prospect = make_person("Role Prospect", ContactCategory.PROSPECT)
    personal = make_person("Role Personal", ContactCategory.PERSONAL)
    db = FakeDB([prospect, personal], [[make_role(prospect.id, org.id), make_role(personal.id, org.id)]])
    original_get = db.get

    async def get(model: Any, ident: Any) -> Any:
        return org if model is Organization else await original_get(model, ident)

    db.get = get  # type: ignore[method-assign]
    return db, prospect, personal, org.id


async def _employed_people(kind: str, scopes: str) -> list[uuid.UUID]:
    from contact_ops.mcp.tools.employment import ListEmploymentsInput, list_employments

    db, _prospect, _personal, org_id = _employment_db()
    out = await list_employments(
        make_ctx(db, kind, f"org:read person:read {scopes}"), ListEmploymentsInput(org_id=org_id)
    )
    return [item["person_id"] for item in out.items]


@pytest.mark.asyncio
async def test_list_employments_org_path_excludes_personal_for_service_without_scope() -> None:
    from contact_ops.mcp.tools.employment import ListEmploymentsInput, list_employments

    db, prospect, _personal, org_id = _employment_db()
    out = await list_employments(
        make_ctx(db, "service", "org:read person:read"), ListEmploymentsInput(org_id=org_id)
    )
    assert [item["person_id"] for item in out.items] == [str(prospect.id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,scope", [("service", READ_PERSONAL_SCOPE), ("human", "")])
async def test_list_employments_org_path_includes_personal_with_scope_or_human(kind: str, scope: str) -> None:
    assert len(await _employed_people(kind, scope)) == 2


@pytest.mark.asyncio
async def test_list_employments_person_path_refuses_personal_for_service_without_scope() -> None:
    from contact_ops.mcp.tools.employment import ListEmploymentsInput, list_employments

    personal = make_person("Role Personal", ContactCategory.PERSONAL)
    ctx = make_ctx(FakeDB([personal]), "service", "org:read person:read")
    with pytest.raises(ToolError) as exc:
        await list_employments(ctx, ListEmploymentsInput(person_id=personal.id))
    assert exc.value.code == PERSON_NOT_FOUND


# CNT60-R4-4: a fenced point read is not an existence oracle


@pytest.mark.asyncio
async def test_fenced_point_read_matches_unknown_id_for_service() -> None:
    from contact_ops.mcp.tools.common import load_person

    personal = make_person("Pat Personal", ContactCategory.PERSONAL)
    merged = make_person("Mia Merged", ContactCategory.PERSONAL)
    merged.merge_status = MergeStatus.merged_into
    merged.merged_into_id = uuid.uuid4()
    ctx = make_ctx(FakeDB([personal, merged]), "service", "person:read")

    seen = []
    for pid in (uuid.uuid4(), personal.id, merged.id):
        with pytest.raises(ToolError) as exc:
            await load_person(ctx, pid, for_read=True)
        seen.append((exc.value.code, exc.value.message, exc.value.hint))
    assert seen[0] == (PERSON_NOT_FOUND, "person not found", None)
    assert seen[1] == seen[0]
    assert seen[2] == seen[0]  # no merged-into hint for a hidden id
