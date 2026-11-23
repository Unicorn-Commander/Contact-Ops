"""Security tests for the voice consent token flow (CNT-VC-1/2/3).

The consent token is the only gate between "a person granted voice consent"
and "their voice can be enrolled". These tests pin the failure modes that
would let an attacker enroll a person without (or after revoking) consent:

- a token forged with the old hardcoded secret is refused (the secret is now
  the VOICE_CONSENT_JWT_SECRET env var only);
- with no secret configured the app still boots (a prod build logs one
  startup warning); issue and verify are refused until a secret is set;
- a token whose named consent has been revoked is refused;
- a token reused a second time is refused (single-use jti claim);
- a happy path still enrolls exactly once.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import jwt
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession

import contact_ops.services.voice_consent as voice_consent
from contact_ops.core.config import get_settings
from contact_ops.mcp.errors import ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools.voice_match_admin import (
    CONSENT_TOKEN_INVALID,
    EnrollVoiceInput,
    _handle_enroll_voice,
)
from contact_ops.models import Person
from contact_ops.models.voice_consent import VoiceConsent
from contact_ops.services.voice_consent import (
    CONSENT_TOKEN_AUDIENCE,
    CURRENT_CONSENT_TEXT_VERSION,
    MIN_CONSENT_TOKEN_SECRET_BYTES,
    ConsentTokenSecretError,
    VoiceConsentService,
    get_voice_consent_service,
    reset_voice_consent_service,
)

_HANDLER = "contact_ops.mcp.tools.voice_match_admin"

# The secret that ships in the repo as the hardcoded default in pre-fix code.
# CNT-VC-1 removed it; these tests prove a token signed with it is now refused.
# (It is also 31 bytes, under the new 32-byte minimum, so it would be refused
# even if it were still the configured secret.)
_LEGACY_HARDCODED_SECRET = "dev-consent-secret-not-for-prod"  # noqa: S105

# The secret the running service signs with (exposed via the env var).
_TEST_SECRET = "test-voice-consent-secret-not-a-real-value-0123456789"  # noqa: S105
assert len(_TEST_SECRET.encode("utf-8")) >= MIN_CONSENT_TOKEN_SECRET_BYTES


def _token_for(
    secret: str,
    *,
    consent_id: UUID,
    person_id: UUID,
    tenant_id: UUID,
    jti: str | None = None,
) -> str:
    """Mint a consent token the way issue_consent_token does, with a custom
    secret (so a "forged" token can be signed with the legacy default)."""
    now = datetime.now(UTC)
    payload = {
        "jti": jti if jti is not None else str(consent_id),
        "person_id": str(person_id),
        "tenant_id": str(tenant_id),
        "consent_text_version": CURRENT_CONSENT_TEXT_VERSION,
        "voice_consent": True,
        "aud": CONSENT_TOKEN_AUDIENCE,
        "exp": now + timedelta(seconds=60),
        "iat": now,
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def _consent_row(
    *,
    consent_id: UUID,
    person_id: UUID,
    tenant_id: UUID,
    revoked: bool = False,
    version: str = CURRENT_CONSENT_TEXT_VERSION,
) -> VoiceConsent:
    return VoiceConsent(
        id=consent_id,
        person_id=person_id,
        tenant_id=tenant_id,
        consent_granted_at=datetime.now(UTC),
        consent_revoked_at=datetime.now(UTC) if revoked else None,
        consent_text_version=version,
        consent_method="api",
    )


def _make_ctx(
    *,
    tenant_id: UUID,
    person_id: UUID,
    consent_row: VoiceConsent | None,
    claim_result: tuple | None,
) -> MCPContext:
    """Build an STAFF MCPContext whose db is scripted for _handle_enroll_voice.

    ``claim_result`` is what the jti INSERT ... ON CONFLICT DO NOTHING returns:
    (consent_id,) for the first enroll, None for a replay. ``db.get`` is
    scripted to return the consent row for the VoiceConsent lookup and a
    matching Person for the Person lookup.
    """
    person = MagicMock(spec=Person)
    person.id = person_id
    person.canonical_owner_tenant_id = tenant_id

    async def _get(model, pk):
        if model is VoiceConsent:
            return consent_row
        if model is Person:
            return person
        return None

    async def _execute(stmt, *args, **kwargs):
        # The first execute is the jti claim (returns claim_result); the rest
        # (fingerprint select) returns no row so a new fingerprint is created.
        if not _execute.done:  # noqa: B010
            _execute.done = True  # noqa: B010
            return MagicMock(first=lambda: claim_result)
        return MagicMock(scalar_one_or_none=lambda: None)

    _execute.done = False  # noqa: B010

    db = AsyncMock(spec=AsyncSession)
    db.get = _get
    db.execute = _execute
    db.add = MagicMock()
    db.flush = AsyncMock()

    audit_db = AsyncMock(spec=AsyncSession)
    audit_db.scalar = AsyncMock(return_value=None)
    audit_db.execute = AsyncMock()
    return MCPContext(
        tenant_id=tenant_id,
        user_id="staff-user",
        actor_chain={"sub": "staff"},
        human_authority="00000000-0000-0000-0000-000000000001",
        db=db,
        audit_db=audit_db,
        request_id="test-req",
        claims={
            "realm_access": {"roles": ["STAFF"]},
            "scope": "voice:write consent:write",
        },
    )


@contextmanager
def _real_uuids():
    """Patch the handler's ``uuid.uuid4`` so the new voice_fingerprint gets a
    real UUID id (EnrollVoiceOutput validates ``voice_fingerprint_id``)."""
    with patch(f"{_HANDLER}.uuid.uuid4", side_effect=uuid.uuid4):
        yield


@pytest.fixture(autouse=True)
def _reset_service(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_voice_consent_service()
    monkeypatch.setenv("VOICE_CONSENT_JWT_SECRET", _TEST_SECRET)
    get_settings.cache_clear()
    yield
    reset_voice_consent_service()
    get_settings.cache_clear()


class TestMissingSecret:
    """CNT-VC-1: no secret means no tokens; prod only warns at startup.

    Round 2 (Kit): a missing VOICE_CONSENT_JWT_SECRET must never stop the app
    from starting. get_voice_consent_service() returns the service either
    way; in prod it additionally logs ONE startup warning (naming the
    variable, never a value). Issue and verify still refuse, so
    enroll_voice answers CONSENT_TOKEN_INVALID.
    """

    @pytest.mark.parametrize("prod", [True, False])
    def test_missing_secret_does_not_refuse_boot(
        self, monkeypatch: pytest.MonkeyPatch, prod: bool
    ) -> None:
        # Force a fresh construction so the result reflects the current env,
        # not a singleton an earlier test warmed under different settings:
        # flip ENV, drop the secret, clear the settings cache, then reset the
        # singleton so get_voice_consent_service() rebuilds it.
        #
        # The module logger is replaced with a recording stub (same pattern as
        # test_provisioning_admission) because an earlier test file may import
        # contact_ops.main which configures structlog and can interfere with
        # caplog's handler chain.
        #
        # In prod (non-standalone) Settings validation also requires a
        # CONNECTOR_ENCRYPTION_KEY, so set a freshly generated Fernet key just
        # for the boot check (never a value from the repo).
        if prod:
            monkeypatch.setenv(
                "CONNECTOR_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii")
            )
        monkeypatch.setenv("ENV", "prod" if prod else "test")
        monkeypatch.delenv("VOICE_CONSENT_JWT_SECRET", raising=False)
        get_settings.cache_clear()
        reset_voice_consent_service()

        events: list[str] = []

        class _RecordingLogger:
            def warning(self, msg: object, *a: object, **kw: object) -> None:
                events.append(str(msg))

            def __getattr__(self, name: str) -> object:
                return lambda *a: None

        original_logger = voice_consent.logger
        monkeypatch.setattr(voice_consent, "logger", _RecordingLogger())
        try:
            service = get_voice_consent_service()
            assert isinstance(service, VoiceConsentService)
        finally:
            monkeypatch.setattr(voice_consent, "logger", original_logger)

        if prod:
            assert len(events) == 1
            assert "VOICE_CONSENT_JWT_SECRET" in events[0]
        else:
            assert events == []

    def test_secret_unset_refuses_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reset_voice_consent_service()
        monkeypatch.delenv("VOICE_CONSENT_JWT_SECRET", raising=False)
        get_settings.cache_clear()
        service = VoiceConsentService()
        with pytest.raises(ConsentTokenSecretError):
            service.issue_consent_token(
                consent_id=uuid.uuid4(),
                person_id=uuid.uuid4(),
                tenant_id=uuid.uuid4(),
                consent_text_version=CURRENT_CONSENT_TEXT_VERSION,
            )

    def test_secret_too_short_refuses_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reset_voice_consent_service()
        monkeypatch.setenv("VOICE_CONSENT_JWT_SECRET", "short")
        get_settings.cache_clear()
        service = VoiceConsentService()
        with pytest.raises(ConsentTokenSecretError):
            service.verify_consent_token("anything.at.all")

    @pytest.mark.asyncio
    async def test_forged_token_with_legacy_secret_refused(self) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        consent_id = uuid.uuid4()
        row = _consent_row(consent_id=consent_id, person_id=person_id, tenant_id=tenant_id)
        ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=None,
        )
        forged = _token_for(
            _LEGACY_HARDCODED_SECRET,
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
        )
        with pytest.raises(ToolError) as exc:
            await _handle_enroll_voice(
                ctx,
                EnrollVoiceInput(
                    person_id=person_id,
                    sample_audio_url="garage://forged.wav",
                    consent_token=forged,
                ),
            )
        assert exc.value.code == CONSENT_TOKEN_INVALID

    @pytest.mark.asyncio
    async def test_token_minted_with_no_secret_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        consent_id = uuid.uuid4()
        row = _consent_row(consent_id=consent_id, person_id=person_id, tenant_id=tenant_id)
        ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=None,
        )

        # Mint the token while the secret is unset (an attacker who never had
        # a secret cannot mint a valid one), then restore it for the check.
        monkeypatch.delenv("VOICE_CONSENT_JWT_SECRET", raising=False)
        get_settings.cache_clear()
        reset_voice_consent_service()
        service = VoiceConsentService()
        with pytest.raises(ConsentTokenSecretError):
            service.issue_consent_token(
                consent_id=consent_id,
                person_id=person_id,
                tenant_id=tenant_id,
                consent_text_version=CURRENT_CONSENT_TEXT_VERSION,
            )

        monkeypatch.setenv("VOICE_CONSENT_JWT_SECRET", _TEST_SECRET)
        get_settings.cache_clear()
        reset_voice_consent_service()

        # A garbage token in the shape of a JWT is refused the same way.
        with pytest.raises(ToolError) as exc:
            await _handle_enroll_voice(
                ctx,
                EnrollVoiceInput(
                    person_id=person_id,
                    sample_audio_url="garage://nosecret.wav",
                    consent_token="garbage.token.value",  # noqa: S106
                ),
            )
        assert exc.value.code == CONSENT_TOKEN_INVALID


class TestRevokedConsent:
    """CNT-VC-2: a token naming a revoked consent is refused."""

    @pytest.mark.asyncio
    async def test_revoked_consent_refused(self) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        consent_id = uuid.uuid4()
        row = _consent_row(
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
            revoked=True,
        )
        ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=None,
        )
        token = _token_for(
            _TEST_SECRET,
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
        )
        with pytest.raises(ToolError) as exc:
            await _handle_enroll_voice(
                ctx,
                EnrollVoiceInput(
                    person_id=person_id,
                    sample_audio_url="garage://revoked.wav",
                    consent_token=token,
                ),
            )
        assert exc.value.code == CONSENT_TOKEN_INVALID

    @pytest.mark.asyncio
    async def test_cross_tenant_consent_refused(self) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        other_tenant = uuid.uuid4()
        consent_id = uuid.uuid4()
        # Consent belongs to a different tenant than the request's.
        row = _consent_row(
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=other_tenant,
        )
        ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=None,
        )
        token = _token_for(
            _TEST_SECRET,
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
        )
        with pytest.raises(ToolError) as exc:
            await _handle_enroll_voice(
                ctx,
                EnrollVoiceInput(
                    person_id=person_id,
                    sample_audio_url="garage://cross.wav",
                    consent_token=token,
                ),
            )
        assert exc.value.code == CONSENT_TOKEN_INVALID


class TestJtiReplay:
    """CNT-VC-2: a consent token is single-use."""

    @pytest.mark.asyncio
    async def test_double_use_refused_on_second_enroll(self) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        consent_id = uuid.uuid4()
        row = _consent_row(consent_id=consent_id, person_id=person_id, tenant_id=tenant_id)
        token = _token_for(
            _TEST_SECRET,
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
        )
        payload = EnrollVoiceInput(
            person_id=person_id,
            sample_audio_url="garage://replay.wav",
            consent_token=token,
        )

        # First enroll: the jti INSERT claims the token.
        first_ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=(consent_id,),
        )
        with _real_uuids(), patch(f"{_HANDLER}.get_voice_service") as mock_voice:
            mock_voice.return_value.upsert = AsyncMock()
            first = await _handle_enroll_voice(first_ctx, payload)
            assert first.status == "enrolled"

        # Replay of the same token: the jti is already used, INSERT returns no
        # row, and the enroll is refused before any Qdrant write.
        replay_ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=None,
        )
        with patch(f"{_HANDLER}.get_voice_service") as mock_voice:
            mock_voice.return_value.upsert = AsyncMock()
            with pytest.raises(ToolError) as exc:
                await _handle_enroll_voice(replay_ctx, payload)
            assert exc.value.code == CONSENT_TOKEN_INVALID
            mock_voice.return_value.upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_token_without_jti_refused(self) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        consent_id = uuid.uuid4()
        row = _consent_row(consent_id=consent_id, person_id=person_id, tenant_id=tenant_id)
        ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=None,
        )
        token = _token_for(
            _TEST_SECRET,
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
            jti="",
        )
        with pytest.raises(ToolError) as exc:
            await _handle_enroll_voice(
                ctx,
                EnrollVoiceInput(
                    person_id=person_id,
                    sample_audio_url="garage://nojti.wav",
                    consent_token=token,
                ),
            )
        assert exc.value.code == CONSENT_TOKEN_INVALID


class TestHappyPath:
    """A valid, active, unused token still enrolls exactly once."""

    @pytest.mark.asyncio
    async def test_valid_token_enrolls(self) -> None:
        person_id = uuid.uuid4()
        tenant_id = uuid.uuid4()
        consent_id = uuid.uuid4()
        row = _consent_row(consent_id=consent_id, person_id=person_id, tenant_id=tenant_id)
        ctx = _make_ctx(
            tenant_id=tenant_id,
            person_id=person_id,
            consent_row=row,
            claim_result=(consent_id,),
        )
        token = _token_for(
            _TEST_SECRET,
            consent_id=consent_id,
            person_id=person_id,
            tenant_id=tenant_id,
        )
        with _real_uuids(), patch(f"{_HANDLER}.get_voice_service") as mock_voice:
            mock_voice.return_value.upsert = AsyncMock()
            result = await _handle_enroll_voice(
                ctx,
                EnrollVoiceInput(
                    person_id=person_id,
                    sample_audio_url="garage://valid.wav",
                    consent_token=token,
                ),
            )
        assert result.status == "enrolled"
        assert result.sample_count == 1
        mock_voice.return_value.upsert.assert_awaited_once()
