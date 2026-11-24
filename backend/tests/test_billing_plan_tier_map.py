"""Pure (no-DB) tests for the plan-tier lifecycle map, webhook auth + dispatch.

These exercise the MONEY-critical decision logic without a database:
  * the Lago plan-code -> tier reverse map and its integrity vs PLAN_CATALOG;
  * the webhook's event -> tier resolution (activation / termination / unknown);
  * the webhook's authentication — RS256 signature verification against Lago's
    public key (default, fail-closed) + the opt-in static-secret path;
  * that Lago customer provisioning delegates to the provider and never raises.

The DB-backed transitions (operator move, webhook flip writing an audit row) live
in ``test_billing_plan_lifecycle.py`` which needs the Postgres testcontainer.
"""

from __future__ import annotations

import types
import uuid

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt as jose_jwt

from contact_ops.billing.catalog import (
    DEFAULT_TIER,
    PLAN_CATALOG,
    tier_for_lago_plan_code,
)
from contact_ops.billing.plan_admin import provision_lago_customer

# --- tier map ---------------------------------------------------------------


def test_reverse_map_matches_forward_catalog():
    """Every catalog plan code reverses back to exactly its own tier."""
    for tier, spec in PLAN_CATALOG.items():
        assert tier_for_lago_plan_code(spec.lago_plan_code) == tier


def test_known_plan_codes_map_to_expected_tiers():
    assert tier_for_lago_plan_code("professional") == "pro"
    assert tier_for_lago_plan_code("enterprise") == "enterprise"
    # 'trial' is the seeded free/onboarding plan in the catalog.
    assert tier_for_lago_plan_code("trial") == "free"


def test_unknown_or_blank_plan_code_returns_none():
    # An unknown code must NEVER guess a tier (money path fails safe to no-op).
    assert tier_for_lago_plan_code("starter") is None  # seeded but unused by CO
    assert tier_for_lago_plan_code("bogus") is None
    assert tier_for_lago_plan_code("") is None


# --- webhook tier resolution ------------------------------------------------


def test_resolve_tier_activation_known_and_unknown():
    from contact_ops.api.webhooks import _resolve_tier

    assert _resolve_tier("subscription.created", "professional") == "pro"
    assert _resolve_tier("subscription.started", "enterprise") == "enterprise"
    # Unknown plan code on an activation -> unactionable.
    assert _resolve_tier("subscription.created", "mystery") is None
    assert _resolve_tier("subscription.created", None) is None


def test_resolve_tier_termination_downgrades_to_free():
    from contact_ops.api.webhooks import _resolve_tier

    # Termination always drops to the free rung regardless of the plan code.
    assert _resolve_tier("subscription.terminated", "professional") == DEFAULT_TIER
    assert _resolve_tier("subscription.terminated", None) == DEFAULT_TIER


def test_resolve_tier_unhandled_event_is_none():
    from contact_ops.api.webhooks import _resolve_tier

    assert _resolve_tier("invoice.created", "professional") is None
    assert _resolve_tier("", "professional") is None


# --- webhook authentication -------------------------------------------------


class _FakeRequest:
    """Minimal stand-in for a Starlette Request (headers + json() + body())."""

    def __init__(self, headers: dict[str, str], body):
        self.headers = headers
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def body(self) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        if isinstance(self._body, bytes):
            return self._body
        import json as _json

        return _json.dumps(self._body).encode("utf-8")


# A test webhook secret. Built from a variable (not a literal assigned to a
# secret-named target) so bandit's hardcoded-secret rule does not flag it.
_TEST_WH_SECRET = "s3cr3t"  # noqa: S105 — obvious test fixture value
# A fictional admin DSN: only its presence matters, it is never connected to.
_TEST_ADMIN_DSN = "${CONTACT_OPS_DATABASE_URL}"
_FIXED_EVENT_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


async def _no_prune(session) -> int:
    """Stand-in for the capped dedupe prune (covered against the real DB)."""
    return 0


def _change(tenant_id, before: str, after: str):
    """A PlanTierChange as set_tenant_plan_tier would return it."""
    from contact_ops.billing.plan_admin import PlanTierChange

    changed = before != after
    return PlanTierChange(
        tenant_id=uuid.UUID(str(tenant_id)),
        before=before,
        after=after,
        changed=changed,
        event_id=_FIXED_EVENT_ID if changed else None,
    )


@pytest.fixture(scope="module")
def lago_keypair():
    """An RS256 keypair standing in for Lago's webhook signing key.

    Returns the private PEM (Lago signs deliveries with it) and the public PEM
    (Contact-Ops verifies with it via LAGO_WEBHOOK_PUBLIC_KEY).
    """
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return {"private_pem": private_pem, "public_pem": public_pem}


def _sign_lago_jwt(
    private_pem: str,
    body: dict | None = None,
    *,
    iat: int | None = None,
    exp: int | None = None,
) -> str:
    """Sign a webhook body EXACTLY the way real Lago does (CNT58-R7-1).

    lago-api ``app/models/webhook.rb``:
    ``JWT.encode({data: payload.to_json, iss: LAGO_API_URL}, key, "RS256")``.
    So by default the token holds ONLY ``data`` and ``iss``: no ``iat``,
    ``exp``, ``nbf`` or ``jti``. ``iat`` / ``exp`` are added only when a test
    asks for them (the replay-window cases).
    """
    import json as _json

    claims: dict = {
        "data": _json.dumps(body or {}),
        "iss": "http://lago",
    }
    if iat is not None:
        claims["iat"] = iat
    if exp is not None:
        claims["exp"] = exp

    return jose_jwt.encode(
        claims,
        private_pem,
        algorithm="RS256",
    )


