"""PERSONAL fence on the sibling MCP readers (CNT60-R2-1..4).

Same stand-in session as test_mcp_personal_fence. A service principal without
contacts:read_personal must get nothing about a PERSONAL person from these
tools; with the scope, or as a human, the tool answers as before.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from contact_ops.mcp.errors import INSUFFICIENT_SCOPE, ToolError
from contact_ops.models.enums import ContactCategory
from contact_ops.services.contact_category import READ_PERSONAL_SCOPE
from tests.test_mcp_personal_fence import FakeDB, _Rows, make_ctx, make_person


class SiblingDB(FakeDB):
    """Answers the PERSONAL-id lookup from the seeded people, like Postgres would."""

    async def execute(self, stmt: Any) -> _Rows:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        if "persons.id IN" in sql and "persons.category" in sql:
            self.statements.append(sql)
            ids = {
                v
                for value in compiled.params.values()
                for v in (value if isinstance(value, (list, tuple, set)) else [value])
                if isinstance(v, uuid.UUID)
            }
            return _Rows(
                [(i,) for i in ids if i in self.people and self.people[i].category is ContactCategory.PERSONAL]
            )
        return await super().execute(stmt)


CASES = [("service", "denied"), ("service_scope", "ok"), ("human", "ok")]


def ctx_for(db: SiblingDB, who: str, scopes: str) -> SimpleNamespace:
    kind = "human" if who == "human" else "service"
    extra = f" {READ_PERSONAL_SCOPE}" if who == "service_scope" else ""
    return make_ctx(db, kind, scopes + extra)


async def expect(who_outcome: str, call: Any) -> Any:
    if who_outcome == "denied":
        with pytest.raises(ToolError) as exc:
            await call()
        assert exc.value.code == INSUFFICIENT_SCOPE
        assert "contacts:read_personal" in exc.value.message
        return None
    return await call()


def seeded() -> tuple[Any, Any, SiblingDB]:
    personal = make_person("Pat Personal", ContactCategory.PERSONAL)
    prospect = make_person("Pat Prospect", ContactCategory.PROSPECT)
    return personal, prospect, SiblingDB([personal, prospect])


# CNT60-R2-2: graph readers


def graph_result(rows: list[Any]) -> Any:
    return SimpleNamespace(rows=rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_who_knows_drops_personal_rows(who: str, outcome: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from contact_ops.mcp.tools import graph_admin

    personal, prospect, db = seeded()

    async def fake_query(_ctx: Any, _cypher: str, _params: dict[str, Any]) -> Any:
        return graph_result(
            [[str(personal.id), "Pat Personal", "CEO", 1.0], [str(prospect.id), "Pat Prospect", "CTO", 1.0]]
        )

    monkeypatch.setattr(graph_admin, "_query", fake_query)
    ctx = ctx_for(db, who, "person:read")
    out = await graph_admin.who_knows(ctx, graph_admin.WhoKnowsInput(at_organization_id=uuid.uuid4()))
    names = sorted(item["row"][1] for item in out.items)
    assert names == (["Pat Prospect"] if outcome == "denied" else ["Pat Personal", "Pat Prospect"])


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_shortest_path_drops_paths_through_personal(
    who: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import graph_admin

    personal, prospect, db = seeded()
    other = make_person("Other Prospect", ContactCategory.PROSPECT)
    db.people[other.id] = other

    async def fake_query(_ctx: Any, _cypher: str, _params: dict[str, Any]) -> Any:
        return graph_result([[f"<path {prospect.id} -> {personal.id} -> {other.id}>"]])

    monkeypatch.setattr(graph_admin, "_query", fake_query)
    ctx = ctx_for(db, who, "person:read")
    out = await graph_admin.shortest_path(
        ctx, graph_admin.ShortestPathInput(from_person_id=prospect.id, to_person_id=other.id)
    )
    assert out.count == (0 if outcome == "denied" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["mutual_connections", "suggest_intro", "extract_ego_graph", "find_clusters",
                                   "find_path_through_topic", "find_duplicates_graph"])
async def test_graph_anchor_personal_refused_for_service(tool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from contact_ops.mcp.tools import graph_admin as g

    personal, prospect, db = seeded()

    async def fake_query(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("graph must not be queried for a PERSONAL anchor")

    monkeypatch.setattr(g, "_query", fake_query)
    ctx = ctx_for(db, "service", "person:read")
    calls = {
        "mutual_connections": lambda: g.mutual_connections(
            ctx, g.MutualConnectionsInput(person_a_id=personal.id, person_b_id=prospect.id)),
        "suggest_intro": lambda: g.suggest_intro(
            ctx, g.SuggestIntroInput(from_person_id=personal.id, to_topic_or_org="x")),
        "extract_ego_graph": lambda: g.extract_ego_graph(ctx, g.ExtractEgoGraphInput(person_id=personal.id)),
        "find_clusters": lambda: g.find_clusters(ctx, g.FindClustersInput(person_id=personal.id)),
        "find_path_through_topic": lambda: g.find_path_through_topic(
            ctx, g.FindPathThroughTopicInput(person_id=personal.id, topic_id=uuid.uuid4())),
        "find_duplicates_graph": lambda: g.find_duplicates_graph(
            ctx, g.FindDuplicatesGraphInput(person_id=personal.id)),
    }
    await expect("denied", calls[tool])


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_ego_and_overview_drop_personal_nodes(
    who: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import graph_admin as g

    personal, prospect, db = seeded()
    friend = make_person("Friend Prospect", ContactCategory.PROSPECT)
    db.people[friend.id] = friend

    def row(a: Any, an: str, b: Any, bn: str) -> list[Any]:
        return [str(a.id), an, ["Person"], str(b.id), bn, ["Person"], "KNOWS", 0.9]

    async def fake_query(*_a: Any, **_k: Any) -> Any:
        return graph_result(
            [row(prospect, "Pat Prospect", personal, "Pat Personal"), row(prospect, "Pat Prospect", friend, "Friend Prospect")]
        )

    monkeypatch.setattr(g, "_query", fake_query)
    ctx = ctx_for(db, who, "person:read")
    ego = await g.extract_ego_graph(ctx, g.ExtractEgoGraphInput(person_id=prospect.id))
    overview = await g.graph_overview(ctx, g.GraphOverviewInput())
    expected_nodes = 2 if outcome == "denied" else 3
    for out in (ego, overview):
        assert out.node_count == expected_nodes
        assert out.edge_count == (1 if outcome == "denied" else 2)
        assert ("Pat Personal" in {n.name for n in out.nodes}) is (outcome != "denied")




# CNT60-R4-3: suggest_intro target


class TargetDB(SiblingDB):
    """Also answers the target lookup (PERSONAL person by id string or name)."""

    async def execute(self, stmt: Any) -> _Rows:
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        if "persons.display_name =" in sql and "persons.category" in sql:
            wanted = {v for v in compiled.params.values() if isinstance(v, str)}
            return _Rows(
                [
                    (p.id,)
                    for p in self.people.values()
                    if p.category is ContactCategory.PERSONAL
                    and (str(p.id) in wanted or p.display_name in wanted)
                ]
            )
        return await super().execute(stmt)


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["name", "id"])
@pytest.mark.parametrize("who,outcome", CASES)
async def test_suggest_intro_personal_target(
    who: str, outcome: str, by: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import graph_admin as g

    personal, prospect, _ = seeded()
    db = TargetDB([personal, prospect])
    broker = ["broker-id", "Broker Prospect", 0.9, 0.9]

    async def fake_query(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(rows=[broker])

    monkeypatch.setattr(g, "_query", fake_query)
    ctx = ctx_for(db, who, "person:read")  # type: ignore[arg-type]
    target = personal.display_name if by == "name" else str(personal.id)
    out = await g.suggest_intro(ctx, g.SuggestIntroInput(from_person_id=prospect.id, to_topic_or_org=target))
    assert out.count == (0 if outcome == "denied" else 1)
