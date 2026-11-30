"""Brigade federation JWT verifier — exercises the REAL production path.

Brigade signs with RS256 (its live JWKS is RSA) and the verifier decodes with
python-jose, which has no EdDSA support. The previous version of this file signed
EdDSA tokens with PyJWT and asserted they verified — a path python-jose CANNOT
actually validate, so those "green" cases never exercised production. Every token
here is RS256, round-tripped through the same library the verifier uses, plus:
  - an EdDSA token is asserted REJECTED (we pin RS256 only), and
  - the multi-issuer cross-broker impersonation guard (iss-key-mismatch) is
    covered for the first time.
"""

from __future__ import annotations

import asyncio
import base64
import threading
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contact_ops.core.config import Settings
from contact_ops.services.brigade_jwt_verifier import (
    BrigadeJWKSCache,
    _verify_brigade_jwt_with_reason,
)


@pytest.fixture
def settings() -> Settings:
    return Settings()


def test_valid_brigade_jwt_for_existing_user_resolves(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    token = _token(settings, key["private_key"], "brigade-key-1")

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is True
    assert result.claims is not None
    assert result.claims["sub"] == "uc-user-1"
    assert result.claims["workspace_id"] == "00000000-0000-0000-0000-000000000001"


def test_wrong_audience_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    token = _token(settings, key["private_key"], "brigade-key-1", aud="other-app")

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.claims is None
    assert result.reason == "aud-mismatch"


def test_expired_token_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    now = int(time.time())
    token = _token(settings, key["private_key"], "brigade-key-1", exp=now - 60, nbf=now - 120)

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "expired"


def test_legacy_org_id_without_workspace_id_rejected(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    token = _token(
        settings,
        key["private_key"],
        "brigade-key-1",
        workspace_id=None,
        org_id="00000000-0000-0000-0000-000000000001",
    )

    result = _verify_brigade_jwt_with_reason(
        token,
        settings=settings,
        jwks_cache=cache,
    )

    assert result.valid is False
    assert result.reason == "missing-workspace-id"


def test_wrong_signing_key_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    trusted = _rsa_keypair("brigade-key-1")
    wrong = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [trusted["jwk"]])
    token = _token(settings, wrong["private_key"], "brigade-key-1")

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "signature-invalid"


def test_forged_jwt_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    token = _token(settings, key["private_key"], "brigade-key-1")
    header, payload, signature = token.split(".")
    forged_payload = _b64url(b'{"sub":"attacker"}')
    forged = ".".join([header, forged_payload, signature])

    result = _verify_brigade_jwt_with_reason(forged, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "signature-invalid"


def test_eddsa_algorithm_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """We pin RS256 only. An EdDSA-signed token is refused at the alg gate.

    Tripwire: if anyone re-adds 'EdDSA' to ALLOWED_BRIGADE_ALGORITHMS without
    giving the verifier a decoder that actually supports it (python-jose does
    not), this breaks — forcing the capability to be made real, not advertised.
    """
    ed = Ed25519PrivateKey.generate()
    cache = _cache(settings, monkeypatch, [])
    now = int(time.time())
    claims = {
        "iss": settings.BRIGADE_TRUSTED_ISSUER,
        "aud": settings.BRIGADE_EXPECTED_AUDIENCE,
        "sub": "uc-user-1",
        "workspace_id": "00000000-0000-0000-0000-000000000001",
        "iat": now,
        "nbf": now - 1,
        "exp": now + 300,
    }
    token = jwt.encode(claims, ed, algorithm="EdDSA", headers={"kid": "brigade-key-1"})

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "alg-rejected"


def test_missing_kid_rejected(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    token = _token(settings, key["private_key"], None)

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "missing-kid"


def test_unknown_user_style_missing_sub_rejected(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = _rsa_keypair("brigade-key-1")
    cache = _cache(settings, monkeypatch, [key["jwk"]])
    token = _token(settings, key["private_key"], "brigade-key-1", sub="")

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "missing-sub"


def test_jwks_stale_new_kid_refreshes_and_succeeds(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_key = _rsa_keypair("old-key")
    new_key = _rsa_keypair("new-key")
    _install_jwks_stub(monkeypatch, [{"keys": [old_key["jwk"]]}, {"keys": [new_key["jwk"]]}])
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    token = _token(settings, new_key["private_key"], "new-key")

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is True
    assert result.claims is not None
    assert result.claims["sub"] == "uc-user-1"


# --- multi-issuer trust: a token's signing key must belong to the issuer it
# claims, so trusting two brokers does not let one impersonate the other. ---

_BROKER_A = "https://broker-a.example"
_BROKER_B = "https://broker-b.example"


def _multi_issuer_settings() -> Settings:
    # BRIGADE_JWKS_URL="" disables the single-issuer pin so BOTH brokers resolve
    # to their derived {iss}/.well-known/jwks.json.
    return Settings(BRIGADE_TRUSTED_ISSUERS=f"{_BROKER_A},{_BROKER_B}", BRIGADE_JWKS_URL="")


def test_second_trusted_broker_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _multi_issuer_settings()
    key_a = _rsa_keypair("kid-a")
    key_b = _rsa_keypair("kid-b")
    _install_jwks_map(
        monkeypatch,
        {
            _jwks_url(_BROKER_A): {"keys": [key_a["jwk"]]},
            _jwks_url(_BROKER_B): {"keys": [key_b["jwk"]]},
        },
    )
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    # Broker B signs with its OWN key and claims iss=B — legitimate.
    token = _token(settings, key_b["private_key"], "kid-b", iss=_BROKER_B)

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is True
    assert result.claims is not None
    assert result.claims["iss"] == _BROKER_B


def test_cross_broker_impersonation_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _multi_issuer_settings()
    key_a = _rsa_keypair("kid-a")
    key_b = _rsa_keypair("kid-b")
    _install_jwks_map(
        monkeypatch,
        {
            _jwks_url(_BROKER_A): {"keys": [key_a["jwk"]]},
            _jwks_url(_BROKER_B): {"keys": [key_b["jwk"]]},
        },
    )
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    # Broker A signs with its REAL key + REAL kid but CLAIMS to be broker B.
    # The signature is valid (A's key), the iss is trusted (B), yet the key that
    # signed it belongs to A — must be rejected, not accepted as B.
    token = _token(settings, key_a["private_key"], "kid-a", iss=_BROKER_B)

    result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)

    assert result.valid is False
    assert result.reason == "iss-key-mismatch"


# --- helpers ---


def _cache(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    keys: list[dict[str, Any]],
) -> BrigadeJWKSCache:
    _install_jwks_stub(monkeypatch, [{"keys": keys}])
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    return cache


def _install_jwks_stub(monkeypatch: pytest.MonkeyPatch, responses: list[dict[str, Any]]) -> None:
    """Queue-based JWKS stub: successive fetches pop successive bodies (used to
    simulate key rotation for the stale-refresh test)."""
    queue = list(responses)

    class _Response:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Client:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str) -> _Response:
            assert url
            if not queue:
                raise httpx.HTTPError("no stubbed JWKS response left")
            return _Response(queue.pop(0))

    monkeypatch.setattr(httpx, "Client", _Client)


def _install_jwks_map(
    monkeypatch: pytest.MonkeyPatch, url_to_body: dict[str, dict[str, Any]]
) -> None:
    """URL-aware JWKS stub: each issuer's JWKS URL returns ONLY its own keys, so
    a key is bound to the issuer it was published under (multi-issuer tests)."""

    class _Response:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    class _Client:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str) -> _Response:
            if url not in url_to_body:
                raise httpx.HTTPError(f"no stubbed JWKS for {url}")
            return _Response(url_to_body[url])

    monkeypatch.setattr(httpx, "Client", _Client)


def _jwks_url(issuer: str) -> str:
    return f"{issuer}/.well-known/jwks.json"


def _rsa_keypair(kid: str) -> dict[str, Any]:
    """RSA-2048 keypair + its public JWK (kty=RSA, RS256) — what Brigade serves."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private_key.public_key().public_numbers()
    return {
        "private_key": private_key,
        "jwk": {
            "kty": "RSA",
            "kid": kid,
            "use": "sig",
            "alg": "RS256",
            "n": _b64url_uint(numbers.n),
            "e": _b64url_uint(numbers.e),
        },
    }


def _token(
    settings: Settings,
    private_key: rsa.RSAPrivateKey,
    kid: str | None,
    **overrides: Any,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": settings.BRIGADE_TRUSTED_ISSUER,
        "aud": settings.BRIGADE_EXPECTED_AUDIENCE,
        "sub": "uc-user-1",
        "workspace_id": "00000000-0000-0000-0000-000000000001",
        "scopes": ["read:contacts", "write:contacts"],
        "iat": now,
        "nbf": now - 1,
        "exp": now + 300,
    }
    claims.update(overrides)
    headers = {"kid": kid} if kid is not None else None
    token = jwt.encode(claims, private_key, algorithm="RS256", headers=headers)
    return str(token)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_uint(value: int) -> str:
    length = (value.bit_length() + 7) // 8 or 1
    return _b64url(value.to_bytes(length, "big"))


async def test_verify_brigade_jwt_async_does_not_block_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F92: the JWKS-backed verify must run off the event loop.

    The sync verify does a blocking httpx fetch on a cache miss. The async
    wrapper runs it on a worker thread, so a slow Brigade JWKS endpoint cannot
    stall other in-flight requests. A ticker coroutine must keep turning while
    the verify blocks in its thread.
    """
    import contact_ops.services.brigade_jwt_verifier as b

    entered = threading.Event()
    release = threading.Event()

    def _blocking_verify(token: str) -> None:
        entered.set()
        release.wait(5.0)
        return None

    monkeypatch.setattr(b, "verify_brigade_jwt", _blocking_verify)

    task = asyncio.create_task(b.verify_brigade_jwt_async("tok"))
    for _ in range(400):
        if entered.is_set():
            break
        await asyncio.sleep(0.005)
    assert entered.is_set(), "worker thread never entered the blocking verify"

    ticks = 0

    async def _ticker() -> None:
        nonlocal ticks
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1

    await asyncio.wait_for(_ticker(), timeout=2.0)
    assert ticks == 5, "event loop was blocked while the JWKS verify ran"

    release.set()
    await task


# --- Round 2 finding 4: a JWKS outage or an unknown-kid flood costs one fetch
# per backoff window, not one per request. Verification itself is unchanged:
# known keys still verify, unknown kids are still denied. ---


class _CountingJWKS:
    """JWKS endpoint double: counts every GET, and fails while ``down`` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, keys: list[dict[str, Any]]) -> None:
        self.fetches = 0
        self.down = False
        self.keys = keys
        outer = self

        class _Response:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {"keys": list(outer.keys)}

        class _Client:
            def __init__(self, timeout: int) -> None:
                self.timeout = timeout

            def __enter__(self) -> _Client:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def get(self, url: str) -> _Response:
                outer.fetches += 1
                if outer.down:
                    raise httpx.ConnectError("JWKS endpoint unreachable")
                return _Response()

        monkeypatch.setattr(httpx, "Client", _Client)


class _Clock:
    """Stands in for the ``time`` module inside the verifier's cache only, so a
    test can move the cache's clock without touching token exp/nbf checks."""

    def __init__(self) -> None:
        self.now = time.time()

    def time(self) -> float:
        return self.now


def _cache_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    import contact_ops.services.brigade_jwt_verifier as b

    clock = _Clock()
    monkeypatch.setattr(b, "time", clock)
    return clock


def test_jwks_outage_after_ttl_costs_one_fetch_per_backoff_window(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.services.brigade_jwt_verifier import (
        BRIGADE_JWKS_RETRY_BACKOFF_SECONDS,
        BRIGADE_JWKS_TTL_SECONDS,
    )

    key = _rsa_keypair("brigade-key-1")
    jwks = _CountingJWKS(monkeypatch, [key["jwk"]])
    clock = _cache_clock(monkeypatch)
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    assert jwks.fetches == 1
    token = _token(settings, key["private_key"], "brigade-key-1")

    # The TTL runs out while the JWKS endpoint is down.
    jwks.down = True
    clock.now += BRIGADE_JWKS_TTL_SECONDS + 1
    for _ in range(25):
        result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)
        # Prior keys are kept through the outage: a valid token still verifies.
        assert result.valid is True
    assert jwks.fetches == 2, "an outage must cost one fetch per window, not one per request"

    # Still inside the window: nothing more.
    clock.now += BRIGADE_JWKS_RETRY_BACKOFF_SECONDS - 1
    assert _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 2

    # The window passes: exactly one retry per window while it stays down.
    clock.now += 2
    for _ in range(25):
        assert _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 3

    # The endpoint comes back: the next window's fetch succeeds and the normal
    # TTL applies again (no fetch per request).
    jwks.down = False
    clock.now += BRIGADE_JWKS_RETRY_BACKOFF_SECONDS + 1
    for _ in range(25):
        assert _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 4


def test_jwks_outage_at_cold_start_denies_without_a_fetch_per_request(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.services.brigade_jwt_verifier import BRIGADE_JWKS_RETRY_BACKOFF_SECONDS

    key = _rsa_keypair("brigade-key-1")
    jwks = _CountingJWKS(monkeypatch, [key["jwk"]])
    jwks.down = True
    clock = _cache_clock(monkeypatch)
    cache = BrigadeJWKSCache(settings)
    cache.prime()  # the boot-time prime fails
    assert jwks.fetches == 1
    token = _token(settings, key["private_key"], "brigade-key-1")

    for _ in range(25):
        result = _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache)
        # No keys were ever fetched: fail closed.
        assert result.valid is False
        assert result.reason == "kid-not-found"
    assert jwks.fetches == 1

    # Once the endpoint is back and the window has passed, the same token verifies.
    jwks.down = False
    clock.now += BRIGADE_JWKS_RETRY_BACKOFF_SECONDS + 1
    assert _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 2


def test_unknown_kid_flood_forces_one_fetch_per_backoff_window(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contact_ops.services.brigade_jwt_verifier import BRIGADE_JWKS_RETRY_BACKOFF_SECONDS

    key = _rsa_keypair("brigade-key-1")
    attacker = _rsa_keypair("not-a-brigade-key")
    jwks = _CountingJWKS(monkeypatch, [key["jwk"]])
    clock = _cache_clock(monkeypatch)
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    assert jwks.fetches == 1

    # Anyone can send a well-formed RS256 token with a kid we have never seen.
    for n in range(25):
        forged = _token(settings, attacker["private_key"], f"unknown-kid-{n}")
        result = _verify_brigade_jwt_with_reason(forged, settings=settings, jwks_cache=cache)
        assert result.valid is False
        assert result.reason == "kid-not-found"
    assert jwks.fetches == 2, "a healthy endpoint: one kid-miss fetch per window"

    # The real key keeps verifying throughout, with no fetch.
    good = _token(settings, key["private_key"], "brigade-key-1")
    assert _verify_brigade_jwt_with_reason(good, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 2

    # Next window: one more, and a key published in the meantime is picked up
    # by that single fetch (rotation still works under a flood).
    rotated = _rsa_keypair("brigade-key-2")
    jwks.keys = [key["jwk"], rotated["jwk"]]
    clock.now += BRIGADE_JWKS_RETRY_BACKOFF_SECONDS + 1
    new_token = _token(settings, rotated["private_key"], "brigade-key-2")
    assert _verify_brigade_jwt_with_reason(new_token, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 3
    for n in range(25):
        forged = _token(settings, attacker["private_key"], f"other-unknown-kid-{n}")
        assert not _verify_brigade_jwt_with_reason(
            forged, settings=settings, jwks_cache=cache
        ).valid
    assert jwks.fetches == 3


def test_kid_miss_right_after_prime_still_refreshes_for_rotation(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rate limit must not delay the FIRST kid-miss refresh: a key rotated
    seconds after boot is picked up by the first token that carries it."""
    old = _rsa_keypair("brigade-key-1")
    new = _rsa_keypair("brigade-key-2")
    jwks = _CountingJWKS(monkeypatch, [old["jwk"]])
    _cache_clock(monkeypatch)
    cache = BrigadeJWKSCache(settings)
    cache.prime()
    jwks.keys = [new["jwk"]]
    token = _token(settings, new["private_key"], "brigade-key-2")

    assert _verify_brigade_jwt_with_reason(token, settings=settings, jwks_cache=cache).valid
    assert jwks.fetches == 2
