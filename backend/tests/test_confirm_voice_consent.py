"""CNT-SEC-4: confirm_voice_upload must verify consent token before Qdrant write.

Before this fix, confirm_voice_upload wrote speaker embeddings to Qdrant without
any consent check. A STAFF caller with media:write + voice:write could confirm
any voice sample (including one for a person who never consented) and have their
embedding indexed in Qdrant, enabling voice matching without consent.

The fix reuses the enroll_voice consent flow:
  1. verify the consent token (signature + exp + aud)
  2. check the token's person_id matches the sample's person_id
  3. load the VoiceConsent row and check it's active
  4. atomically claim the jti in voice_consent_jti_used (single-use)

These tests verify the consent verification gate fires before any Qdrant write.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

import contact_ops.mcp.tools.voice as voice_mod
from contact_ops.core.config import get_settings
from contact_ops.mcp.errors import ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools.voice import (
    CONSENT_TOKEN_INVALID,
    ConfirmVoiceUploadInput,
    _verify_and_claim_consent,
    confirm_voice_upload,
)
from contact_ops.services.voice_consent import (
    CONSENT_TOKEN_AUDIENCE,
    CURRENT_CONSENT_TEXT_VERSION,
    MIN_CONSENT_TOKEN_SECRET_BYTES,
    ConsentTokenSecretError,
    VoiceConsentService,
    get_voice_consent_service,
    reset_voice_consent_service,
)

# Test-only secret (not a real one). The service refuses to issue or verify
# consent tokens when VOICE_CONSENT_JWT_SECRET is unset or shorter than
# MIN_CONSENT_TOKEN_SECRET_BYTES, so every test in this file that mints or
# verifies a token needs the env var set to a valid value. The autouse
# fixture below provides it; the fail-closed behaviour itself is covered by
# test_consent_token_fail_closed_without_secret.
_TEST_SECRET = "test-voice-consent-secret-not-a-real-value-0123456789"
assert len(_TEST_SECRET.encode("utf-8")) >= MIN_CONSENT_TOKEN_SECRET_BYTES


@pytest.fixture(autouse=True)
def _voice_consent_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give this module a test-only consent secret.

    The service reads the secret from Settings on first use and caches it on
    the service singleton, so each test patches the attribute on the EXISTING
    Settings singleton (monkeypatch restores it afterwards) and resets the
    service singleton so no earlier test's cached secret leaks in.

    Never call ``get_settings.cache_clear()`` here: the JWT middleware holds
    the Settings instance it was built with, so a cleared cache hands later
    tests a different object and their ``STANDALONE_MODE = True`` never
    reaches the middleware (CNT56-R5-1: nine /mcp tests got 401).
    """
    reset_voice_consent_service()
    monkeypatch.setattr(get_settings(), "VOICE_CONSENT_JWT_SECRET", _TEST_SECRET)
    yield
    reset_voice_consent_service()


TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
PERSON_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
SAMPLE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")


def _ctx(scopes: str = "media:write voice:write consent:write") -> MCPContext:
    return MCPContext(
        tenant_id=TENANT_ID,
        user_id="u1",
        actor_chain={"sub": "u1"},
        human_authority="u1",
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test",
        claims={
            "sub": "u1",
            "uc_uid": "u1",
            "tenant_id": str(TENANT_ID),
            "realm_access": {"roles": ["STAFF"]},
            "scope": scopes,
        },
    )


def test_confirm_input_requires_consent_token() -> None:
    """ConfirmVoiceUploadInput must include a non-empty consent_token."""
    with pytest.raises(ValueError):
        ConfirmVoiceUploadInput(
            voice_sample_id=SAMPLE_ID,
            sha256_hex="a" * 64,
        )
    ok = ConfirmVoiceUploadInput(
        voice_sample_id=SAMPLE_ID,
        sha256_hex="a" * 64,
        consent_token="valid-token",
    )
    assert ok.consent_token == "valid-token"


