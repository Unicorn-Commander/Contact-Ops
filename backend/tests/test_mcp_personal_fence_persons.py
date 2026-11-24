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


# CNT60-R2-1: person-keyed readers


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_list_photos_fence(who: str, outcome: str) -> None:
    from contact_ops.mcp.tools.photos import ListPhotosInput, list_photos

    personal, _prospect, db = seeded()
    ctx = ctx_for(db, who, "media:read")
    out = await expect(outcome, lambda: list_photos(ctx, ListPhotosInput(person_id=personal.id)))
    if outcome == "ok":
        assert out.count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_list_voice_samples_fence(who: str, outcome: str) -> None:
    from contact_ops.mcp.tools.voice import ListVoiceSamplesInput, list_voice_samples

    personal, _prospect, db = seeded()
    ctx = ctx_for(db, who, "voice:read")
    await expect(outcome, lambda: list_voice_samples(ctx, ListVoiceSamplesInput(person_id=personal.id)))


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_list_acl_fence(who: str, outcome: str) -> None:
    from contact_ops.mcp.tools.acl import ListAclInput, list_acl

    personal, _prospect, db = seeded()
    ctx = ctx_for(db, who, "acl:read")
    await expect(
        outcome, lambda: list_acl(ctx, ListAclInput(subject_kind="person", subject_id=personal.id))
    )


@pytest.mark.asyncio
async def test_list_acl_prospect_served_to_service() -> None:
    from contact_ops.mcp.tools.acl import ListAclInput, list_acl

    _personal, prospect, db = seeded()
    out = await list_acl(
        ctx_for(db, "service", "acl:read"), ListAclInput(subject_kind="person", subject_id=prospect.id)
    )
    assert out.count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_propose_merge_fence(who: str, outcome: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from contact_ops.agents.dedup import hipaa_fence
    from contact_ops.mcp.errors import HIPAA_BLOCKED
    from contact_ops.mcp.tools import dedup_admin

    async def blocked(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(hipaa_fence, "crosses_hipaa_fence", blocked)
    personal, prospect, db = seeded()
    ctx = ctx_for(db, who, "person:write dedup:propose")
    args = dedup_admin.ProposeMergeInput(person_a_id=personal.id, person_b_id=prospect.id, reason="same")
    if outcome == "denied":
        await expect(outcome, lambda: dedup_admin._propose_merge(ctx, args))
    else:
        # Past the fence the next gate is the HIPAA check, stubbed to block.
        with pytest.raises(ToolError) as exc:
            await dedup_admin._propose_merge(ctx, args)
        assert exc.value.code == HIPAA_BLOCKED


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_match_speaker_drops_personal(who: str, outcome: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from contact_ops.mcp.tools import voice

    personal, prospect, db = seeded()

    def match(person_id: uuid.UUID) -> Any:
        return SimpleNamespace(
            person_id=person_id, sample_id=uuid.uuid4(), score=0.9, embedding_model="m"
        )

    class Svc:
        async def search(self, **_k: Any) -> list[Any]:
            return [match(personal.id), match(prospect.id)]

    monkeypatch.setattr(voice, "get_voice_service", lambda: Svc())
    ctx = ctx_for(db, who, "voice:match")
    out = await voice.match_speaker(
        ctx, voice.MatchSpeakerInput(embedding=[0.0] * 256, embedding_model="m")
    )
    names = sorted(m["person_summary"]["display_name"] for m in out.matches)
    assert names == (["Pat Prospect"] if outcome == "denied" else ["Pat Personal", "Pat Prospect"])


@pytest.mark.asyncio
@pytest.mark.parametrize("who,outcome", CASES)
async def test_list_notes_person_target_fence(who: str, outcome: str) -> None:
    from contact_ops.mcp.tools.notes import ListNotesInput, list_notes

    personal, _prospect, db = seeded()
    ctx = ctx_for(db, who, "notes:read")
    await expect(
        outcome,
        lambda: list_notes(ctx, ListNotesInput(target_type="person", target_id=str(personal.id))),
    )


