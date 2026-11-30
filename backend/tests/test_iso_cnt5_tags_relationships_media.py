"""ISO-CNT-5: tags / relationships / photo / voice writes are fenced to the person's tenant.

A caller with a real tenant-A context tries to tag, link, attach a photo to, or
attach a voice sample to a person owned by tenant B. Every add must answer
PERSON_NOT_FOUND (the ``load_person`` gate) and write nothing; the matching
update paths (untag, unlink) must likewise refuse and leave tenant B's rows
untouched.

The session connects as the postgres superuser, so the only fence is the
application gate ``load_person`` (tags / relationships / photo / voice all call
it before any write) and, for unlink, the ``tenant_visibility`` filter. Removing
that gate turns every assertion red (see REPORT.md).

CNT-ISO-FU-1a adds a positive control per refused door: tenant A running the
same call on its OWN person succeeds and writes, so a refusal cannot pass
because the door is simply broken.

Requires the testcontainers/CI Postgres (Docker); not runnable without it.
"""
# ruff: noqa: E501

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, or_, select, text

from contact_ops.mcp.errors import EDGE_NOT_FOUND, PERSON_NOT_FOUND, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import photos, relationships, tags, voice
from contact_ops.models import (
    MediaAsset,
    PersonPersonRelation,
    PersonTenantMembership,
    Photo,
    Tag,
    VoiceSample,
)

from .test_person_names import person_name_setup  # noqa: F811

_SCOPES = "tag:write relationship:write media:write voice:write"


def _ctx(tenant_id: uuid.UUID, db) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="iso-cnt-5",
        actor_chain={"sub": "iso-cnt-5"},
        human_authority="iso-cnt-5",
        db=db,
        audit_db=db,
        request_id="iso-cnt-5",
        claims={"realm_access": {"roles": ["ADMIN"]}, "scope": _SCOPES},
    )


async def _add_person_b2(db, tenant_b: uuid.UUID) -> uuid.UUID:
    pid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO persons (id, display_name, canonical_owner_tenant_id) "
            "VALUES (:id, 'Person B2', :tid)"
        ),
        {"id": pid, "tid": tenant_b},
    )
    await db.flush()
    return pid


async def _count(db, model, *conditions) -> int:
    stmt = select(func.count()).select_from(model)
    for cond in conditions:
        stmt = stmt.where(cond)
    return int(await db.scalar(stmt) or 0)


async def _add_person_a2(db, tenant_a: uuid.UUID) -> uuid.UUID:
    pid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO persons (id, display_name, canonical_owner_tenant_id) "
            "VALUES (:id, 'Person A2', :tid)"
        ),
        {"id": pid, "tid": tenant_a},
    )
    await db.flush()
    return pid


class _StubStorage:
    """Offline stand-in for the Garage storage service (CNT-ISO-FU-1a).

    The photo / voice positive controls must reach the row-writing code past
    the ``load_person`` gate; only the presigned-URL handout is stubbed, so
    the DB writes (MediaAsset + Photo / VoiceSample) stay real.
    """

    DEFAULT_PUT_TTL_SECONDS = 600

    def photo_bucket(self, slug: str) -> str:
        return f"{slug}-photos"

    def voice_bucket(self, slug: str) -> str:
        return f"{slug}-voice"

    async def presigned_put_url(self, *, bucket: str, key: str, content_type: str) -> str:
        return f"https://storage.example.com/{bucket}/{key}?sig=test"