def test_consent_token_invalid_error_code_exists() -> None:
    """The CONSENT_TOKEN_INVALID error code is defined."""
    assert CONSENT_TOKEN_INVALID == "CONSENT_TOKEN_INVALID"


@pytest.mark.asyncio
async def test_verify_and_claim_consent_rejects_invalid_token(db_session) -> None:
    """A garbage (unparseable) token is rejected with CONSENT_TOKEN_INVALID."""
    ctx = _ctx_db(db_session)
    with pytest.raises(ToolError) as exc:
        await _verify_and_claim_consent(ctx, PERSON_ID, "garbage-token")
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "verification failed" in exc.value.message


@pytest.mark.asyncio
async def test_verify_and_claim_consent_rejects_person_mismatch(db_session) -> None:
    """A token for person A cannot be used to confirm a sample for person B."""
    ctx = _ctx_db(db_session)

    from contact_ops.services.voice_consent import VoiceConsentService

    class _MismatchService(VoiceConsentService):
        def verify_consent_token(self, token: str) -> dict:
            return {
                "person_id": str(uuid.uuid4()),  # different person
                "jti": str(uuid.uuid4()),
            }

    original = voice_mod.get_voice_consent_service
    voice_mod.get_voice_consent_service = lambda: _MismatchService()
    try:
        with pytest.raises(ToolError) as exc:
            await _verify_and_claim_consent(ctx, PERSON_ID, "token-for-other-person")
        assert exc.value.code == CONSENT_TOKEN_INVALID
        assert "person_id" in exc.value.message
    finally:
        voice_mod.get_voice_consent_service = original


@pytest.mark.asyncio
async def test_verify_and_claim_consent_rejects_missing_jti(db_session) -> None:
    """A token without a jti claim is rejected."""
    ctx = _ctx_db(db_session)

    from contact_ops.services.voice_consent import VoiceConsentService

    class _NoJtiService(VoiceConsentService):
        def verify_consent_token(self, token: str) -> dict:
            return {
                "person_id": str(PERSON_ID),
                # no jti
            }

    original = voice_mod.get_voice_consent_service
    voice_mod.get_voice_consent_service = lambda: _NoJtiService()
    try:
        with pytest.raises(ToolError) as exc:
            await _verify_and_claim_consent(ctx, PERSON_ID, "token-no-jti")
        assert exc.value.code == CONSENT_TOKEN_INVALID
        assert "jti" in exc.value.message
    finally:
        voice_mod.get_voice_consent_service = original


def _async_fake_event(event_id: uuid.UUID):
    async def _fake(*args, **kwargs) -> uuid.UUID:
        return event_id

    return _fake


def _ctx_db(db_session) -> MCPContext:
    """Context with a real db session (no db=None fakes, which would abort
    the shared session event loop and break later DB-backed tests)."""
    return MCPContext(
        tenant_id=TENANT_ID,
        user_id="u1",
        actor_chain={"sub": "u1"},
        human_authority="u1",
        db=db_session,
        audit_db=db_session,
        request_id="test",
        claims={
            "sub": "u1",
            "uc_uid": "u1",
            "tenant_id": str(TENANT_ID),
            "realm_access": {"roles": ["STAFF"]},
            "scope": "media:write voice:write consent:write",
        },
    )


@pytest.mark.asyncio
async def test_confirm_voice_upload_rejects_without_consent_scope(
    db_session,
) -> None:
    """STAFF without consent:write cannot confirm a voice upload."""
    req = ConfirmVoiceUploadInput(
        voice_sample_id=SAMPLE_ID,
        sha256_hex="a" * 64,
        consent_token="dummy",
    )
    ctx = _ctx_db(db_session)
    ctx.claims["scope"] = "media:write voice:write"
    with pytest.raises(ToolError) as exc:
        await confirm_voice_upload(ctx, req)
    assert exc.value.code == "INSUFFICIENT_SCOPE"
    assert "consent:write" in exc.value.message