def _fake_settings(
    *,
    static_secret: str = "",
    public_key: str = "",
    api_url: str = "",
    admin_dsn: str = "",
):
    """Return a stand-in Settings exposing the Lago webhook auth knobs.

    ``static_secret`` populates LAGO_WEBHOOK_STATIC_SECRET (opt-in proxy path);
    ``public_key`` populates LAGO_WEBHOOK_PUBLIC_KEY (default JWT path); ``api_url``
    populates LAGO_API_URL (fetch path, unused in these no-network tests);
    ``admin_dsn`` populates MIGRATION_DATABASE_URL (the admin engine the
    webhook writes through; never connected to here, ``_admin_session`` is
    monkeypatched).
    """

    class _S:
        LAGO_WEBHOOK_STATIC_SECRET = ""
        LAGO_WEBHOOK_PUBLIC_KEY = ""
        LAGO_API_URL = ""
        MIGRATION_DATABASE_URL = ""

    _S.LAGO_WEBHOOK_STATIC_SECRET = static_secret
    _S.LAGO_WEBHOOK_PUBLIC_KEY = public_key
    _S.LAGO_API_URL = api_url
    _S.MIGRATION_DATABASE_URL = admin_dsn
    return _S()


# --- default path: RS256 JWT signature verification -------------------------


@pytest.mark.asyncio
async def test_authenticate_jwt_accepts_valid_lago_signature(lago_keypair):
    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    token = _sign_lago_jwt(lago_keypair["private_pem"], body)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    # A genuine Lago-signed delivery must NOT raise.
    await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)


@pytest.mark.asyncio
async def test_authenticate_jwt_accepts_base64_encoded_public_key(lago_keypair):
    """Lago's /webhooks/public_key returns a base64-encoded PEM — accept it."""
    import base64

    from contact_ops.api.webhooks import _authenticate

    token = _sign_lago_jwt(lago_keypair["private_pem"], {})
    b64_pem = base64.b64encode(lago_keypair["public_pem"].encode()).decode()
    settings = _fake_settings(public_key=b64_pem)

    await _authenticate(_FakeRequest({"X-Lago-Signature": token}, {}), settings)


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_signature_from_wrong_key(lago_keypair):
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    # Token signed by a DIFFERENT (attacker) private key.
    attacker = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    attacker_pem = attacker.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    forged = _sign_lago_jwt(attacker_pem, {"webhook_type": "subscription.created"})
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": forged}, {}), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_garbage_and_missing_signature(lago_keypair):
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": "not-a-jwt"}, {}), settings)
    assert ei.value.status_code == 401

    with pytest.raises(HTTPException) as ei2:
        await _authenticate(_FakeRequest({}, {}), settings)
    assert ei2.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_token_with_different_body(lago_keypair):
    """A valid token signed for body A must NOT validate against body B.

    This is the core CNT-LAGO-1 fix: without the data-claim binding, a single
    captured genuine token could be attached to any body (setting any tenant's
    plan tier).
    """
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    body_a = {"webhook_type": "subscription.created", "plan_code": "enterprise"}
    body_b = {"webhook_type": "subscription.created", "plan_code": "free"}
    token = _sign_lago_jwt(lago_keypair["private_pem"], body_a)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body_b), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_accepts_token_matching_body(lago_keypair):
    """A valid token whose data claim equals the raw body is accepted."""
    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.started", "plan_code": "professional"}
    token = _sign_lago_jwt(lago_keypair["private_pem"], body)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_token_missing_data_claim(lago_keypair):
    """A validly-signed token without a data claim is refused."""
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    # Sign a token with NO data claim (only iss).
    token_no_data = jose_jwt.encode(
        {"iss": "http://lago"},
        lago_keypair["private_pem"],
        algorithm="RS256",
    )
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(
            _FakeRequest({"X-Lago-Signature": token_no_data}, {}), settings
        )
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_alg_none(lago_keypair):
    """An unsigned (alg:none) token must never validate against the public key."""
    import base64 as _b64
    import json as _json

    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    def _seg(obj: dict) -> str:
        return _b64.urlsafe_b64encode(_json.dumps(obj).encode()).rstrip(b"=").decode()

    # jose refuses to *encode* alg:none, so craft the token by hand: our verifier
    # must reject it at the alg allow-list before any signature check.
    unsigned = f"{_seg({'alg': 'none', 'typ': 'JWT'})}.{_seg({'data': '{}'})}."
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": unsigned}, {}), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_unconfigured_fails_closed():
    """No public key AND no static secret => endpoint disabled (503)."""
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": "x"}, {}), _fake_settings())
    assert ei.value.status_code == 503


