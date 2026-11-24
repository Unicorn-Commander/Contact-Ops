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


# CNT60-R2-3: data_quality_report person rows


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_data_quality_person_rows_exclude_personal(who: str, outcome: str) -> None:
    from contact_ops.mcp.tools.data_quality import _person_email_rows

    personal, prospect, _db = seeded()

    class DQ:
        async def execute(self, stmt: Any) -> list[Any]:
            compiled = stmt.compile(dialect=postgresql.dialect())
            wanted = [v for v in compiled.params.values() if isinstance(v, ContactCategory)]
            people = [personal, prospect]
            if wanted:
                people = [p for p in people if p.category in wanted]
            return [
                SimpleNamespace(_mapping={"id": p.id, "display_name": p.display_name, "email": "REMOVED"})
                for p in people
            ]

    ctx = ctx_for(DQ(), who, "person:read")  # type: ignore[arg-type]
    rows = await _person_email_rows(ctx)
    names = sorted(r["display_name"] for r in rows)
    assert names == (["Pat Prospect"] if outcome == "denied" else ["Pat Personal", "Pat Prospect"])


# CNT60-R2-4: inbox proposals


def _proposal(person_id: uuid.UUID, name: str) -> Any:
    from datetime import UTC, datetime

    from contact_ops.schemas.inbox import ProposalCluster

    pid = uuid.uuid4()
    prop = SimpleNamespace(proposal_id=pid, entity_id=person_id, entity_kind="person", entity_display_name=name)
    cluster = ProposalCluster(
        cluster_id=uuid.uuid4(),
        cluster_kind="entity",
        entity_id=person_id,
        entity_display_name=name,
        tenant_id=uuid.uuid4(),
        proposal_ids=[pid],
        cumulative_confidence_avg=0.8,
        agent_slugs=["a"],
        earliest_created_at=datetime.now(UTC),
        latest_created_at=datetime.now(UTC),
    )
    return prop, cluster


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_list_pending_proposals_drops_personal(
    who: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import inbox
    from contact_ops.schemas.inbox import ListPendingProposalsInput

    personal, prospect, db = seeded()
    p1, c1 = _proposal(personal.id, "Pat Personal")
    p2, c2 = _proposal(prospect.id, "Pat Prospect")

    class Out:
        proposals = [p1, p2]
        clusters = [c1, c2]

        def model_copy(self, update: dict[str, Any]) -> Any:
            return SimpleNamespace(**update)

    class Redis:
        async def aclose(self) -> None:
            return None

    async def fake_list(**_k: Any) -> Any:
        return Out()

    monkeypatch.setattr(inbox, "_open_redis", lambda: Redis())
    monkeypatch.setattr(inbox, "list_pending_proposals", fake_list)
    ctx = ctx_for(db, who, "contactops:inbox.read")
    out = await inbox._handle_list_pending_proposals(ctx, ListPendingProposalsInput())
    names = sorted(p.entity_display_name for p in out.proposals)
    cluster_names = sorted(c.entity_display_name for c in out.clusters)
    want = ["Pat Prospect"] if outcome == "denied" else ["Pat Personal", "Pat Prospect"]
    assert names == want
    assert cluster_names == want


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_get_proposal_evidence_hides_personal(
    who: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import inbox
    from contact_ops.schemas.inbox import GetProposalEvidenceInput

    personal, _prospect, db = seeded()
    sentinel = object()

    async def fake_evidence(**_k: Any) -> Any:
        return sentinel

    async def fake_aggregates(_ctx: Any, _pid: uuid.UUID) -> list[uuid.UUID]:
        return [personal.id]

    monkeypatch.setattr(inbox, "get_proposal_evidence", fake_evidence)
    monkeypatch.setattr(inbox, "_person_aggregate_ids", fake_aggregates)
    ctx = ctx_for(db, who, "contactops:inbox.read")
    call = lambda: inbox._handle_get_proposal_evidence(  # noqa: E731
        ctx, GetProposalEvidenceInput(proposal_id=uuid.uuid4())
    )
    if outcome == "denied":
        with pytest.raises(ToolError) as exc:
            await call()
        assert exc.value.code == "PROPOSAL_NOT_FOUND"
    else:
        assert await call() is sentinel


# CNT60-R4-1: proposals that embed a PERSONAL person in their payload


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_list_pending_proposals_drops_embedded_personal(
    who: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import inbox
    from contact_ops.schemas.inbox import ListPendingProposalsInput

    personal, prospect, db = seeded()
    # PROSPECT entity (person_a) whose dedup evidence pack names the PERSONAL person_b.
    prop, cluster = _proposal(prospect.id, "Pat Prospect")
    prop.payload_before = None
    prop.payload_after = {"person_b_id": str(personal.id), "person_b": {"display_name": "Pat Personal"}}
    clean, clean_cluster = _proposal(prospect.id, "Pat Prospect")
    clean.payload_before = None
    clean.payload_after = {"field": "title"}
    cluster.proposal_ids = [prop.proposal_id]

    class Out:
        proposals = [prop, clean]
        clusters = [cluster, clean_cluster]

        def model_copy(self, update: dict[str, Any]) -> Any:
            return SimpleNamespace(**update)

    class Redis:
        async def aclose(self) -> None:
            return None

    async def fake_list(**_k: Any) -> Any:
        return Out()

    monkeypatch.setattr(inbox, "_open_redis", lambda: Redis())
    monkeypatch.setattr(inbox, "list_pending_proposals", fake_list)
    ctx = ctx_for(db, who, "contactops:inbox.read")
    out = await inbox._handle_list_pending_proposals(ctx, ListPendingProposalsInput())
    got = {p.proposal_id for p in out.proposals}
    if outcome == "denied":
        assert got == {clean.proposal_id}
        assert all("Pat Personal" not in str(p.payload_after) for p in out.proposals)
        assert cluster.cluster_id not in {c.cluster_id for c in out.clusters}
    else:
        assert got == {prop.proposal_id, clean.proposal_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_get_proposal_evidence_hides_embedded_personal(
    who: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.mcp.tools import inbox
    from contact_ops.schemas.inbox import GetProposalEvidenceInput

    personal, prospect, db = seeded()
    evidence = SimpleNamespace(source_events=[{"payload": {"other": str(personal.id)}}])

    async def fake_evidence(**_k: Any) -> Any:
        return evidence

    async def fake_aggregates(_ctx: Any, _pid: uuid.UUID) -> list[uuid.UUID]:
        return [prospect.id]  # the aggregate itself is readable

    monkeypatch.setattr(inbox, "get_proposal_evidence", fake_evidence)
    monkeypatch.setattr(inbox, "_person_aggregate_ids", fake_aggregates)
    ctx = ctx_for(db, who, "contactops:inbox.read")
    call = lambda: inbox._handle_get_proposal_evidence(  # noqa: E731
        ctx, GetProposalEvidenceInput(proposal_id=uuid.uuid4())
    )
    if outcome == "denied":
        with pytest.raises(ToolError) as exc:
            await call()
        assert exc.value.code == "PROPOSAL_NOT_FOUND"
    else:
        assert await call() is evidence


# CNT60-R4-2: infer_orgs_from_email_domains


class InferDB(SiblingDB):
    """Persons, emails, orgs and edges answered by the statement's table."""

    def __init__(self, people: list[Any]) -> None:
        super().__init__(people)
        self.emails = [(p.id, f"{p.display_name.split()[1].lower()}@acme-example.com") for p in people]

    async def execute(self, stmt: Any) -> _Rows:
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        if "persons.id IN" in sql:
            return await super().execute(stmt)
        if "FROM persons" in sql:
            return _Rows([(p.id, p.display_name) for p in self.people.values()])
        if "FROM emails" in sql:
            return _Rows(self.emails)
        return _Rows([])


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_infer_orgs_hides_personal_people(who: str, outcome: str) -> None:
    from contact_ops.mcp.tools.enrichment import InferOrgsInput, infer_orgs_from_email_domains

    personal, prospect, _ = seeded()
    db = InferDB([personal, prospect])
    ctx = ctx_for(db, who, "org:write")  # type: ignore[arg-type]
    out = await infer_orgs_from_email_domains(ctx, InferOrgsInput(min_people=1))
    names = sorted(n for row in out.plan for n in row["sample_people"])
    if outcome == "denied":
        assert names == ["Pat Prospect"]
        assert out.plan[0]["people_total"] == 1
        assert out.summary["people_affected"] == 1
    else:
        assert names == ["Pat Personal", "Pat Prospect"]
        assert out.plan[0]["people_total"] == 2