# ---------------------------------------------------------------------------
# CNT56-R3-4: DB-backed consent tests against a real Postgres.
#
# The confirm path shares the single-use voice_consent_jti_used table with
# enroll_voice. These tests exercise the actual _verify_and_claim_consent
# helper (token verification + consent-row load + atomic jti claim) and the
# full confirm_voice_upload handler against a real database: happy path,
# jti replay, revoked consent, other-tenant token, expired token, and the
# shared-jti interaction. The VOICE_CONSENT_JWT_SECRET env var must be set
# (>= 32 bytes) for these to pass; the autouse _voice_consent_secret fixture
# in this module provides it.
#
# All async tests in this module use a real db_session (no db=None fakes).
# A db=None async test that raises mid-call aborts the shared session event
# loop and breaks every subsequent DB-backed test in the file, so the
# personless-sample check below also uses a real (personless) sample.
# ---------------------------------------------------------------------------


async def _seed_person(
    db_session, person_id: uuid.UUID, tenant_id: uuid.UUID
) -> None:
    await db_session.execute(
        text(
            """
            INSERT INTO persons (id, canonical_owner_tenant_id, merge_status,
                                 display_name, given_name, family_name,
                                 created_at, updated_at)
            VALUES (:id, :tid, 'canonical', :name, 'Test', 'Subject', now(), now())
            """
        ),
        {"id": str(person_id), "tid": str(tenant_id), "name": "Test Subject"},
    )


async def _seed_asset_sample(
    db_session,
    *,
    sample_id: uuid.UUID,
    asset_id: uuid.UUID,
    person_id: uuid.UUID,
    tenant_id: uuid.UUID,
) -> None:
    await db_session.execute(
        text(
            """
            INSERT INTO media_assets (id, tenant_id, bucket, object_key,
                content_type, byte_size, sha256, kind, created_at)
            VALUES (:id, :tid, 'voice-test', :key, 'audio/wav', 1024,
                :sha, 'voice', now())
            """
        ),
        {
            "id": str(asset_id),
            "tid": str(tenant_id),
            "key": f"{person_id}/{asset_id}.wav",
            "sha": bytes(32),
        },
    )
    await db_session.execute(
        text(
            """
            INSERT INTO voice_samples (id, asset_id, person_id, embedding,
                embedding_model, duration_seconds, captured_at)
            VALUES (:id, :aid, :pid,
                (SELECT array_agg(x) FROM generate_series(1, 256) g(x)),
                'parakeet-tdt-1.1b-speaker-256d', 1.0, now())
            """
        ),
        {"id": str(sample_id), "aid": str(asset_id), "pid": str(person_id)},
    )


async def _seed_consent(
    db_session,
    *,
    consent_id: uuid.UUID,
    person_id: uuid.UUID,
    tenant_id: uuid.UUID,
    revoked: bool = False,
    version: str = CURRENT_CONSENT_TEXT_VERSION,
) -> None:
    await db_session.execute(
        text(
            """
            INSERT INTO voice_consent (id, person_id, tenant_id,
                consent_granted_at, consent_revoked_at, consent_text_version,
                consent_method)
            VALUES (:id, :pid, :tid, now(), :revoked, :version, 'api')
            """
        ),
        {
            "id": str(consent_id),
            "pid": str(person_id),
            "tid": str(tenant_id),
            "revoked": datetime.now(UTC) if revoked else None,
            "version": version,
        },
    )


def _issue_token(
    *,
    consent_id: uuid.UUID,
    person_id: uuid.UUID,
    tenant_id: uuid.UUID,
    version: str = CURRENT_CONSENT_TEXT_VERSION,
    ttl_seconds: int | None = 300,
    secret: str | None = _TEST_SECRET,
) -> str:
    import jwt as _pyjwt

    now = datetime.now(UTC)
    payload = {
        "jti": str(consent_id),
        "person_id": str(person_id),
        "tenant_id": str(tenant_id),
        "consent_text_version": version,
        "voice_consent": True,
        "aud": CONSENT_TOKEN_AUDIENCE,
        "iat": now,
        "exp": now + timedelta(seconds=ttl_seconds),
    }
    return _pyjwt.encode(payload, secret, algorithm="HS256")