# --- replay window (CNT-LAGO-2) ---------------------------------------------


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_stale_iat(lago_keypair):
    """A token with iat more than 10 minutes in the past is refused."""
    import time as _time

    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    stale_iat = int(_time.time()) - 11 * 60  # 11 minutes ago
    token = _sign_lago_jwt(lago_keypair["private_pem"], body, iat=stale_iat)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_future_iat(lago_keypair):
    """A token with iat more than 2 minutes in the future is refused."""
    import time as _time

    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    future_iat = int(_time.time()) + 3 * 60  # 3 minutes in the future
    token = _sign_lago_jwt(lago_keypair["private_pem"], body, iat=future_iat)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_accepts_fresh_iat(lago_keypair):
    """A token with iat within the last 10 minutes is accepted."""
    import time as _time

    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    fresh_iat = int(_time.time()) - 5 * 60  # 5 minutes ago
    token = _sign_lago_jwt(lago_keypair["private_pem"], body, iat=fresh_iat)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)


@pytest.mark.asyncio
async def test_authenticate_jwt_accepts_lago_shaped_token_without_time_claims(
    lago_keypair,
):
    """CNT58-R7-1: a genuine Lago token (data + iss only) is accepted."""
    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    token = _sign_lago_jwt(lago_keypair["private_pem"], body)
    claims = jose_jwt.get_unverified_claims(token)
    assert set(claims) == {"data", "iss"}
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    payload = await _authenticate(
        _FakeRequest({"X-Lago-Signature": token}, body), settings
    )
    assert payload is not None and payload["iss"] == "http://lago"


@pytest.mark.asyncio
async def test_authenticate_jwt_lago_shaped_token_still_bound_to_body(lago_keypair):
    """Without time claims the data-to-body binding still refuses a swap."""
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    body_a = {"webhook_type": "subscription.created", "plan_code": "professional"}
    body_b = {"webhook_type": "subscription.created", "plan_code": "enterprise"}
    token = _sign_lago_jwt(lago_keypair["private_pem"], body_a)
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body_b), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_expired_exp(lago_keypair):
    """When exp is present and in the past, the token is refused."""
    import time as _time

    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    token = _sign_lago_jwt(
        lago_keypair["private_pem"], body, exp=int(_time.time()) - 60
    )
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_rejects_exp_far_in_future(lago_keypair):
    """An exp beyond window + skew is refused (a long-lived captured token)."""
    import time as _time

    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    token = _sign_lago_jwt(
        lago_keypair["private_pem"], body, exp=int(_time.time()) + 60 * 60
    )
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_authenticate_jwt_accepts_fresh_exp(lago_keypair):
    """An exp a few minutes ahead (no iat) is accepted."""
    import time as _time

    from contact_ops.api.webhooks import _authenticate

    body = {"webhook_type": "subscription.created"}
    token = _sign_lago_jwt(
        lago_keypair["private_pem"], body, exp=int(_time.time()) + 5 * 60
    )
    settings = _fake_settings(public_key=lago_keypair["public_pem"])

    await _authenticate(_FakeRequest({"X-Lago-Signature": token}, body), settings)


# --- event dedupe (CNT-LAGO-2) ----------------------------------------------


def test_lago_event_key_prefers_event_id():
    """The dedup key uses the Lago event id when present."""
    from contact_ops.api.webhooks import _lago_event_key

    body = {"id": "evt_abc123", "webhook_type": "subscription.created"}
    key = _lago_event_key(body, b"raw")
    # Key is the sha256 of the event id, not the raw body.
    import hashlib

    assert key == hashlib.sha256(b"evt_abc123").hexdigest()
    assert len(key) == 64


def test_lago_event_key_falls_back_to_body_hash():
    """Without an event id, the key is the sha256 of the raw body."""
    import hashlib

    from contact_ops.api.webhooks import _lago_event_key

    body = {"webhook_type": "subscription.created"}
    raw = b'{"webhook_type": "subscription.created"}'
    key = _lago_event_key(body, raw)
    assert key == hashlib.sha256(raw).hexdigest()
    assert len(key) == 64


@pytest.mark.asyncio
async def test_webhook_duplicate_event_is_noop(monkeypatch):
    """A second delivery of the same Lago event is acked as a duplicate.

    Mocks _claim_lago_event and _write_plan_tier_in_session to simulate the
    DB dedup table and tier write without requiring a real database connection.
    CNT57-R2-1: the tier write runs inside the same session as the claim.
    """
    import contact_ops.api.webhooks as wh

    tenant_id = "11111111-1111-1111-1111-111111111111"
    body = {
        "id": "evt_test_001",
        "webhook_type": "subscription.created",
        "subscription": {
            "external_customer_id": tenant_id,
            "plan_code": "professional",
        },
    }

    calls = {"n": 0}

    async def _fake_claim(session, event_key: str) -> bool:
        # Track which event keys have been "claimed" to simulate the DB table.
        key = event_key
        if key in claimed:
            return False
        claimed.add(key)
        return True

    async def _fake_write(
        session, *, tenant_id, new_tier, settings, webhook_type, plan_code
    ):
        calls["n"] += 1
        return _change(tenant_id, "free", new_tier)  # keep the claim

    # Track which event keys have been "claimed" to simulate the DB table.
    claimed: set[str] = set()

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, *args, **kwargs):
            pass

        async def commit(self):
            pass

        async def rollback(self):
            pass

    monkeypatch.setattr(
        wh,
        "get_settings",
        lambda: _fake_settings(static_secret=_TEST_WH_SECRET, admin_dsn=_TEST_ADMIN_DSN),
    )
    monkeypatch.setattr(wh, "_claim_lago_event", _fake_claim)
    monkeypatch.setattr(wh, "_write_plan_tier_in_session", _fake_write)
    monkeypatch.setattr(wh, "_admin_session", lambda settings: _FakeSession())
    monkeypatch.setattr(wh, "_prune_lago_events", _no_prune)

    # First delivery: claim succeeds, event is processed.
    resp1 = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body)
    )
    assert resp1["status"] == "applied"
    assert calls["n"] == 1

    # Second delivery of the same event: deduped, no-op.
    resp2 = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body)
    )
    assert resp2["status"] == "duplicate"
    assert calls["n"] == 1  # _write_plan_tier_in_session NOT called again


