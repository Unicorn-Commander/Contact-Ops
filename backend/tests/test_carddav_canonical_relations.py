"""CardDAV canonical load hydrates person_person_relation correctly.

Regression for CNT-CARDDAV-REL-1: load_canonical_from_person joined on
PersonPersonRelation.related_person_id / filtered on subject_person_id,
neither of which exists on the model (the real columns are to_person_id
and from_person_id). Building that query raised AttributeError for every
person, so every CardDAV read through load_canonical_from_person failed.

Runs against the suite's Alembic-migrated Postgres (db_session).
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from contact_ops.carddav.addressbook import load_canonical_from_person
from contact_ops.carddav.vcard_serialize import serialize_canonical_to_vcard
from contact_ops.models import Person, PersonPersonRelation
from contact_ops.models.enums import RelationType

TENANT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c4")


async def _seed_tenant(db_session) -> None:
    await db_session.execute(
        text(
            """
            INSERT INTO tenants (id, slug, kind, display_name, owner_user_id,
                qdrant_namespace, garage_bucket_prefix)
            VALUES (:id, 'carddav-rel-test', 'personal', 'CardDAV Rel Test', :id,
                'carddav-rel-test', 'carddav-rel-test')
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {"id": TENANT_ID},
    )
    await db_session.flush()


async def _make_person(db_session, *, name: str, vcard_uid: str) -> Person:
    person = Person(
        id=uuid.uuid4(),
        display_name=name,
        given_name=name,
        canonical_owner_tenant_id=TENANT_ID,
        vcard_uid=vcard_uid,
    )
    db_session.add(person)
    await db_session.flush()
    return person


async def test_load_canonical_with_relation_does_not_raise(db_session) -> None:
    await _seed_tenant(db_session)
    subject = await _make_person(db_session, name="Grace Hopper", vcard_uid="urn:uuid:grace-hopper")
    related = await _make_person(
        db_session, name="Katherine Johnson", vcard_uid="urn:uuid:katherine-johnson"
    )
    lonely = await _make_person(
        db_session, name="Alan Turing", vcard_uid="urn:uuid:alan-turing"
    )

    db_session.add(
        PersonPersonRelation(
            from_person_id=subject.id,
            to_person_id=related.id,
            relation_type=RelationType.friend_of,
            inverse_relation_type=RelationType.friend_of,
            tenant_visibility=TENANT_ID,
        )
    )
    await db_session.flush()

    canonical = await load_canonical_from_person(
        db_session, person_id=subject.id, tenant_id=TENANT_ID
    )
    assert canonical is not None
    assert len(canonical.related) == 1
    assert canonical.related[0].related_uid == related.vcard_uid
    assert canonical.related[0].type == "friend_of"

    vcard = serialize_canonical_to_vcard(canonical)
    assert related.vcard_uid in vcard
    assert "RELATED" in vcard

    lonely_canonical = await load_canonical_from_person(
        db_session, person_id=lonely.id, tenant_id=TENANT_ID
    )
    assert lonely_canonical is not None
    assert lonely_canonical.related == []