def _db_ctx(
    db_session, tenant_id: uuid.UUID, scopes: str = "media:write voice:write consent:write"
) -> MCPContext:
    return MCPContext(
        tenant_id=tenant_id,
        user_id="u1",
        actor_chain={"sub": "u1"},
        human_authority="u1",
        db=db_session,
        audit_db=db_session,
        request_id="test",
        claims={
            "sub": "u1",
            "uc_uid": "u1",
            "tenant_id": str(tenant_id),
            "realm_access": {"roles": ["STAFF"]},
            "scope": scopes,
        },
    )


@pytest.mark.asyncio
async def test_confirm_voice_upload_rejects_personless_sample(
    db_session, seeded_tenants
) -> None:
    """CNT56-R3-1: a sample without a person is refused, fail-closed.

    The consent token proves consent for a specific person; a personless
    sample has no subject to verify against. The handler must raise
    CONSENT_TOKEN_INVALID (not VOICE_SAMPLE_NOT_FOUND) before any consent
    verification or Qdrant write.
    """
    tenant_id = seeded_tenants["non_hipaa"]
    sample_id = uuid.uuid4()
    asset_id = uuid.uuid4()
    # An asset + sample with person_id NULL (person FK is SET NULL, nullable).
    await db_session.execute(
        text(
            """
            INSERT INTO media_assets (id, tenant_id, bucket, object_key,
                content_type, byte_size, sha256, kind, created_at)
            VALUES (:id, :tid, 'voice-test', :key, 'audio/wav', 1024,
                :sha, 'voice', now())
            """
        ),
        {
            "id": str(asset_id),
            "tid": str(tenant_id),
            "key": f"{asset_id}.wav",
            "sha": bytes(32),
        },
    )
    await db_session.execute(
        text(
            """
            INSERT INTO voice_samples (id, asset_id, person_id, embedding,
                embedding_model, duration_seconds, captured_at)
            VALUES (:id, :aid, NULL,
                (SELECT array_agg(x) FROM generate_series(1, 256) g(x)),
                'parakeet-tdt-1.1b-speaker-256d', 1.0, now())
            """
        ),
        {"id": str(sample_id), "aid": str(asset_id)},
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    req = ConfirmVoiceUploadInput(
        voice_sample_id=sample_id,
        sha256_hex="a" * 64,
        consent_token="dummy-token",
    )
    with pytest.raises(ToolError) as exc:
        await confirm_voice_upload(ctx, req)
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "no person" in exc.value.message


@pytest.mark.asyncio
async def test_consent_happy_path_claims_jti(
    db_session, seeded_tenants
) -> None:
    """A valid, unrevoked, same-tenant token is accepted and the jti is
    claimed exactly once (visible in voice_consent_jti_used)."""
    tenant_id = seeded_tenants["non_hipaa"]
    person_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id, person_id=person_id, tenant_id=tenant_id
    )
    await _verify_and_claim_consent(ctx, person_id, token)

    used = await db_session.scalar(
        text("SELECT 1 FROM voice_consent_jti_used WHERE jti = :j"),
        {"j": str(consent_id)},
    )
    assert used == 1, "jti must be claimed exactly once on the happy path"


@pytest.mark.asyncio
async def test_consent_replay_rejected(
    db_session, seeded_tenants
) -> None:
    """Re-using a token whose jti was already claimed is refused with
    CONSENT_TOKEN_INVALID (single-use)."""
    tenant_id = seeded_tenants["non_hipaa"]
    person_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id, person_id=person_id, tenant_id=tenant_id
    )
    await _verify_and_claim_consent(ctx, person_id, token)

    with pytest.raises(ToolError) as exc:
        await _verify_and_claim_consent(ctx, person_id, token)
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "already been used" in exc.value.message