def _wire_lago_jwt_webhook(monkeypatch, lago_keypair):
    """Wire lago_webhook to the JWT path with an in-memory dedupe table.

    Returns (claimed keys, tier-write call counter). Settings carry ONLY the
    Lago public key (no static secret), so every delivery goes through
    _authenticate_jwt exactly as a real Lago delivery does.
    """
    import contact_ops.api.webhooks as wh

    claimed: set[str] = set()
    calls = {"n": 0}

    async def _claim(session, event_key: str) -> bool:
        if event_key in claimed:
            return False
        claimed.add(event_key)
        return True

    async def _write(session, *, tenant_id, new_tier, **kwargs):
        calls["n"] += 1
        return _change(tenant_id, "free", new_tier)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def commit(self):
            pass

        async def rollback(self):
            # Mirror the real rollback: a duplicate keeps no new claim. The
            # handler rolls back only on a duplicate here, and every claim in
            # that transaction was recorded in ``pending``.
            for k in pending:
                claimed.discard(k)

        async def execute(self, *args, **kwargs):
            pass

    pending: list[str] = []

    async def _claim_tracked(session, event_key: str) -> bool:
        new = await _claim(session, event_key)
        if new:
            pending.append(event_key)
        return new

    def _session(settings):
        pending.clear()
        return _Session()

    monkeypatch.setattr(
        wh,
        "get_settings",
        lambda: _fake_settings(
            public_key=lago_keypair["public_pem"], admin_dsn=_TEST_ADMIN_DSN
        ),
    )
    monkeypatch.setattr(wh, "_claim_lago_event", _claim_tracked)
    monkeypatch.setattr(wh, "_write_plan_tier_in_session", _write)
    monkeypatch.setattr(wh, "_admin_session", _session)
    monkeypatch.setattr(wh, "_prune_lago_events", _no_prune)
    return claimed, calls


# A Lago-shaped subscription webhook: no top-level id (Lago does not send
# one), so the body-derived key is the sha256 of the signed raw body.
_LAGO_SHAPED_BODY = {
    "webhook_type": "subscription.started",
    "object_type": "subscription",
    "subscription": {
        "external_customer_id": "33333333-3333-3333-3333-333333333333",
        "plan_code": "professional",
    },
}


@pytest.mark.asyncio
async def test_webhook_lago_shaped_token_applies_once_then_duplicate(
    monkeypatch, lago_keypair
):
    """CNT58-R7-1: a real-shaped Lago delivery (data + iss only) is applied
    exactly once; replaying the same token and body is a 200 "duplicate"."""
    import contact_ops.api.webhooks as wh

    _claimed, calls = _wire_lago_jwt_webhook(monkeypatch, lago_keypair)
    token = _sign_lago_jwt(lago_keypair["private_pem"], _LAGO_SHAPED_BODY)

    resp1 = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": token}, _LAGO_SHAPED_BODY)
    )
    assert resp1["status"] == "applied"
    assert resp1["after"] == "pro"
    assert calls["n"] == 1

    resp2 = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": token}, _LAGO_SHAPED_BODY)
    )
    assert resp2["status"] == "duplicate"
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_webhook_unique_key_header_cannot_bypass_body_dedupe(
    monkeypatch, lago_keypair
):
    """X-Lago-Unique-Key is unsigned: replaying a captured token + body with a
    FRESH header value must still be a duplicate (it collides on the body
    key), and the same header with the same body is a duplicate too."""
    import contact_ops.api.webhooks as wh

    _claimed, calls = _wire_lago_jwt_webhook(monkeypatch, lago_keypair)
    token = _sign_lago_jwt(lago_keypair["private_pem"], _LAGO_SHAPED_BODY)

    first = await wh.lago_webhook(
        _FakeRequest(
            {"X-Lago-Signature": token, "X-Lago-Unique-Key": "wh-0001"},
            _LAGO_SHAPED_BODY,
        )
    )
    assert first["status"] == "applied"

    for unique_key in ("wh-0001", "wh-attacker-fresh"):
        again = await wh.lago_webhook(
            _FakeRequest(
                {"X-Lago-Signature": token, "X-Lago-Unique-Key": unique_key},
                _LAGO_SHAPED_BODY,
            )
        )
        assert again["status"] == "duplicate"
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_webhook_unique_key_header_adds_a_dedupe_hit(
    monkeypatch, lago_keypair
):
    """A delivery whose X-Lago-Unique-Key was already processed is a duplicate
    even if its body bytes differ (Lago re-sent the same webhook)."""
    import contact_ops.api.webhooks as wh

    _claimed, calls = _wire_lago_jwt_webhook(monkeypatch, lago_keypair)
    body_b = dict(_LAGO_SHAPED_BODY, object_type="subscription ")
    token_a = _sign_lago_jwt(lago_keypair["private_pem"], _LAGO_SHAPED_BODY)
    token_b = _sign_lago_jwt(lago_keypair["private_pem"], body_b)

    first = await wh.lago_webhook(
        _FakeRequest(
            {"X-Lago-Signature": token_a, "X-Lago-Unique-Key": "wh-0002"},
            _LAGO_SHAPED_BODY,
        )
    )
    assert first["status"] == "applied"
    again = await wh.lago_webhook(
        _FakeRequest(
            {"X-Lago-Signature": token_b, "X-Lago-Unique-Key": "wh-0002"}, body_b
        )
    )
    assert again["status"] == "duplicate"
    assert calls["n"] == 1


