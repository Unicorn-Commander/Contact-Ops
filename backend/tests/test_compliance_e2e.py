"""End-to-end coverage for the GDPR compliance engine (P-00075).

``compliance_export.py`` and ``compliance_erasure.py`` shipped DORMANT and had
zero tests — they had never actually run end to end. This exercises them against
a real Postgres (the session-scoped testcontainer) plus fakes for the three
external data planes (Qdrant / Garage / FalkorDB), proving:

* :func:`compliance_export.export_subject_data` produces the documented Art.15
  bundle (schema stamp, person, related tables, related_counts, action_events).
* :func:`compliance_erasure.purge_person` genuinely removes a data subject from
  Postgres (person row + CASCADE children + no-cascade orphans) AND fans the
  purge out to Qdrant + Garage + FalkorDB, while anonymizing the hash-chained
  ledger IN PLACE (PII redacted, ``content_hash`` untouched).

The external planes are faked (there is no live Qdrant/Garage/FalkorDB in CI);
the service lazy-imports each getter, so patching the module attribute proves the
real call path reaches each store with the right person id / DETACH DELETE.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from contact_ops.core.config import get_settings
from contact_ops.services import compliance_erasure, compliance_export

pytestmark = pytest.mark.asyncio

_HASH = b"\x11" * 32  # deterministic content_hash so we can prove it is untouched


# ---------------------------------------------------------------------------
# Seeding helpers
# ---------------------------------------------------------------------------


async def _seed_person(db, person_id: uuid.UUID, tenant_id: uuid.UUID, name: str) -> None:
    await db.execute(
        text(
            "INSERT INTO persons (id, canonical_owner_tenant_id, merge_status, "
            "display_name, given_name, created_at, updated_at) "
            "VALUES (:id, :tid, 'canonical', :name, :given, now(), now())"
        ),
        {"id": str(person_id), "tid": str(tenant_id), "name": name, "given": name.split()[0]},
    )


async def _seed_email(db, person_id: uuid.UUID, address: str) -> None:
    await db.execute(
        text("INSERT INTO emails (person_id, address, is_primary) VALUES (:p, :a, true)"),
        {"p": str(person_id), "a": address},
    )


async def _seed_phone(db, person_id: uuid.UUID, e164: str) -> None:
    await db.execute(
        text("INSERT INTO phones (person_id, e164, is_primary) VALUES (:p, :e, true)"),
        {"p": str(person_id), "e": e164},
    )


async def _seed_note(db, person_id: uuid.UUID, tenant_id: uuid.UUID, body: str) -> None:
    await db.execute(
        text(
            "INSERT INTO notes (tenant_id, target_type, target_id, author_type, "
            "author_id, text) VALUES (:tid, 'person', :pid, 'user', 'seed', :body)"
        ),
        {"tid": str(tenant_id), "pid": str(person_id), "body": body},
    )


async def _seed_ledger_event(
    db, person_id: uuid.UUID, tenant_id: uuid.UUID, display_name: str
) -> uuid.UUID:
    """Append one action_event carrying PII in actor + payload, keyed to person."""
    event_id = uuid.uuid4()
    await db.execute(
        text(
            """
            INSERT INTO action_event (
                event_id, event_type, tenant_id, aggregate_type, aggregate_id,
                affected_ids, payload, actor, actor_type, status, content_hash
            ) VALUES (
                :eid, 'person.update', :tid, 'person', :pid,
                ARRAY[:pid]::uuid[],
                CAST(:payload AS jsonb), CAST(:actor AS jsonb),
                'external_system', 'applied', :hash
            )
            """
        ),
        {
            "eid": event_id,
            "tid": str(tenant_id),
            "pid": str(person_id),
            "payload": (
                '{"before": {"display_name": "' + display_name + '"}, '
                '"after": {"display_name": "' + display_name + ' (edited)"}}'
            ),
            "actor": '{"sub": "user-123", "display_name": "' + display_name + '"}',
            "hash": _HASH,
        },
    )
    return event_id


# ---------------------------------------------------------------------------
# External-plane fakes (record the calls the purge fans out)
# ---------------------------------------------------------------------------


class _FakeVoiceService:
    def __init__(self) -> None:
        self.deleted_person_ids: list[uuid.UUID] = []

    async def delete_by_person_id(self, *, person_id: uuid.UUID) -> int:
        self.deleted_person_ids.append(person_id)
        return 3  # pretend three voice points existed


class _FakeStorageService:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []
        # bucket -> set of object keys present before the erasure runs.
        self.objects: dict[str, set[str]] = {}

    def photo_bucket(self, tenant_slug: str) -> str:
        return f"contact-ops-photos-{tenant_slug}"

    def voice_bucket(self, tenant_slug: str) -> str:
        return f"contact-ops-voice-samples-{tenant_slug}"

    async def list_keys(self, *, bucket: str, prefix: str) -> list[str]:
        return sorted(k for k in self.objects.get(bucket, set()) if k.startswith(prefix))

    async def delete(self, *, bucket: str, key: str) -> None:
        self.deleted.append((bucket, key))
        self.objects.get(bucket, set()).discard(key)


class _FakeFalkorClient:
    calls: list[tuple[str, dict]] = []
    closed: bool = False

    def __init__(self, *args, **kwargs) -> None:  # noqa: D401 - test double
        pass

    async def query(self, graph, cypher, params, **kwargs):
        type(self).calls.append((cypher, params))
        return None

    async def close(self) -> None:
        type(self).closed = True


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_export_subject_data_produces_documented_bundle(db_session, seeded_tenants):
    """export_subject_data emits the Art.15 bundle with person + related + counts."""
    tid = seeded_tenants["non_hipaa"]
    pid = uuid.uuid4()
    await _seed_person(db_session, pid, tid, "Jane Exportable")
    await _seed_email(db_session, pid, "REMOVED")
    await _seed_phone(db_session, pid, "+15550009999")
    await _seed_note(db_session, pid, tid, "met at conference")
    await _seed_ledger_event(db_session, pid, tid, "Jane Exportable")
    await db_session.commit()

    result = await compliance_export.export_subject_data(
        db_session, tid, pid, settings=get_settings()
    )

    # ENV=test => local-fs storage backend => the service inlines the doc.
    assert "inline" in result, result
    doc = result["inline"]

    assert doc["schema"] == compliance_export.EXPORT_SCHEMA_VERSION
    assert doc["export_kind"] == "subject"
    assert doc["subject"] == {"person_id": str(pid), "not_found": False}
    assert doc["person"]["display_name"] == "Jane Exportable"

    related = doc["related"]
    assert [e["address"] for e in related["emails"]] == ["REMOVED"]
    assert [p["e164"] for p in related["phones"]] == ["+15550009999"]
    assert [n["text"] for n in related["notes"]] == ["met at conference"]
    assert len(related["action_events"]) == 1

    counts = doc["summary"]["related_counts"]
    assert counts["emails"] == 1
    assert counts["phones"] == 1
    assert counts["notes"] == 1
    assert counts["action_events"] == 1
    assert "GDPR Art.15" in doc["legal_basis"]


async def test_export_subject_missing_person_flags_not_found(db_session, seeded_tenants):
    """A subject with no row still yields a well-formed bundle flagged not_found."""
    tid = seeded_tenants["non_hipaa"]
    ghost = uuid.uuid4()

    result = await compliance_export.export_subject_data(
        db_session, tid, ghost, settings=get_settings()
    )
    doc = result["inline"]
    assert doc["subject"] == {"person_id": str(ghost), "not_found": True}
    assert doc["person"] is None


async def test_purge_person_end_to_end_all_stores(db_session, seeded_tenants, monkeypatch):
    """purge_person removes the subject from Postgres + Qdrant + Garage + FalkorDB."""
    tid = seeded_tenants["non_hipaa"]
    pid = uuid.uuid4()
    await _seed_person(db_session, pid, tid, "John Erasable")
    await _seed_email(db_session, pid, "REMOVED")
    await _seed_phone(db_session, pid, "+15551110000")
    await _seed_note(db_session, pid, tid, "sensitive detail")
    event_id = await _seed_ledger_event(db_session, pid, tid, "John Erasable")
    await db_session.commit()

    # Wire fakes into the three external planes the purge lazy-imports.
    fake_voice = _FakeVoiceService()
    fake_storage = _FakeStorageService()
    photo_bucket = "contact-ops-photos-non-hipaa-org"
    # Two photo objects under the person's prefix (the real key shape from
    # mcp/tools/photos.py: {person_id}/{asset_id}.{ext}).
    fake_storage.objects[photo_bucket] = {
        f"{pid}/aaaa1111-0000-0000-0000-000000000001.jpg",
        f"{pid}/bbbb2222-0000-0000-0000-000000000002.png",
    }
    # One voice sample object too (mcp/tools/voice.py: same key shape, in the
    # tenant's voice bucket), and another person's objects in both buckets.
    voice_bucket = "contact-ops-voice-samples-non-hipaa-org"
    other = uuid.uuid4()
    fake_storage.objects[voice_bucket] = {
        f"{pid}/cccc3333-0000-0000-0000-000000000003.wav",
        f"{other}/eeee5555-0000-0000-0000-000000000005.wav",
    }
    fake_storage.objects[photo_bucket].add(f"{other}/dddd4444-0000-0000-0000-000000000004.jpg")
    _FakeFalkorClient.calls = []
    _FakeFalkorClient.closed = False
    monkeypatch.setattr(
        "contact_ops.services.qdrant_voice.get_voice_service", lambda: fake_voice
    )
    monkeypatch.setattr(
        "contact_ops.services.storage.get_storage_service", lambda: fake_storage
    )
    monkeypatch.setattr(
        "contact_ops.agents.graph_sync.falkordb_client.FalkorDBGraphClient",
        _FakeFalkorClient,
    )

    summary = await compliance_erasure.purge_person(db_session, str(tid), str(pid))
    # R2-1: purge_person is SQL-only; the external purge is the caller's job,
    # run after the (outer) commit. Here we run it immediately for the e2e path.
    external = await compliance_erasure._purge_external_best_effort(
        db_session, str(tid), str(pid)
    )

    # --- Postgres: the subject and its children are gone ---------------------
    assert await db_session.scalar(
        text("SELECT count(*) FROM persons WHERE id = :p"), {"p": str(pid)}
    ) == 0
    assert await db_session.scalar(
        text("SELECT count(*) FROM emails WHERE person_id = :p"), {"p": str(pid)}
    ) == 0
    assert await db_session.scalar(
        text("SELECT count(*) FROM phones WHERE person_id = :p"), {"p": str(pid)}
    ) == 0
    assert await db_session.scalar(
        text("SELECT count(*) FROM notes WHERE target_type='person' AND target_id=:p"),
        {"p": str(pid)},
    ) == 0
    assert summary["cascade_summary"]["persons"] == 1
    assert summary["cascade_summary"]["emails"] == 1
    assert summary["cascade_summary"]["notes"] == 1

    # --- Ledger: anonymized IN PLACE, content_hash untouched -----------------
    assert summary["ledger_anonymized"] == 1
    row = (
        await db_session.execute(
            text(
                "SELECT actor, payload, content_hash FROM action_event "
                "WHERE event_id = :e"
            ),
            {"e": str(event_id)},
        )
    ).first()
    assert row is not None, "ledger row must survive erasure (never deleted)"
    actor, payload, content_hash = row
    pseudonym = compliance_erasure._pseudonym(str(pid))
    assert actor["display_name"] == pseudonym
    assert actor["sub"] == "user-123"  # non-PII key preserved
    assert payload["before"]["display_name"] == pseudonym
    assert payload["after"]["display_name"] == pseudonym
    assert "John Erasable" not in str(actor) + str(payload)
    assert bytes(content_hash) == _HASH  # hash-chain link deliberately preserved

    # --- Qdrant / Garage / FalkorDB: the purge reached each plane ------------
    assert fake_voice.deleted_person_ids == [pid]
    assert external["qdrant"] == {"deleted_points": 3}

    # F90: every object under the person's photo prefix is purged, and the
    # count is recorded in the erasure receipt.
    assert external["garage"]["buckets_touched"] == [photo_bucket, voice_bucket]
    assert external["garage"]["objects_deleted"] == 3
    # Round 2: a clean purge carries no error marker and no failed count.
    assert external["garage"]["objects_failed"] == 0
    assert "error" not in external["garage"]
    assert sorted(fake_storage.deleted) == [
        (photo_bucket, f"{pid}/aaaa1111-0000-0000-0000-000000000001.jpg"),
        (photo_bucket, f"{pid}/bbbb2222-0000-0000-0000-000000000002.png"),
        (voice_bucket, f"{pid}/cccc3333-0000-0000-0000-000000000003.wav"),
    ]
    # Only the subject's objects went: the other person's are untouched.
    assert fake_storage.objects[photo_bucket] == {
        f"{other}/dddd4444-0000-0000-0000-000000000004.jpg"
    }
    assert fake_storage.objects[voice_bucket] == {
        f"{other}/eeee5555-0000-0000-0000-000000000005.wav"
    }

    assert _FakeFalkorClient.closed is True
    assert len(_FakeFalkorClient.calls) == 1
    cypher, params = _FakeFalkorClient.calls[0]
    assert "DETACH DELETE" in cypher
    assert params == {"pid": str(pid)}
    assert external["falkordb"] == {"node_purged": True}

    # A fresh, un-redacted erasure event was appended to the ledger.
    assert await db_session.scalar(
        text(
            "SELECT count(*) FROM action_event "
            "WHERE aggregate_id = :p AND event_type = 'person.erase'"
        ),
        {"p": str(pid)},
    ) == 1


# ---------------------------------------------------------------------------
# Round 2 finding 1: an erasure that left objects behind never reads as clean
# ---------------------------------------------------------------------------

_SIGNED_URL_SECRET = "X-Amz-Signature=deadbeefSIGNATURE"


class _ListFailsStorage(_FakeStorageService):
    """The store refuses the listing (down, or it rejects the signed request)."""

    async def list_keys(self, *, bucket: str, prefix: str) -> list[str]:
        raise RuntimeError(
            f"403 for url https://garage.internal.test/{bucket}/?list-type=2&{_SIGNED_URL_SECRET}"
        )


class _OneDeleteFailsStorage(_FakeStorageService):
    """Deleting one particular object fails; the others succeed."""

    def __init__(self, failing_suffix: str) -> None:
        super().__init__()
        self.failing_suffix = failing_suffix

    async def delete(self, *, bucket: str, key: str) -> None:
        if key.endswith(self.failing_suffix):
            raise RuntimeError(
                f"500 for url https://garage.internal.test/{bucket}/{key}?{_SIGNED_URL_SECRET}"
            )
        await super().delete(bucket=bucket, key=key)


class _ListingIgnoresPrefixStorage(_FakeStorageService):
    """A broken listing: it returns the whole bucket, other people included."""

    async def list_keys(self, *, bucket: str, prefix: str) -> list[str]:
        return sorted(self.objects.get(bucket, set()))


def _wire_external_fakes(monkeypatch, storage) -> None:
    _FakeFalkorClient.calls = []
    _FakeFalkorClient.closed = False
    monkeypatch.setattr(
        "contact_ops.services.qdrant_voice.get_voice_service", lambda: _FakeVoiceService()
    )
    monkeypatch.setattr("contact_ops.services.storage.get_storage_service", lambda: storage)
    monkeypatch.setattr(
        "contact_ops.agents.graph_sync.falkordb_client.FalkorDBGraphClient",
        _FakeFalkorClient,
    )


_PHOTO_BUCKET = "contact-ops-photos-non-hipaa-org"
_VOICE_BUCKET = "contact-ops-voice-samples-non-hipaa-org"


async def test_purge_person_list_failure_is_not_a_clean_receipt(
    db_session, seeded_tenants, monkeypatch
):
    """The store refuses the listing: nothing was purged there, so the receipt
    must say so and the failure must be logged. (It used to read
    buckets_touched=[bucket], objects_deleted=0 with no log line.)"""
    from structlog.testing import capture_logs

    tid = seeded_tenants["non_hipaa"]
    pid = uuid.uuid4()
    await _seed_person(db_session, pid, tid, "Photo Survivor")
    await db_session.commit()
    storage = _ListFailsStorage()
    storage.objects[_PHOTO_BUCKET] = {f"{pid}/aaaa1111-0000-0000-0000-000000000001.jpg"}
    _wire_external_fakes(monkeypatch, storage)

    summary = await compliance_erasure.purge_person(db_session, str(tid), str(pid))
    with capture_logs() as logs:
        external = await compliance_erasure._purge_external_best_effort(
            db_session, str(tid), str(pid)
        )

    garage = external["garage"]
    assert garage["error"] == "external_purge_failed"
    assert garage["buckets_list_failed"] == [_PHOTO_BUCKET, _VOICE_BUCKET]
    assert garage["buckets_touched"] == []
    assert garage["objects_deleted"] == 0
    assert storage.deleted == []
    # ERR-CNT-2 still holds: no raw detail in the answer.
    assert "garage.internal.test" not in str(external)
    # The failure is in the log, with the signed URL's query redacted.
    failed = [x for x in logs if x.get("event") == "compliance.purge_external.garage_list_failed"]
    assert [x["bucket"] for x in failed] == [_PHOTO_BUCKET, _VOICE_BUCKET]
    assert failed[0]["person_id"] == str(pid)
    assert failed[0]["error_class"] == "RuntimeError"
    assert "SIGNATURE" not in str(failed[0])
    # The other planes still ran, and the legal purge itself still succeeded.
    assert external["qdrant"] == {"deleted_points": 3}
    assert summary["cascade_summary"]["persons"] == 1
    assert _FakeFalkorClient.closed is True


async def test_purge_person_counts_and_logs_a_failed_object_delete(
    db_session, seeded_tenants, monkeypatch
):
    from structlog.testing import capture_logs

    tid = seeded_tenants["non_hipaa"]
    pid = uuid.uuid4()
    await _seed_person(db_session, pid, tid, "Half Purged")
    await db_session.commit()
    storage = _OneDeleteFailsStorage("0002.png")
    stuck = f"{pid}/bbbb2222-0000-0000-0000-000000000002.png"
    storage.objects[_PHOTO_BUCKET] = {
        f"{pid}/aaaa1111-0000-0000-0000-000000000001.jpg",
        stuck,
        f"{pid}/cccc3333-0000-0000-0000-000000000003.jpg",
    }
    _wire_external_fakes(monkeypatch, storage)

    await compliance_erasure.purge_person(db_session, str(tid), str(pid))
    with capture_logs() as logs:
        external = await compliance_erasure._purge_external_best_effort(
            db_session, str(tid), str(pid)
        )

    garage = external["garage"]
    # The loop went on past the failure, and the receipt is not clean.
    assert garage["objects_deleted"] == 2
    assert garage["objects_failed"] == 1
    assert garage["error"] == "external_purge_failed"
    assert garage["buckets_touched"] == [_PHOTO_BUCKET, _VOICE_BUCKET]
    assert garage["buckets_list_failed"] == []
    assert storage.objects[_PHOTO_BUCKET] == {stuck}
    failed = [
        x for x in logs if x.get("event") == "compliance.purge_external.garage_delete_failed"
    ]
    assert [x["key"] for x in failed] == [stuck]
    assert "SIGNATURE" not in str(failed)


async def test_purge_person_never_deletes_a_key_outside_the_person_prefix(
    db_session, seeded_tenants, monkeypatch
):
    """Defence in depth on the delete loop: if the listing hands back another
    person's object, it is not deleted, and the receipt is not clean."""
    tid = seeded_tenants["non_hipaa"]
    pid = uuid.uuid4()
    other = uuid.uuid4()
    await _seed_person(db_session, pid, tid, "Prefix Owner")
    await db_session.commit()
    storage = _ListingIgnoresPrefixStorage()
    mine = f"{pid}/aaaa1111-0000-0000-0000-000000000001.jpg"
    theirs = f"{other}/dddd4444-0000-0000-0000-000000000004.jpg"
    storage.objects[_PHOTO_BUCKET] = {mine, theirs}
    _wire_external_fakes(monkeypatch, storage)

    await compliance_erasure.purge_person(db_session, str(tid), str(pid))
    external = await compliance_erasure._purge_external_best_effort(
        db_session, str(tid), str(pid)
    )

    garage = external["garage"]
    assert storage.deleted == [(_PHOTO_BUCKET, mine)]
    assert storage.objects[_PHOTO_BUCKET] == {theirs}
    assert garage["objects_deleted"] == 1
    assert garage["objects_failed"] == 1
    assert garage["error"] == "external_purge_failed"