@pytest.mark.asyncio
async def test_consent_revoked_rejected(
    db_session, seeded_tenants
) -> None:
    """A token for a consent row that has been revoked is refused."""
    tenant_id = seeded_tenants["non_hipaa"]
    person_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
        revoked=True,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id, person_id=person_id, tenant_id=tenant_id
    )
    with pytest.raises(ToolError) as exc:
        await _verify_and_claim_consent(ctx, person_id, token)
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "active consent" in exc.value.message

    # Nothing may be claimed for a revoked consent.
    used = await db_session.scalar(
        text("SELECT 1 FROM voice_consent_jti_used WHERE jti = :j"),
        {"j": str(consent_id)},
    )
    assert used is None


@pytest.mark.asyncio
async def test_consent_other_tenant_rejected(
    db_session, seeded_tenants
) -> None:
    """A token whose tenant_id differs from the caller's tenant is refused,
    and no jti is claimed."""
    tenant_id = seeded_tenants["non_hipaa"]
    other_tenant_id = seeded_tenants["hipaa"]
    person_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=other_tenant_id,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id, person_id=person_id, tenant_id=other_tenant_id
    )
    with pytest.raises(ToolError) as exc:
        await _verify_and_claim_consent(ctx, person_id, token)
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "active consent" in exc.value.message

    used = await db_session.scalar(
        text("SELECT 1 FROM voice_consent_jti_used WHERE jti = :j"),
        {"j": str(consent_id)},
    )
    assert used is None


@pytest.mark.asyncio
async def test_consent_expired_rejected(
    db_session, seeded_tenants
) -> None:
    """An expired token is refused before any consent-row lookup or claim."""
    tenant_id = seeded_tenants["non_hipaa"]
    person_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
        ttl_seconds=-60,
    )
    with pytest.raises(ToolError) as exc:
        await _verify_and_claim_consent(ctx, person_id, token)
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "verification failed" in exc.value.message

    used = await db_session.scalar(
        text("SELECT 1 FROM voice_consent_jti_used WHERE jti = :j"),
        {"j": str(consent_id)},
    )
    assert used is None


@pytest.mark.asyncio
async def test_confirm_voice_upload_full_happy_path(
    db_session, seeded_tenants
) -> None:
    """Full handler: a valid token + present storage passes consent, upserts
    to Qdrant, and claims the jti."""
    tenant_id = seeded_tenants["non_hipaa"]
    person_id = uuid.uuid4()
    sample_id = uuid.uuid4()
    asset_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_asset_sample(
        db_session,
        sample_id=sample_id,
        asset_id=asset_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id, person_id=person_id, tenant_id=tenant_id
    )
    req = ConfirmVoiceUploadInput(
        voice_sample_id=sample_id,
        sha256_hex="a" * 64,
        consent_token=token,
    )

    fake_storage = AsyncMock()
    fake_storage.head = AsyncMock(return_value={"size": 2048})
    fake_qdrant = AsyncMock()
    fake_qdrant.upsert = AsyncMock()

    # emit_action_event would try to insert a datetime into a JSONB column
    # (a pre-existing audit_helper limitation, out of scope here), so stub it
    # to a successful no-op. The consent gate and jti claim run before it.
    fake_event_id = uuid.uuid4()
    original_emit = voice_mod.emit_action_event
    voice_mod.emit_action_event = _async_fake_event(fake_event_id)

    original_storage = voice_mod.get_storage_service
    original_qdrant = voice_mod.get_voice_service
    voice_mod.get_storage_service = lambda: fake_storage
    voice_mod.get_voice_service = lambda: fake_qdrant
    try:
        out = await confirm_voice_upload(ctx, req)
    finally:
        voice_mod.get_storage_service = original_storage
        voice_mod.get_voice_service = original_qdrant
        voice_mod.emit_action_event = original_emit

    assert out.status == "applied"
    assert out.qdrant_indexed is True
    fake_qdrant.upsert.assert_awaited_once()

    used = await db_session.scalar(
        text("SELECT 1 FROM voice_consent_jti_used WHERE jti = :j"),
        {"j": str(consent_id)},
    )
    assert used == 1