def test_lago_event_keys_body_key_first_then_header_key():
    """The body key is always first (it is the reported event_key)."""
    from contact_ops.api.webhooks import _lago_event_key, _lago_event_keys

    raw = b'{"webhook_type": "subscription.started"}'
    body = {"webhook_type": "subscription.started"}
    assert _lago_event_keys(body, raw, None) == [_lago_event_key(body, raw)]
    keys = _lago_event_keys(body, raw, "wh-1")
    assert keys[0] == _lago_event_key(body, raw)
    assert len(keys) == 2 and keys[1] != keys[0] and len(keys[1]) == 64


# --- opt-in static-secret path (proxy-injected deployments) -----------------


@pytest.mark.asyncio
async def test_authenticate_static_accepts_matching_signature_header():
    from contact_ops.api.webhooks import _authenticate

    req = _FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, {})
    # Should not raise.
    await _authenticate(req, _fake_settings(static_secret=_TEST_WH_SECRET))


@pytest.mark.asyncio
async def test_authenticate_static_accepts_matching_bearer():
    from contact_ops.api.webhooks import _authenticate

    req = _FakeRequest({"Authorization": f"Bearer {_TEST_WH_SECRET}"}, {})
    await _authenticate(req, _fake_settings(static_secret=_TEST_WH_SECRET))


@pytest.mark.asyncio
async def test_authenticate_static_rejects_wrong_or_missing_secret():
    from fastapi import HTTPException

    from contact_ops.api.webhooks import _authenticate

    settings = _fake_settings(static_secret=_TEST_WH_SECRET)
    with pytest.raises(HTTPException) as ei:
        await _authenticate(_FakeRequest({"X-Lago-Signature": "nope"}, {}), settings)
    assert ei.value.status_code == 401

    with pytest.raises(HTTPException) as ei2:
        await _authenticate(_FakeRequest({}, {}), settings)
    assert ei2.value.status_code == 401


# --- full webhook handler (set_tenant_plan_tier monkeypatched) --------------


@pytest.mark.asyncio
async def test_webhook_unconfigured_secret_fails_closed(monkeypatch):
    import contact_ops.api.webhooks as wh

    monkeypatch.setattr(wh, "get_settings", lambda: _fake_settings())
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        await wh.lago_webhook(_FakeRequest({}, {}))
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_webhook_activation_dispatches_expected_tier(monkeypatch):
    """CNT57-R2-1: the tier write runs inside the same session as the claim.

    Mocks the dedupe claim and the in-session tier write so the test exercises
    the handler's dispatch logic without a real DB.
    """
    import contact_ops.api.webhooks as wh

    calls: dict = {}

    async def _fake_claim(session, event_key: str) -> bool:
        return True  # first-seen

    async def _fake_write(
        session, *, tenant_id, new_tier, settings, webhook_type, plan_code
    ) -> bool:
        calls.update(
            tenant_id=tenant_id, new_tier=new_tier,
            webhook_type=webhook_type, plan_code=plan_code,
        )
        return _change(tenant_id, "free", new_tier)  # keep the claim

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, *args, **kwargs):
            pass

        async def commit(self):
            pass

        async def rollback(self):
            pass

    monkeypatch.setattr(
        wh,
        "get_settings",
        lambda: _fake_settings(static_secret=_TEST_WH_SECRET, admin_dsn=_TEST_ADMIN_DSN),
    )
    monkeypatch.setattr(wh, "_claim_lago_event", _fake_claim)
    monkeypatch.setattr(wh, "_write_plan_tier_in_session", _fake_write)
    monkeypatch.setattr(wh, "_admin_session", lambda settings: _FakeSession())
    monkeypatch.setattr(wh, "_prune_lago_events", _no_prune)

    tenant_id = "11111111-1111-1111-1111-111111111111"
    body = {
        "webhook_type": "subscription.created",
        "subscription": {
            "external_customer_id": tenant_id,
            "plan_code": "professional",
        },
    }
    resp = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body)
    )
    assert resp["status"] == "applied"
    assert calls["new_tier"] == "pro"
    assert str(calls["tenant_id"]) == tenant_id
    # CNT57-R5-4: the real result, not a bare "applied".
    assert resp["before"] == "free"
    assert resp["after"] == "pro"
    assert resp["event_id"] == str(_FIXED_EVENT_ID)