@pytest.mark.asyncio
async def test_tag_and_untag_foreign_person_fail(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(tags, "emit_action_event", AsyncMock(return_value=None))
    foreign = _ctx(s["tenant_a"], db_session)

    assert await _count(db_session, PersonTenantMembership,
                        PersonTenantMembership.person_id == s["person_b"]) == 0

    with pytest.raises(ToolError) as exc:
        await tags.tag_person(foreign, tags.TagPersonInput(person_id=s["person_b"], tags=["vip"]))
    assert exc.value.code == PERSON_NOT_FOUND

    with pytest.raises(ToolError) as exc:
        await tags.untag_person(foreign, tags.UntagPersonInput(person_id=s["person_b"], tags=["vip"]))
    assert exc.value.code == PERSON_NOT_FOUND

    db_session.expunge_all()
    assert await _count(db_session, PersonTenantMembership,
                        PersonTenantMembership.person_id == s["person_b"]) == 0
    # No tag vocabulary row was created in tenant A for the refused write either.
    assert await _count(db_session, Tag, Tag.tenant_id == s["tenant_a"], Tag.slug == "vip") == 0


@pytest.mark.asyncio
async def test_link_relationship_foreign_person_fails(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(relationships, "emit_action_event", AsyncMock(return_value=None))
    foreign = _ctx(s["tenant_a"], db_session)

    touching = or_(
        PersonPersonRelation.from_person_id == s["person_b"],
        PersonPersonRelation.to_person_id == s["person_b"],
    )
    assert await _count(db_session, PersonPersonRelation, touching) == 0

    # tenant A may not link its own person to tenant B's person...
    with pytest.raises(ToolError) as exc:
        await relationships.link_relationship(
            foreign,
            relationships.LinkRelationshipInput(
                from_person_id=s["person_a"],
                to_person_id=s["person_b"],
                relation_type="colleague",
            ),
        )
    assert exc.value.code == PERSON_NOT_FOUND

    # ...nor link tenant B's person as the source either.
    with pytest.raises(ToolError) as exc:
        await relationships.link_relationship(
            foreign,
            relationships.LinkRelationshipInput(
                from_person_id=s["person_b"],
                to_person_id=s["person_a"],
                relation_type="colleague",
            ),
        )
    assert exc.value.code == PERSON_NOT_FOUND

    db_session.expunge_all()
    assert await _count(db_session, PersonPersonRelation, touching) == 0


@pytest.mark.asyncio
async def test_unlink_foreign_edge_fails(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(relationships, "emit_action_event", AsyncMock(return_value=None))
    owner = _ctx(s["tenant_b"], db_session)
    person_b2 = await _add_person_b2(db_session, s["tenant_b"])

    seeded = await relationships.link_relationship(
        owner,
        relationships.LinkRelationshipInput(
            from_person_id=s["person_b"], to_person_id=person_b2, relation_type="colleague"
        ),
    )
    await db_session.flush()
    edge = await db_session.get(PersonPersonRelation, seeded.edge_id)
    assert edge is not None and edge.ended_at is None
    db_session.expunge_all()

    foreign = _ctx(s["tenant_a"], db_session)
    with pytest.raises(ToolError) as exc:
        await relationships.unlink_relationship(
            foreign, relationships.UnlinkRelationshipInput(edge_id=seeded.edge_id)
        )
    assert exc.value.code == EDGE_NOT_FOUND

    db_session.expunge_all()
    after = await db_session.get(PersonPersonRelation, seeded.edge_id)
    assert after is not None
    assert after.ended_at is None  # tenant B's edge is still active


@pytest.mark.asyncio
async def test_upload_photo_foreign_person_fails(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(photos, "emit_action_event", AsyncMock(return_value=None))
    foreign = _ctx(s["tenant_a"], db_session)

    assert await _count(db_session, Photo, Photo.person_id == s["person_b"]) == 0
    with pytest.raises(ToolError) as exc:
        await photos.upload_photo(
            foreign,
            photos.UploadPhotoInput(
                person_id=s["person_b"], content_type="image/jpeg", byte_size=1024
            ),
        )
    assert exc.value.code == PERSON_NOT_FOUND

    db_session.expunge_all()
    assert await _count(db_session, Photo, Photo.person_id == s["person_b"]) == 0
    assert await _count(db_session, MediaAsset, MediaAsset.tenant_id == s["tenant_a"]) == 0


@pytest.mark.asyncio
async def test_upload_voice_sample_foreign_person_fails(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(voice, "emit_action_event", AsyncMock(return_value=None))
    foreign = _ctx(s["tenant_a"], db_session)

    assert await _count(db_session, VoiceSample, VoiceSample.person_id == s["person_b"]) == 0
    with pytest.raises(ToolError) as exc:
        await voice.upload_voice_sample(
            foreign,
            voice.UploadVoiceSampleInput(
                person_id=s["person_b"], content_type="audio/wav", byte_size=2048,
                duration_seconds=3.0,
            ),
        )
    assert exc.value.code == PERSON_NOT_FOUND

    db_session.expunge_all()
    assert await _count(db_session, VoiceSample, VoiceSample.person_id == s["person_b"]) == 0
    assert await _count(db_session, MediaAsset, MediaAsset.tenant_id == s["tenant_a"]) == 0


# ── CNT-ISO-FU-1a: positive controls on the SAME door as each refusal ───────
#
# Each refusal above must be the tenant fence, not a broken door: tenant A
# running the identical call on its OWN row succeeds and writes.


@pytest.mark.asyncio
async def test_tag_own_person_succeeds_positive_control(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(tags, "emit_action_event", AsyncMock(return_value=None))
    owner = _ctx(s["tenant_a"], db_session)

    out = await tags.tag_person(owner, tags.TagPersonInput(person_id=s["person_a"], tags=["vip"]))
    assert out.status == "applied"
    assert out.added == ["vip"]

    db_session.expunge_all()
    assert await _count(
        db_session, PersonTenantMembership,
        PersonTenantMembership.person_id == s["person_a"],
        PersonTenantMembership.tenant_id == s["tenant_a"],
    ) == 1
    assert await _count(db_session, Tag, Tag.tenant_id == s["tenant_a"], Tag.slug == "vip") == 1


@pytest.mark.asyncio
async def test_link_relationship_own_persons_succeeds_positive_control(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(relationships, "emit_action_event", AsyncMock(return_value=None))
    owner = _ctx(s["tenant_a"], db_session)
    person_a2 = await _add_person_a2(db_session, s["tenant_a"])

    seeded = await relationships.link_relationship(
        owner,
        relationships.LinkRelationshipInput(
            from_person_id=s["person_a"],
            to_person_id=person_a2,
            relation_type="colleague",
        ),
    )
    await db_session.flush()
    edge = await db_session.get(PersonPersonRelation, seeded.edge_id)
    assert edge is not None and edge.ended_at is None


@pytest.mark.asyncio
async def test_upload_photo_own_person_succeeds_positive_control(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(photos, "emit_action_event", AsyncMock(return_value=None))
    monkeypatch.setattr(photos, "get_storage_service", lambda: _StubStorage())
    owner = _ctx(s["tenant_a"], db_session)

    out = await photos.upload_photo(
        owner,
        photos.UploadPhotoInput(
            person_id=s["person_a"], content_type="image/jpeg", byte_size=1024
        ),
    )
    assert out.status == "pending_upload"

    db_session.expunge_all()
    assert await _count(db_session, Photo, Photo.person_id == s["person_a"]) == 1
    assert await _count(db_session, MediaAsset, MediaAsset.tenant_id == s["tenant_a"]) == 1


@pytest.mark.asyncio
async def test_upload_voice_sample_own_person_succeeds_positive_control(db_session, person_name_setup, monkeypatch):  # noqa: F811,E501
    s = person_name_setup
    monkeypatch.setattr(voice, "emit_action_event", AsyncMock(return_value=None))
    monkeypatch.setattr(voice, "get_storage_service", lambda: _StubStorage())
    owner = _ctx(s["tenant_a"], db_session)

    out = await voice.upload_voice_sample(
        owner,
        voice.UploadVoiceSampleInput(
            person_id=s["person_a"], content_type="audio/wav", byte_size=2048,
            duration_seconds=3.0,
        ),
    )
    assert out.status == "pending_upload"

    db_session.expunge_all()
    assert await _count(db_session, VoiceSample, VoiceSample.person_id == s["person_a"]) == 1
    assert await _count(db_session, MediaAsset, MediaAsset.tenant_id == s["tenant_a"]) == 1