@pytest.mark.asyncio
async def test_enroll_then_confirm_shares_single_use_jti(
    db_session, seeded_tenants
) -> None:
    """The two tools share one single-use jti table: a token consumed by
    enroll_voice (here the same claim path) cannot be reused by
    confirm_voice_upload, and vice versa."""
    tenant_id = seeded_tenants["non_hipaa"]
    person_id = uuid.uuid4()
    sample_id = uuid.uuid4()
    asset_id = uuid.uuid4()
    consent_id = uuid.uuid4()
    await _seed_person(db_session, person_id, tenant_id)
    await _seed_asset_sample(
        db_session,
        sample_id=sample_id,
        asset_id=asset_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await _seed_consent(
        db_session,
        consent_id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
    )
    await db_session.commit()

    ctx = _db_ctx(db_session, tenant_id)
    token = _issue_token(
        consent_id=consent_id, person_id=person_id, tenant_id=tenant_id
    )
    req = ConfirmVoiceUploadInput(
        voice_sample_id=sample_id,
        sha256_hex="a" * 64,
        consent_token=token,
    )

    # First call consumes the jti (valid consent + present storage).
    fake_storage = AsyncMock()
    fake_storage.head = AsyncMock(return_value={"size": 2048})
    fake_qdrant = AsyncMock()
    fake_qdrant.upsert = AsyncMock()
    fake_event_id = uuid.uuid4()
    original_storage = voice_mod.get_storage_service
    original_qdrant = voice_mod.get_voice_service
    original_emit = voice_mod.emit_action_event
    voice_mod.get_storage_service = lambda: fake_storage
    voice_mod.get_voice_service = lambda: fake_qdrant
    voice_mod.emit_action_event = _async_fake_event(fake_event_id)
    try:
        first = await confirm_voice_upload(ctx, req)
    finally:
        voice_mod.get_storage_service = original_storage
        voice_mod.get_voice_service = original_qdrant
        voice_mod.emit_action_event = original_emit
    assert first.status == "applied"

    # The same token cannot be replayed: the jti is already claimed.
    with pytest.raises(ToolError) as exc:
        await confirm_voice_upload(ctx, req)
    assert exc.value.code == CONSENT_TOKEN_INVALID
    assert "already been used" in exc.value.message


# ---------------------------------------------------------------------------
# CNT56-R4-1: fail-closed when the secret is unset or too short.
#
# A release must set VOICE_CONSENT_JWT_SECRET (>= 32 bytes); until it does,
# consent tokens cannot be issued or verified and both paths refuse.
# ---------------------------------------------------------------------------


def test_consent_token_fail_closed_without_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no VOICE_CONSENT_JWT_SECRET, issue AND verify both refuse, and a
    31-byte secret is refused too (HMAC-SHA256 needs at least 32 bytes)."""
    for secret_value in (None, "x" * 31):
        monkeypatch.setattr(
            get_settings(), "VOICE_CONSENT_JWT_SECRET", secret_value or ""
        )
        reset_voice_consent_service()
        service = VoiceConsentService()
        # Issuance refuses.
        with pytest.raises(ConsentTokenSecretError):
            service.issue_consent_token(
                consent_id=uuid.uuid4(),
                person_id=uuid.uuid4(),
                tenant_id=uuid.uuid4(),
                consent_text_version=CURRENT_CONSENT_TEXT_VERSION,
            )
        # Verification refuses (the cached secret on a fresh singleton is
        # re-read from Settings, so the refusal is not a stale cache).
        with pytest.raises(ConsentTokenSecretError):
            service.verify_consent_token("garbage.token.value")
        # The MCP-level gate sees the same refusal through the singleton the
        # confirm/enroll handlers use.
        get_voice_consent_service()
        with pytest.raises(ConsentTokenSecretError):
            get_voice_consent_service().verify_consent_token("garbage.token.value")