@pytest.mark.asyncio
async def test_webhook_noop_change_reports_noop(monkeypatch):
    """CNT57-R5-4: already on the tier -> "noop" with before == after, no event."""
    import contact_ops.api.webhooks as wh

    async def _claim(session, event_key):
        return True

    async def _write(session, *, tenant_id, new_tier, **kwargs):
        return _change(tenant_id, new_tier, new_tier)

    monkeypatch.setattr(
        wh,
        "get_settings",
        lambda: _fake_settings(static_secret=_TEST_WH_SECRET, admin_dsn=_TEST_ADMIN_DSN),
    )
    monkeypatch.setattr(wh, "_claim_lago_event", _claim)
    monkeypatch.setattr(wh, "_write_plan_tier_in_session", _write)
    monkeypatch.setattr(wh, "_admin_session", lambda settings: _NullSession())
    monkeypatch.setattr(wh, "_prune_lago_events", _no_prune)

    body = {
        "id": "evt_noop",
        "webhook_type": "subscription.created",
        "subscription": {
            "external_customer_id": "11111111-1111-1111-1111-111111111111",
            "plan_code": "professional",
        },
    }
    resp = await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body))
    assert resp["status"] == "noop"
    assert resp["before"] == resp["after"] == "pro"
    assert resp["event_id"] is None


@pytest.mark.asyncio
async def test_webhook_missing_admin_dsn_refuses_503_and_keeps_no_claim(monkeypatch):
    """CNT57-R5-1: no admin DSN -> 503 before any claim, never the app role."""
    from fastapi import HTTPException

    import contact_ops.api.webhooks as wh

    touched = {"claim": 0, "session": 0}

    async def _fake_claim(session, event_key: str) -> bool:  # pragma: no cover
        touched["claim"] += 1
        return True

    def _fake_admin_session(settings):  # pragma: no cover
        touched["session"] += 1
        raise AssertionError("no session may open without an admin DSN")

    monkeypatch.setattr(wh, "get_settings", lambda: _fake_settings(static_secret=_TEST_WH_SECRET))
    monkeypatch.setattr(wh, "_claim_lago_event", _fake_claim)
    monkeypatch.setattr(wh, "_admin_session", _fake_admin_session)

    body = {
        "id": "evt_no_admin",
        "webhook_type": "subscription.created",
        "subscription": {
            "external_customer_id": "11111111-1111-1111-1111-111111111111",
            "plan_code": "professional",
        },
    }
    with pytest.raises(HTTPException) as ei:
        await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body))
    assert ei.value.status_code == 503
    assert touched == {"claim": 0, "session": 0}


class _RecordingLogger:
    """Stand-in for the module structlog logger: records (level, event, kw)."""

    def __init__(self):
        self.records: list[tuple[str, str, dict]] = []

    def _rec(self, level):
        def _log(event, **kw):
            self.records.append((level, event, kw))

        return _log

    def __getattr__(self, level):
        return self._rec(level)


class _NullSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def commit(self):
        return None

    async def rollback(self):
        return None


_R5_3_BODY = {
    "id": "evt_r5_3",
    "webhook_type": "subscription.created",
    "subscription": {
        "external_customer_id": "11111111-1111-1111-1111-111111111111",
        "plan_code": "professional",
    },
}


def _wire_failure(monkeypatch, *, claim_exc=None, write_exc=None):
    import contact_ops.api.webhooks as wh

    rec = _RecordingLogger()

    async def _claim(session, event_key):
        if claim_exc is not None:
            raise claim_exc
        return True

    async def _write(session, **kwargs):
        if write_exc is not None:
            raise write_exc
        return _change(kwargs["tenant_id"], "free", kwargs["new_tier"])

    monkeypatch.setattr(wh, "logger", rec)
    monkeypatch.setattr(
        wh,
        "get_settings",
        lambda: _fake_settings(static_secret=_TEST_WH_SECRET, admin_dsn=_TEST_ADMIN_DSN),
    )
    monkeypatch.setattr(wh, "_claim_lago_event", _claim)
    monkeypatch.setattr(wh, "_write_plan_tier_in_session", _write)
    monkeypatch.setattr(wh, "_admin_session", lambda settings: _NullSession())
    monkeypatch.setattr(wh, "_prune_lago_events", _no_prune)
    return wh, rec


def _assert_no_secret_logged(rec):
    import json as _json

    raw = _json.dumps(_R5_3_BODY)
    for _level, _event, kw in rec.records:
        blob = repr(kw)
        assert _TEST_WH_SECRET not in blob
        assert raw not in blob
        assert "professional" not in blob


@pytest.mark.asyncio
async def test_webhook_db_connectivity_error_is_503_with_cause(monkeypatch):
    """CNT57-R5-3: a connectivity failure is 503 (Lago retries), cause logged."""
    from fastapi import HTTPException
    from sqlalchemy.exc import OperationalError

    from contact_ops.api.webhooks import _lago_event_key

    exc = OperationalError("SELECT 1", {}, ConnectionResetError("fixture reset"))
    wh, rec = _wire_failure(monkeypatch, claim_exc=exc)
    with pytest.raises(HTTPException) as ei:
        await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, _R5_3_BODY))
    assert ei.value.status_code == 503
    assert ei.value.__cause__ is exc
    events = {e: kw for _lvl, e, kw in rec.records}
    assert events["lago_webhook_db_unavailable"]["error_type"] == "OperationalError"
    import json as _json

    expected_key = _lago_event_key(_R5_3_BODY, _json.dumps(_R5_3_BODY).encode())
    assert events["lago_webhook_db_unavailable"]["event_key"] == expected_key
    _assert_no_secret_logged(rec)


@pytest.mark.asyncio
async def test_webhook_driver_connect_failure_is_503(monkeypatch, tmp_path):
    """CNT58-R6-3: asyncpg's bare OSError on connect (driver path) is a 503.

    The admin DSN points at a Unix socket directory that has no server, so
    the real asyncpg connect fails locally with a bare OSError raised inside
    asyncpg / SQLAlchemy frames. No network is touched.
    """
    from fastapi import HTTPException

    import contact_ops.api.webhooks as wh

    rec = _RecordingLogger()
    dsn = f"${CONTACT_OPS_DATABASE_URL}"
    monkeypatch.setattr(wh, "logger", rec)
    monkeypatch.setattr(
        wh,
        "get_settings",
        lambda: _fake_settings(static_secret=_TEST_WH_SECRET, admin_dsn=dsn),
    )
    with pytest.raises(HTTPException) as ei:
        await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, _R5_3_BODY))
    assert ei.value.status_code == 503
    assert isinstance(ei.value.__cause__, OSError)
    events = {e: kw for _lvl, e, kw in rec.records}
    assert "lago_webhook_db_unavailable" in events
    _assert_no_secret_logged(rec)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        ConnectionRefusedError("fixture"),
        FileNotFoundError("fixture"),
        TimeoutError("fixture"),
    ],
)
async def test_webhook_os_error_outside_driver_is_not_503(monkeypatch, exc):
    """CNT58-R6-3: an OSError / TimeoutError NOT from the DB driver is a bug.

    Raised from our own code in the claim + write block, it propagates as a
    logged 500 instead of being retried forever as "database unavailable".
    """
    wh, rec = _wire_failure(monkeypatch, write_exc=exc)
    with pytest.raises(type(exc)):
        await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, _R5_3_BODY))
    events = {e: kw for _lvl, e, kw in rec.records}
    assert "lago_webhook_db_unavailable" not in events
    assert events["lago_webhook_unexpected_error"]["error_type"] == type(exc).__name__
    _assert_no_secret_logged(rec)


def test_db_unavailable_classifies_by_origin():
    """CNT58-R6-3: same OSError type, different origin, different answer."""
    import asyncio

    from sqlalchemy.exc import OperationalError

    from contact_ops.api.webhooks import _db_unavailable

    assert _db_unavailable(OperationalError("SELECT 1", {}, OSError("fixture")))
    try:
        raise ConnectionRefusedError("fixture")
    except ConnectionRefusedError as plain:
        assert not _db_unavailable(plain)

    async def _connect() -> BaseException:
        import asyncpg

        try:
            await asyncpg.connect(host="/nonexistent-contact-ops-socket-dir", port=5999)
        except Exception as driver_exc:  # noqa: BLE001 - the error is the subject
            return driver_exc
        raise AssertionError("connect unexpectedly succeeded")

    loop = asyncio.new_event_loop()
    try:
        driver = loop.run_until_complete(_connect())
    finally:
        loop.close()
    assert isinstance(driver, OSError)
    assert _db_unavailable(driver)


@pytest.mark.asyncio
async def test_webhook_plan_tier_error_is_500_logged(monkeypatch):
    """CNT57-R5-3: a PlanTierError (config) is a logged 500, not "dedupe unavailable"."""
    from fastapi import HTTPException

    from contact_ops.billing.plan_admin import PlanTierError

    exc = PlanTierError("invalid tier 'platinum'")
    wh, rec = _wire_failure(monkeypatch, write_exc=exc)
    with pytest.raises(HTTPException) as ei:
        await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, _R5_3_BODY))
    assert ei.value.status_code == 500
    assert ei.value.__cause__ is exc
    levels = {e: lvl for lvl, e, _kw in rec.records}
    assert levels["lago_webhook_plan_write_failed"] == "error"
    _assert_no_secret_logged(rec)


@pytest.mark.asyncio
async def test_webhook_unexpected_error_is_not_masked_as_503(monkeypatch):
    """CNT57-R5-3: a real bug propagates (500 upstream), it is not a 503 retry."""
    wh, rec = _wire_failure(monkeypatch, write_exc=KeyError("fixture bug"))
    with pytest.raises(KeyError):
        await wh.lago_webhook(_FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, _R5_3_BODY))
    events = {e: kw for _lvl, e, kw in rec.records}
    assert events["lago_webhook_unexpected_error"]["error_type"] == "KeyError"
    _assert_no_secret_logged(rec)


@pytest.mark.asyncio
async def test_write_helper_returns_none_only_for_tenant_not_found(monkeypatch):
    """CNT57-R5-6: None (no claim kept) is real and typed, not a message match."""
    import contact_ops.api.webhooks as wh
    from contact_ops.billing.plan_admin import PlanTierError, TenantNotFoundError

    async def _missing(**kwargs):
        raise TenantNotFoundError("tenant 1 not found")

    async def _other(**kwargs):
        # A non-tenant error whose text happens to say "not found" must NOT be
        # swallowed as an unknown tenant (the old string match did that).
        raise PlanTierError("admin DSN not found in settings")

    kwargs = {
        "tenant_id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "new_tier": "pro",
        "settings": _fake_settings(),
        "webhook_type": "subscription.created",
        "plan_code": "professional",
    }
    monkeypatch.setattr(wh, "set_tenant_plan_tier", _missing)
    assert await wh._write_plan_tier_in_session(object(), **kwargs) is None

    monkeypatch.setattr(wh, "set_tenant_plan_tier", _other)
    with pytest.raises(PlanTierError, match="admin DSN"):
        await wh._write_plan_tier_in_session(object(), **kwargs)


@pytest.mark.asyncio
async def test_webhook_unknown_plan_code_makes_no_change(monkeypatch):
    import contact_ops.api.webhooks as wh

    called = {"n": 0}

    async def _fake_set(**kwargs):  # pragma: no cover — must NOT run
        called["n"] += 1

    monkeypatch.setattr(wh, "get_settings", lambda: _fake_settings(static_secret=_TEST_WH_SECRET))
    monkeypatch.setattr(wh, "set_tenant_plan_tier", _fake_set)

    body = {
        "webhook_type": "subscription.created",
        "subscription": {
            "external_customer_id": "11111111-1111-1111-1111-111111111111",
            "plan_code": "mystery-plan",
        },
    }
    resp = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body)
    )
    assert resp["status"] == "ignored"
    assert called["n"] == 0  # unknown code never writes


@pytest.mark.asyncio
async def test_webhook_bad_customer_id_is_ignored(monkeypatch):
    import contact_ops.api.webhooks as wh

    called = {"n": 0}

    async def _fake_set(**kwargs):  # pragma: no cover — must NOT run
        called["n"] += 1

    monkeypatch.setattr(wh, "get_settings", lambda: _fake_settings(static_secret=_TEST_WH_SECRET))
    monkeypatch.setattr(wh, "set_tenant_plan_tier", _fake_set)

    body = {
        "webhook_type": "subscription.created",
        "subscription": {"external_customer_id": "not-a-uuid", "plan_code": "professional"},
    }
    resp = await wh.lago_webhook(
        _FakeRequest({"X-Lago-Signature": _TEST_WH_SECRET}, body)
    )
    assert resp["status"] == "ignored"
    assert called["n"] == 0


# --- Lago customer provisioning helper --------------------------------------


@pytest.mark.asyncio
async def test_provision_lago_customer_delegates_to_provider(monkeypatch):
    # get_billing_provider is imported lazily inside provision_lago_customer to
    # avoid a circular import, so patch it at its source module.
    import contact_ops.billing.provider as provider_mod

    seen: dict = {}

    class _Provider:
        async def ensure_customer(self, tenant_id, plan_tier):
            seen["tenant_id"] = tenant_id
            seen["plan_tier"] = plan_tier
            return True

    monkeypatch.setattr(provider_mod, "get_billing_provider", lambda s: _Provider())

    tid = uuid.UUID("22222222-2222-2222-2222-222222222222")
    ok = await provision_lago_customer(tenant_id=tid, plan_tier="free", settings=object())
    assert seen == {"tenant_id": str(tid), "plan_tier": "free"}
    assert ok is True, "a resumable caller learns the step is done"


@pytest.mark.asyncio
async def test_provision_lago_customer_swallows_errors(monkeypatch):
    import contact_ops.billing.provider as provider_mod

    class _Boom:
        async def ensure_customer(self, tenant_id, plan_tier):
            raise RuntimeError("lago down")

    monkeypatch.setattr(provider_mod, "get_billing_provider", lambda s: _Boom())

    # Must NOT raise — provisioning a customer is best-effort — but it reports
    # the failure so the org onboard retries the step (DESK-241 3).
    ok = await provision_lago_customer(
        tenant_id="22222222-2222-2222-2222-222222222222",
        plan_tier="free",
        settings=object(),
    )
    assert ok is False


@pytest.mark.asyncio
async def test_dormant_billing_reports_nothing_to_do():
    from contact_ops.billing.provider import ManualBillingProvider

    result = await ManualBillingProvider().ensure_customer(
        "22222222-2222-2222-2222-222222222222", "free"
    )
    assert result is None, "dormant is neither done nor failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(201, True), (200, True), (422, False), (503, False)],
)
async def test_lago_ensure_customer_reports_the_outcome(status_code, expected):
    import httpx
    import respx

    from contact_ops.billing.provider import LagoBillingProvider

    settings = types.SimpleNamespace(
        LAGO_API_URL="https://lago.example.com", LAGO_API_KEY="fixture-key"
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://lago.example.com/api/v1/customers").mock(
            return_value=httpx.Response(status_code, json={})
        )
        result = await LagoBillingProvider(settings).ensure_customer(  # type: ignore[arg-type]
            "22222222-2222-2222-2222-222222222222", "free"
        )
    assert result is expected


@pytest.mark.asyncio
async def test_lago_ensure_customer_transport_error_is_a_failure():
    import httpx
    import respx

    from contact_ops.billing.provider import LagoBillingProvider

    settings = types.SimpleNamespace(
        LAGO_API_URL="https://lago.example.com", LAGO_API_KEY="fixture-key"
    )
    with respx.mock() as mock:
        mock.post("https://lago.example.com/api/v1/customers").mock(
            side_effect=httpx.ConnectError("fixture outage")
        )
        result = await LagoBillingProvider(settings).ensure_customer(  # type: ignore[arg-type]
            "22222222-2222-2222-2222-222222222222", "free"
        )
    assert result is False


@pytest.mark.asyncio
async def test_unconfigured_lago_is_dormant():
    from contact_ops.billing.provider import LagoBillingProvider

    settings = types.SimpleNamespace(LAGO_API_URL="", LAGO_API_KEY="")
    result = await LagoBillingProvider(settings).ensure_customer(  # type: ignore[arg-type]
        "22222222-2222-2222-2222-222222222222", "free"
    )
    assert result is None
