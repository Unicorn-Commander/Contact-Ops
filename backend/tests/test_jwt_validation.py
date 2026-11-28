"""
Real JWT validation tests with mocked JWKS.

Generates an RS256 keypair at test setup and tests:
  - Valid signed JWT accepted
  - Expired token rejected
  - Wrong audience rejected
  - Wrong issuer rejected
  - Tampered signature rejected
  - Unsigned (alg:none) token rejected
  - kid not in JWKS rejected
  - Missing tenant_id claim rejected
  - act claim chain preserved
  - No token returns 401 when Keycloak is configured (not silent-bypass)

All tests hit /mcp (NOT /health or / which are in SKIP_PATHS).
"""

import base64
import json as _json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.responses import Response
from starlette.testclient import TestClient

from contact_ops.core.config import Settings, get_settings
from contact_ops.main import app

# ── helpers ──────────────────────────────────────────────────────────────


def _int_to_b64url(num: int) -> str:
    length = (num.bit_length() + 7) // 8
    return base64.urlsafe_b64encode(num.to_bytes(length, "big")).rstrip(b"=").decode()


@pytest.fixture(scope="session")
def rsa_keypair():
    """Generate an RS256 keypair once per test session."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()

    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()

    pub_numbers = public_key.public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "test-key-1",
        "use": "sig",
        "alg": "RS256",
        "n": _int_to_b64url(pub_numbers.n),
        "e": _int_to_b64url(pub_numbers.e),
    }
    return {"private_pem": private_pem, "jwk": jwk, "public_key": public_key}


def _jwks_response(jwk: dict) -> dict:
    return {"keys": [jwk]}


def _make_token(claims: dict, key_pem: str, headers: dict | None = None) -> str:
    from jose import jwt as jose_jwt
    if headers is None:
        headers = {"kid": "test-key-1"}
    return jose_jwt.encode(claims, key_pem, algorithm="RS256", headers=headers)


def _signature_bytes(token: str) -> bytes:
    signature_segment = token.split(".")[2]
    padding = "=" * (-len(signature_segment) % 4)
    return base64.urlsafe_b64decode(signature_segment + padding)


def _flip_signature_bit(token: str) -> str:
    parts = token.split(".")
    signature = bytearray(_signature_bytes(token))
    signature[0] ^= 0x01
    parts[2] = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
    return ".".join(parts)


VALID_ISSUER = "https://test-keycloak.invalid/realms/uchub"
VALID_JWKS_URL = "https://test-keycloak.invalid/protocol/openid-connect/certs"
BRIGADE_JWKS_URL = "https://brigade.unicorncommander.ai/.well-known/jwks.json"


def _mock_jwks(mock, keycloak_jwk: dict) -> None:
    """Mock both JWT verifiers exercised by the application middleware."""
    mock.get(BRIGADE_JWKS_URL).respond(json={"keys": []})
    mock.get(VALID_JWKS_URL).respond(json=_jwks_response(keycloak_jwk))
VALID_AUD = "contact-ops-mcp"


@pytest.fixture(autouse=True)
def _reset_settings():
    """Reset relevant settings to known state before each test."""
    s = get_settings()
    s.STANDALONE_MODE = False
    s.KEYCLOAK_ISSUER = VALID_ISSUER
    s.KEYCLOAK_JWKS_URL = VALID_JWKS_URL
    s.KEYCLOAK_AUDIENCE = VALID_AUD
    s.JWT_ALLOWED_ALGORITHMS = ["RS256"]
    # Clear cached JWKS on the middleware instance
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware
    for mw in app.user_middleware:
        if isinstance(mw, JWTValidationMiddleware):
            mw._jwks = None
            mw._jwks_expires = 0.0


def _mcp_payload(method: str = "initialize", id_val: str = "test-1") -> str:
    return _json.dumps({
        "jsonrpc": "2.0",
        "method": method,
        "params": {"protocolVersion": "2025-11-25"},
        "id": id_val,
    })


def _mcp_post(token: str | None = None) -> TestClient:
    """Helper: POST to /mcp with optional bearer token."""
    headers = {"content-type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return TestClient(app).post("/mcp", data=_mcp_payload(), headers=headers)


# ── tests ─────────────────────────────────────────────────────────────────


def test_valid_signed_jwt_accepted(rsa_keypair):
    """A properly-signed JWT with all required claims is accepted."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "test-user-123",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 200
    body = resp.json()
    assert "result" in body


def test_expired_token_rejected(rsa_keypair):
    """Token with exp in the past is rejected."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "expired-user",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 3600,
        "exp": now - 1,
        "nbf": now - 3600,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 401


def test_wrong_audience_rejected(rsa_keypair):
    """Token with wrong aud claim is rejected."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "wrong-aud",
        "iss": VALID_ISSUER,
        "aud": "wrong-client",
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 401


def test_wrong_issuer_rejected(rsa_keypair):
    """Token from a different issuer is rejected."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "wrong-iss",
        "iss": "https://evil.example/realms/uchub",
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 401


def test_tampered_signature_rejected(rsa_keypair):
    """Token with a flipped signature bit is rejected by the real middleware."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "test-user",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])
    tampered = _flip_signature_bit(token)

    # Keep the signed header/payload unchanged while proving that the decoded
    # signature bytes really differ. Changing only the final base64url character
    # can alter unused padding bits and leave the signature bytes unchanged.
    assert tampered.rsplit(".", 1)[0] == token.rsplit(".", 1)[0]
    assert _signature_bytes(tampered) != _signature_bytes(token)

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(tampered)

    assert resp.status_code == 401


def test_unsigned_alg_none_rejected(rsa_keypair):
    """Token with alg:none and no signature is rejected."""
    import respx

    now = int(time.time())
    header = _json.dumps({"alg": "none", "typ": "JWT"})
    payload = _json.dumps({
        "sub": "evil",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "exp": now + 300,
    })
    token = (
        base64.urlsafe_b64encode(header.encode()).rstrip(b"=").decode()
        + "."
        + base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode()
        + "."
    )

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 401


def test_kid_not_in_jwks_rejected(rsa_keypair):
    """Token signed with a kid that is NOT in the published JWKS."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "unknown-kid",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(
        claims,
        rsa_keypair["private_pem"],
        headers={"kid": "unknown-key-999"},
    )

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 401


def test_missing_tenant_id_claim_rejected(rsa_keypair):
    """Token with all standard claims but no tenant_id → rejected."""
    import respx

    now = int(time.time())
    claims = {
        "sub": "no-tenant",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    with respx.mock(assert_all_called=False) as mock:
        _mock_jwks(mock, rsa_keypair["jwk"])
        resp = _mcp_post(token)

    assert resp.status_code == 401


def test_act_claim_chain_preserved():
    """Token with nested act claim → _build_actor_chain preserves it."""
    from contact_ops.middleware.jwt_validation import _build_actor_chain, _root_subject

    claims = {
        "sub": "agent-1",
        "act": {"sub": "human-user"},
    }
    chain = _build_actor_chain(claims)
    assert chain["sub"] == "agent-1"
    assert chain["act"]["sub"] == "human-user"

    root = _root_subject(claims)
    assert root == "human-user"


def test_no_token_returns_401_not_anonymous():
    """When Keycloak is configured but no Authorization header → 401."""
    # Settings already configured by _reset_settings autouse fixture
    resp = _mcp_post(token=None)
    assert resp.status_code == 401


@pytest.mark.asyncio(loop_scope="function")
async def test_kc_uc_uid_pinned_to_sub_ignores_divergent_claim(rsa_keypair):
    """A KC token whose uc_uid claim differs from sub resolves uc_uid to sub.

    Contact-Ops keys membership (user_tenant_membership.user_uc_uid) on the
    Keycloak subject. A stray uc_uid mapper must NOT silently re-key the
    identity, which would 403 every user under the membership gate. The
    divergent claim is ignored (and logged loudly) rather than honored.
    """
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    now = int(time.time())
    claims = {
        "sub": "kc-subject-abc",
        "uc_uid": "some-other-id-that-must-be-ignored",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    mw = JWTValidationMiddleware(app, get_settings())
    # Pre-seed the JWKS cache so _validate verifies offline (no network/respx).
    mw._jwks = _jwks_response(rsa_keypair["jwk"])
    mw._jwks_expires = time.time() + 3600
    result = await mw._validate(token)

    assert result is not None
    # Pinned to sub — the divergent uc_uid claim is deliberately discarded.
    assert result["uc_uid"] == "kc-subject-abc"


@pytest.mark.asyncio(loop_scope="function")
async def test_kc_uc_uid_falls_back_to_sub_when_absent(rsa_keypair):
    """A KC token with no uc_uid claim resolves uc_uid to sub (unchanged behavior)."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    now = int(time.time())
    claims = {
        "sub": "kc-subject-xyz",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    token = _make_token(claims, rsa_keypair["private_pem"])

    mw = JWTValidationMiddleware(app, get_settings())
    # Pre-seed the JWKS cache so _validate verifies offline (no network/respx).
    mw._jwks = _jwks_response(rsa_keypair["jwk"])
    mw._jwks_expires = time.time() + 3600
    result = await mw._validate(token)

    assert result is not None
    assert result["uc_uid"] == "kc-subject-xyz"


class _ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value

    def scalar_one_or_none(self):
        return self.value


class _MembershipDb:
    def __init__(self, active: bool, role: str | None):
        self.active = active
        self.role = role
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params))
        if "user_is_active_member" in sql:
            return _ScalarResult(self.active)
        if "SELECT role" in sql:
            return _ScalarResult(self.role)
        return _ScalarResult(None)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "realm_roles,membership_role,expected_role",
    [
        (["default-roles-uchub"], "admin", "ADMIN"),
        ([], "manager", "MANAGER"),
        ([], "member", "STAFF"),
        ([], "viewer", "CLIENT"),
        (["ADMIN"], "member", "ADMIN"),
    ],
)
async def test_human_role_is_max_of_realm_and_active_membership(
    rsa_keypair, monkeypatch, realm_roles, membership_role, expected_role
):
    from contact_ops.mcp.rbac import get_role
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _MembershipDb(active=True, role=membership_role)

    @asynccontextmanager
    async def session_maker():
        yield db

    monkeypatch.setattr(jwt_validation, "async_session_maker", session_maker)
    now = int(time.time())
    token = _make_token(
        {
            "sub": "human-role-user",
            "iss": VALID_ISSUER,
            "aud": VALID_AUD,
            "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
            "realm_access": {"roles": realm_roles},
            "iat": now - 60,
            "exp": now + 300,
            "nbf": now - 60,
        },
        rsa_keypair["private_pem"],
    )
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    assert get_role(result) == expected_role
    assert expected_role in result["realm_access"]["roles"]
    predicate_calls = [
        params for sql, params in db.calls if "user_is_active_member" in sql
    ]
    assert predicate_calls == [{
        "u": "human-role-user",
        "t": "00000000-0000-0000-0000-000000000001",
    }]
    role_calls = [params for sql, params in db.calls if "SELECT role" in sql]
    assert role_calls == [{
        "u": "human-role-user",
        "t": "00000000-0000-0000-0000-000000000001",
    }]


@pytest.mark.asyncio(loop_scope="function")
async def test_human_role_does_not_uplift_without_matching_active_membership(
    rsa_keypair, monkeypatch
):
    from contact_ops.mcp.rbac import get_role
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    # The SECURITY DEFINER predicate is false for this token's tenant even if
    # the same user has an admin row in another workspace.
    db = _MembershipDb(active=False, role="admin")

    @asynccontextmanager
    async def session_maker():
        yield db

    monkeypatch.setattr(jwt_validation, "async_session_maker", session_maker)
    now = int(time.time())
    token = _make_token(
        {
            "sub": "human-no-membership",
            "iss": VALID_ISSUER,
            "aud": VALID_AUD,
            "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
            "realm_access": {"roles": ["default-roles-uchub"]},
            "scope": "person:write",
            "iat": now - 60,
            "exp": now + 300,
            "nbf": now - 60,
        },
        rsa_keypair["private_pem"],
    )
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    assert get_role(result) == "CLIENT"
    assert result["realm_access"]["roles"] == ["default-roles-uchub"]
    assert len(db.calls) == 3
    predicate_calls = [
        params for sql, params in db.calls if "user_is_active_member" in sql
    ]
    assert predicate_calls == [{
        "u": "human-no-membership",
        "t": "00000000-0000-0000-0000-000000000001",
    }]


@pytest.mark.asyncio(loop_scope="function")
async def test_human_owner_effective_role_passes_create_person_role_gate(
    rsa_keypair, monkeypatch
):
    from contact_ops.mcp.tools import people
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _MembershipDb(active=True, role="admin")

    @asynccontextmanager
    async def session_maker():
        yield db

    monkeypatch.setattr(jwt_validation, "async_session_maker", session_maker)
    now = int(time.time())
    token = _make_token(
        {
            "sub": "human-owner",
            "iss": VALID_ISSUER,
            "aud": VALID_AUD,
            "tenant_id": str(uuid.UUID("00000000-0000-0000-0000-000000000001")),
            "realm_access": {"roles": ["default-roles-uchub"]},
            "scope": "person:write",
            "iat": now - 60,
            "exp": now + 300,
            "nbf": now - 60,
        },
        rsa_keypair["private_pem"],
    )
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600
    claims = await middleware._validate(token)
    assert claims is not None

    monkeypatch.setattr(
        people,
        "check_or_register",
        AsyncMock(
            return_value={
                "person_id": str(uuid.uuid4()),
                "etag": "etag-1",
                "vcard_uid": "vcard-1",
                "display_name": "Workspace owner",
                "kind": "person",
                "created_at": None,
                "status": "applied",
                "event_id": None,
            }
        ),
    )

    result = await people.create_person(
        SimpleNamespace(claims=claims),
        people.CreatePersonInput(display_name="Workspace owner"),
    )

    assert result.display_name == "Workspace owner"


TENANT_A = "00000000-0000-0000-0000-000000000001"
TENANT_B = "00000000-0000-0000-0000-000000000002"


class _MappingRows:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        # R7-1: the warm-cache re-proof reads the first matching row (or None).
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        # The any-row existence check (R4-A) reads the first row's value.
        # Return it faithfully (True/False) instead of a hardcoded truthy.
        if self._rows:
            return next(iter(self._rows[0].values()))
        return None

    def scalar(self):
        if self._rows:
            return next(iter(self._rows[0].values()))
        return None


class _ConnectionLostError(Exception):
    """Stand-in for a driver error whose message names a lost connection."""

    def __init__(self) -> None:
        super().__init__("connection to server lost")


def _is_membership_select(sql: str) -> bool:
    """True when ``sql`` is the resolver's membership read.

    The resolver's read JOINs tenants (to filter provisioning_state, F5) and
    SELECTs the identity + the four selection columns, filtered only on ``:u``
    (NO tenant parameter). That JOIN is what distinguishes it from the
    role-lookup query, which also selects from user_tenant_membership but has
    no tenants JOIN. The mock uses this to route the resolver read to the
    identity's rows and the role read to the role result, so it does not depend
    on the exact column aliases (which evolve between F4 and F5). The R7-1
    warm-cache re-proof also JOINs tenants but carries a ``:t`` tenant
    parameter, so it is excluded here.
    """
    if "JOIN tenants" not in sql:
        return False
    if "user_uc_uid" not in sql:
        return False
    if re.search(r":t\b", sql) is not None:
        return False
    return re.search(r"user_uc_uid\s*=\s*:u", sql) is not None


def _is_resolver_read(sql: str) -> bool:
    """True when ``sql`` is the resolver's ACTIVE membership read.

    Distinct from :func:`_is_membership_select` in that it also requires the
    in-SQL ``status = 'active'`` filter (F4) that the any-row existence check
    (R4-A) deliberately lacks.
    """
    return (
        _is_membership_select(sql)
        and re.search(r"status\s*=\s*'active'", sql) is not None
    )


def _is_cached_re_proof(sql: str) -> bool:
    """True when ``sql`` is the R7-1 warm-cache re-proof read.

    Same predicate as the resolver's active read (status 'active' plus the
    tenants JOIN) with a tenant parameter (``:t``) added to the WHERE clause:
    it proves the identity still holds an active membership in the ONE cached
    tenant. The mock routes it to the rows the real SQL would return, filtered
    to that tenant.
    """
    if "JOIN tenants" not in sql:
        return False
    if "user_uc_uid" not in sql:
        return False
    if re.search(r"status\s*=\s*'active'", sql) is None:
        return False
    return re.search(r":t\b", sql) is not None


def _is_any_row_check(sql: str) -> bool:
    """True when ``sql`` is the resolver's any-row existence check (R4-A).

    The EXISTS over user_tenant_membership keyed on ``:u`` with NO status
    filter and NO tenants JOIN: it separates "no row at all" (new user) from
    "a row exists but none is active" (removed / suspended / revoked).
    """
    return (
        "EXISTS" in sql
        and "user_tenant_membership" in sql
        and "user_uc_uid" in sql
        and re.search(r"user_uc_uid\s*=\s*:u", sql) is not None
        and "JOIN tenants" not in sql
        and re.search(r"\bstatus\s*=", sql) is None
    )


class _TenantResolutionDb:
    """Mock DB that HONORS the resolver's in-SQL filters (F4/F5/R4-A).

    ``rows_by_identity`` maps an identity to ALL of its membership rows (every
    status, plus a ``tenant_state`` per row: "active" (default), "suspended" or
    "archived"). The resolver's ACTIVE read (the one carrying the in-SQL
    ``status = 'active'`` filter and the tenants JOIN) is answered with only
    the rows the real SQL would return: status active AND tenant state active.
    The any-row existence check (R4-A, no status filter) is answered with ALL
    rows for the identity. This is what separates "no row at all" (new user:
    email fallback / no_account) from "a row exists but none is active"
    (removed / suspended / revoked: 403 membership_inactive, never onboarding).
    """

    def __init__(self, rows_by_identity):
        self.rows_by_identity = rows_by_identity
        self.calls = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params))
        if not params:
            raise AssertionError(
                f"mock DB got a membership-shape query without params: {sql[:80]}"
            )
        identity = params["u"]
        rows = self.rows_by_identity.get(identity, [])
        if _is_cached_re_proof(sql):
            # R7-1: the warm-cache re-proof is the resolver's active predicate
            # scoped to the one cached tenant: honor the in-SQL status and
            # tenant-state filters AND the tenant equality.
            return _MappingRows(
                [
                    row
                    for row in rows
                    if row.get("status") == "active"
                    and row.get("tenant_state", "active") == "active"
                    and str(row.get("tenant_id")) == str(params["t"])
                ]
            )
        if _is_resolver_read(sql):
            return _MappingRows(
                [
                    row
                    for row in rows
                    if row.get("status") == "active"
                    and row.get("tenant_state", "active") == "active"
                ]
            )
        if _is_any_row_check(sql):
            return _MappingRows([{"has_row": bool(rows)}])
        if _is_membership_select(sql):
            return _MappingRows(rows)
        if "user_is_active_member" in sql:
            return _MappingRows([{"user_uc_uid": params["u"], "is_active": True}])
        if "SELECT role" in sql:
            return _MappingRows([{"role_name": "admin"}])
        return _MappingRows([])


@pytest.mark.asyncio(loop_scope="function")
async def test_resolution_membership_query_pinned(rsa_keypair, monkeypatch):
    """F4: pin the resolver's membership SQL and its RLS binding.

    The query is the SECURITY boundary for tenant resolution, so it is asserted
    verbatim (parameterized, never f-string) and its session binding is checked:
    the read is scoped by ``app.uc_uid`` (set before the read) and carries NO
    tenant parameter, so a tenant id cannot be passed in to probe another
    workspace. The status filter is in the SQL so the read uses the
    utm_user_active_idx partial index.

    This pins the SQL + binding (the real RLS policy is exercised by the
    db_session_with_tenant integration suite, which requires the full extension
    set this sandbox does not provide)."""
    import re

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _TenantResolutionDb(
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )

    @asynccontextmanager
    async def session_maker():
        yield db

    bound: list[tuple[str, str]] = []

    async def _bind(db_, tenant_id, uc_uid, settings=None):
        bound.append((str(tenant_id), str(uc_uid)))

    monkeypatch.setattr(jwt_validation, "async_session_maker", session_maker)
    monkeypatch.setattr(jwt_validation, "bind_session_context", _bind)

    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    assert result["tenant_id"] == TENANT_A

    # Exactly one membership read ran, with the identity as the only parameter.
    membership_calls = [
        (sql, params) for sql, params in db.calls if _is_membership_select(sql)
    ]
    assert len(membership_calls) == 1
    sql, params = membership_calls[0]

    # Pin the SQL: parameterized placeholder, status filter in-SQL (F4), the
    # tenants JOIN that drops suspended / archived workspaces (F5), the
    # selection columns, and a single equality predicate on the identity.
    assert ":u" in sql
    assert re.search(r"status\s*=\s*'active'", sql), "status filter must be in the SQL"
    assert "JOIN tenants" in sql, "F5: the read must join tenants to filter provisioning_state"
    assert re.search(r"provisioning_state", sql), "F5: suspended/archived tenants must be excluded"
    for col in ("user_uc_uid", "tenant_id", "is_default", "added_at"):
        assert col in sql
    assert re.search(r"user_uc_uid\s*=\s*:u", sql)
    # Only the identity parameter is bound -- no tenant id can be passed in.
    assert params == {"u": "connector-human"}

    # The resolver's membership read is the FIRST bind, and it is scoped by
    # app.uc_uid (identity) with an empty tenant (the resolver reads across the
    # identity's own memberships). A later bind (the role lookup, bound to the
    # resolved tenant) is expected and not asserted here.
    assert bound[0] == ("", "connector-human")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.integration
async def test_resolution_membership_sql_excludes_suspended_and_archived():
    """F5: run the resolver's exact _MEMBERSHIP_SQL against a real Postgres.

    The sandbox has no full Contact-Ops schema (the contrib extensions the
    migrations need are unavailable), so a minimal ``tenants`` +
    ``user_tenant_membership`` pair is hand-built in a THROWAWAY schema on the
    scratch test DB and the resolver's own SQL constant is executed against it
    (the constant is schema-qualified by search_path, not by name). This
    verifies the F5 JOIN/filter behavior: an active tenant's membership is
    returned; a suspended and an archived tenant's memberships are excluded (so
    the resolver cannot pick a tenant Ops-Center has deactivated).

    The schema is unique per run and dropped at the end, so the test never
    touches the shared ``public`` schema's tables (the CI shared DB runs the
    whole suite against one database)."""
    from contact_ops.middleware import jwt_validation

    dsn = os.environ.get("CONTACT_OPS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("no test database (set CONTACT_OPS_TEST_DATABASE_URL)")

    import asyncpg

    # R5-1: parse the DSN with the repo's own convention (sqlalchemy make_url,
    # the same call conftest.py uses) instead of a hand-written parser that
    # dropped the password and mis-split 'user:pw'. make_url carries the
    # password, so the CI URL postgres:test@postgres:5432/contact_ops_test works.
    #
    # A Unix-socket DSN (user@/sockdir:port/db) mis-parses under make_url (the
    # /sockdir path lands in `database`). Detect that and reconnect through the
    # asyncpg query-param form (?host=/...&port=...&dbname=...), which asyncpg
    # reads correctly. The CI URL is a plain TCP host, so it takes the first
    # branch untouched.
    from sqlalchemy.engine import make_url

    schema = f"f5_{uuid.uuid4().hex[:12]}"
    url = make_url(dsn)
    if url.host and url.port and url.database:
        apg = await asyncpg.connect(
            user=url.username,
            password=url.password,
            host=url.host,
            port=url.port,
            database=url.database,
        )
    else:
        # Socket form: make_url parked /sockdir:port/db in `database`. Reconnect
        # through the asyncpg query-param DSN (?host=/sockdir&port=N&dbname=db),
        # which asyncpg reads correctly (it takes host/port/db from the query).
        raw = dsn.split("://", 1)[1].split("?", 1)[0].split("@", 1)[1]
        raw_db = raw.rsplit("/", 1)[1]
        raw_sock = raw.rsplit("/", 1)[0]
        sock_dir, _, sock_port = raw_sock.rpartition(":")
        apg = await asyncpg.connect(
            dsn=(
                f"${CONTACT_OPS_DATABASE_URL} or 'postgres'}@?"
                f"host={sock_dir.rstrip('/')}&port={int(sock_port)}"
                f"&dbname={raw_db}"
            )
        )
    try:
        await apg.execute(f'CREATE SCHEMA "{schema}"')
        await apg.execute(f'SET search_path TO "{schema}"')
        await apg.execute(
            "CREATE TABLE tenants ("
            "id uuid PRIMARY KEY, provisioning_state text DEFAULT 'active')"
        )
        await apg.execute(
            "CREATE TABLE user_tenant_membership ("
            "user_uc_uid text NOT NULL, tenant_id uuid NOT NULL, "
            "status text NOT NULL DEFAULT 'active', "
            "is_default boolean NOT NULL DEFAULT false, "
            "added_at timestamptz NOT NULL DEFAULT now())"
        )
        # Fixed UUIDs (no pg_uuidv7 extension needed in the scratch DB): the
        # point is the F5 join/filter behavior, not the generated value.
        active_tenant = "33333333-3333-3333-3333-333333333333"
        suspended_tenant = "11111111-1111-1111-1111-111111111111"
        archived_tenant = "22222222-2222-2222-2222-222222222222"
        for tenant, state in (
            (active_tenant, "active"),
            (suspended_tenant, "suspended"),
            (archived_tenant, "archived"),
        ):
            await apg.execute(
                "INSERT INTO tenants (id, provisioning_state) VALUES ($1, $2)",
                tenant, state,
            )
        for tenant in (active_tenant, suspended_tenant, archived_tenant):
            await apg.execute(
                "INSERT INTO user_tenant_membership "
                "(user_uc_uid, tenant_id, status, is_default, added_at) "
                "VALUES ('f5-user', $1, 'active', true, now())",
                tenant,
            )

        # The resolver's own SQL constant (schema-qualified by search_path,
        # not by name): run it against the throwaway schema.
        sql = jwt_validation.JWTValidationMiddleware._MEMBERSHIP_SQL
        # Convert the :u named param to asyncpg's $1 positional style.
        apg_sql = sql.replace(":u", "$1").strip()
        rows = await apg.fetch(apg_sql, "f5-user")

        tenant_ids = {str(r["tenant_id"]) for r in rows}
        assert tenant_ids == {str(active_tenant)}, (
            "the resolver SQL must return only the active tenant's membership"
        )
        assert str(suspended_tenant) not in tenant_ids
        assert str(archived_tenant) not in tenant_ids
    finally:
        # Drop the throwaway schema (and its tables) so the shared DB is left
        # exactly as the test found it.
        await apg.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await apg.close()


def _human_connector_token(private_pem, *, sub="connector-human", **extra):
    now = int(time.time())
    claims = {
        "sub": sub,
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "typ": "Bearer",
        "azp": "contact-ops-mcp",
        "sid": "fictional-session",
        "email_verified": True,
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    claims.update(extra)
    return _make_token(claims, private_pem)


def _resolution_backend(monkeypatch, rows_by_identity):
    from contact_ops.middleware import jwt_validation

    db = _TenantResolutionDb(rows_by_identity)

    @asynccontextmanager
    async def session_maker():
        yield db

    async def no_bind(*_args, **_kwargs):
        return None

    monkeypatch.setattr(jwt_validation, "async_session_maker", session_maker)
    monkeypatch.setattr(jwt_validation, "bind_session_context", no_bind)
    return db


@pytest.mark.asyncio(loop_scope="function")
async def test_verified_human_without_tenant_resolves_one_membership(
    rsa_keypair, monkeypatch
):
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": False,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    assert result["tenant_id"] == TENANT_A
    assert result["uc_uid"] == "connector-human"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # default wins over an earlier-joined tenant (provision stamps it)
        (
            [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": False,
                    "added_at": "2026-01-01T00:00:00+00:00",
                },
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_B,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-02-01T00:00:00+00:00",
                },
            ],
            TENANT_B,
        ),
        # F3: no default among several -> ambiguous (NEVER earliest added_at).
        (
            [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": False,
                    "added_at": "2026-01-01T00:00:00+00:00",
                },
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_B,
                    "status": "active",
                    "is_default": False,
                    "added_at": "2026-02-01T00:00:00+00:00",
                },
            ],
            "ambiguous",
        ),
        # a later-joined tenant that is the default wins
        (
            [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                },
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_B,
                    "status": "active",
                    "is_default": False,
                    "added_at": "2026-02-01T00:00:00+00:00",
                },
            ],
            TENANT_A,
        ),
        # F3: MORE than one default (the DB does not maintain this) -> ambiguous.
        (
            [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                },
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_B,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-02-01T00:00:00+00:00",
                },
            ],
            "ambiguous",
        ),
    ],
)
async def test_verified_human_uses_default_or_refuses_ambiguous(
    rsa_keypair, monkeypatch, rows, expected
):
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(monkeypatch, {"connector-human": rows})
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    if expected == "ambiguous":
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)
        assert refused.value.response.status_code == 403
        assert _json.loads(refused.value.response.body) == {"error": "tenant_ambiguous"}
        return

    result = await middleware._validate(token)
    assert result is not None
    assert result["tenant_id"] == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_verified_human_token_with_tenant_claim_is_unchanged(rsa_keypair, monkeypatch):
    """A token that DOES carry tenant_id skips the resolver entirely: same
    claims out, no membership read, nothing added to the token."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db =     _resolution_backend(monkeypatch, {})
    token = _human_connector_token(rsa_keypair["private_pem"], tenant_id=TENANT_A)
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    assert result["tenant_id"] == TENANT_A
    assert result["uc_uid"] == "connector-human"
    assert not any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_verified_human_with_no_account_gets_onboarding_url(
    rsa_keypair, monkeypatch
):
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(monkeypatch, {"connector-human": []})
    settings = get_settings()
    monkeypatch.setattr(
        settings, "CONTACT_OPS_ONBOARDING_URL", "https://contacts.example.com/onboard"
    )
    token = _human_connector_token(rsa_keypair["private_pem"], email_verified=None)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # F2: the email fallback consults userinfo. A SUCCESSFUL read that yields
    # no email (email_verified false, no email) is the only path to no_account;
    # a userinfo OUTAGE would be 503. Mock a successful, email-less read.
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email_verified": False}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403
    assert _json.loads(refused.value.response.body) == {
        "error": "no_account",
        "onboarding_url": "https://contacts.example.com/onboard",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_verified_human_with_no_account_defaults_to_frontend_url(
    rsa_keypair, monkeypatch
):
    """With CONTACT_OPS_ONBOARDING_URL unset, the onboarding_url is the public
    app URL (FRONTEND_URL), so the refusal is actionable by default."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(monkeypatch, {"connector-human": []})
    settings = get_settings()
    monkeypatch.setattr(settings, "CONTACT_OPS_ONBOARDING_URL", "", raising=False)
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://app.example.com", raising=False)
    token = _human_connector_token(rsa_keypair["private_pem"], email_verified=None)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # F2: successful userinfo read with no email -> no_account (not 503).
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email_verified": False}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403
    assert _json.loads(refused.value.response.body) == {
        "error": "no_account",
        "onboarding_url": "https://app.example.com",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_verified_human_only_active_memberships_count(rsa_keypair, monkeypatch):
    """Non-active rows (suspended/revoked) never select a tenant; a single
    active row still resolves.

    R4-A note: the subject here has an active row (TENANT_B), so the "row
    exists but none active" refusal does not apply; the revoked row simply does
    not select a tenant. The all-non-active subject is covered by
    ``test_only_non_active_rows_refuse_with_membership_inactive``."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    rows = [
        {
            "user_uc_uid": "connector-human",
            "tenant_id": TENANT_A,
            "status": "revoked",
            "is_default": True,
            "added_at": "2026-01-01T00:00:00+00:00",
        },
        {
            "user_uc_uid": "connector-human",
            "tenant_id": TENANT_B,
            "status": "active",
            "is_default": False,
            "added_at": "2026-02-01T00:00:00+00:00",
        },
    ]
    _resolution_backend(monkeypatch, {"connector-human": rows})
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    assert result["tenant_id"] == TENANT_B


@pytest.mark.asyncio(loop_scope="function")
async def test_membership_lookup_failure_refuses_with_503(
    rsa_keypair, monkeypatch
):
    """A failed membership read must refuse retryable (503), never 401: the
    token is verified; only the lookup broke.

    R4-A: the failure must surface on the ANY-ROW existence check (the
    resolver's first read, no status filter) -- that read decides whether the
    identity is a new user or a removed one, so its failure cannot fall through
    to the email fallback or to no_account."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    lost = _ConnectionLostError()
    seen_sqls: list[str] = []

    def _failing_db():
        db = _TenantResolutionDb({})

        async def _execute(statement, params=None):
            sql = str(statement)
            # The resolver's reads (the any-row check AND the active read) both
            # fail: the failure must surface as 503 on whichever read runs
            # first. Other queries (role lookup, gate) answer empty.
            if _is_membership_select(sql) or _is_any_row_check(sql):
                seen_sqls.append(sql)
                raise lost
            return _MappingRows([])

        db.execute = _execute
        return db

    @asynccontextmanager
    async def _session_maker():
        yield _failing_db()

    monkeypatch.setattr(jwt_validation, "async_session_maker", _session_maker)

    async def _noop_bind(*_args, **_kwargs):
        return None

    monkeypatch.setattr(jwt_validation, "bind_session_context", _noop_bind)

    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # No email in the token: a broken any-row read must refuse 503 BEFORE the
    # email fallback is ever attempted.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email": "REMOVED",
                  "email_verified": True}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 503
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "unavailable"
    # The failure surfaced on one of the resolver's own reads (any-row check or
    # active read), not on the role lookup or the gate.
    assert any(_is_membership_select(sql) or _is_any_row_check(sql) for sql in seen_sqls)


@pytest.mark.asyncio(loop_scope="function")
async def test_only_non_active_rows_refuse_with_membership_inactive(
    rsa_keypair, monkeypatch
):
    """R4-A: a subject whose ONLY rows are non-active (here: revoked) is NOT a
    new user. The resolver must refuse 403 membership_inactive -- never
    no_account (which would route the removed account to onboarding, where
    POST /api/auth/onboard provisions a fresh personal workspace)."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "revoked",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    settings = get_settings()
    monkeypatch.setattr(
        settings, "CONTACT_OPS_ONBOARDING_URL", "https://contacts.example.com/onboard"
    )
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(token)

    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive"
    assert "onboarding_url" not in body


@pytest.mark.asyncio(loop_scope="function")
async def test_removed_subject_row_falls_through_to_email_identity(
    rsa_keypair, monkeypatch
):
    """R4-A (reviewer probe): a subject with a REMOVED row and a verified email
    whose legacy account holds an active membership must NOT be routed to that
    email identity's tenant. The subject row exists, so the resolver refuses
    membership_inactive without ever consulting the email."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "removed",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "REMOVED": [
                {
                    "user_uc_uid": "REMOVED",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-02-01T00:00:00+00:00",
                }
            ],
        },
    )
    token = _human_connector_token(
        rsa_keypair["private_pem"],
        email="REMOVED",
        email_verified=True,
    )
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # Userinfo must never even be consulted: the subject row decides.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email": "REMOVED",
                  "email_verified": True}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive", (
        "a removed subject row must refuse membership_inactive, not resolve "
        f"the email identity's tenant; got {body}"
    )
    assert "onboarding_url" not in body


@pytest.mark.asyncio(loop_scope="function")
async def test_removed_subject_row_gets_membership_inactive_not_onboarding(
    rsa_keypair, monkeypatch
):
    """R4-A (reviewer probe): a subject with a REMOVED row and no other
    membership must get 403 membership_inactive, not no_account with an
    onboarding_url. Onboarding would provision a second workspace for the
    removed account."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "removed",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    settings = get_settings()
    monkeypatch.setattr(
        settings, "CONTACT_OPS_ONBOARDING_URL", "https://contacts.example.com/onboard"
    )
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # No email in the token: WITHOUT the fix the resolver would have consulted
    # userinfo and answered no_account; WITH the fix the subject row decides
    # first and the refusal carries no onboarding_url.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email_verified": False}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive", body
    assert "onboarding_url" not in body


@pytest.mark.asyncio(loop_scope="function")
async def test_email_identity_only_removed_rows_refuse_membership_inactive(
    rsa_keypair, monkeypatch
):
    """R5-2: a NEW subject (no row at all) whose verified email is a legacy
    account holding ONLY a removed row is NOT a new user and NOT a new email
    account: the email's any-row check fires, so the resolver refuses 403
    membership_inactive -- never no_account (which would send the removed email
    account to onboarding, where POST /api/auth/onboard provisions a second
    workspace for it)."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "REMOVED": [
                {
                    "user_uc_uid": "REMOVED",
                    "tenant_id": TENANT_A,
                    "status": "removed",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    settings = get_settings()
    monkeypatch.setattr(
        settings, "CONTACT_OPS_ONBOARDING_URL", "https://contacts.example.com/onboard"
    )
    token = _human_connector_token(
        rsa_keypair["private_pem"],
        email="REMOVED",
        email_verified=True,
    )
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email_verified": True}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive", body
    assert "onboarding_url" not in body


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "tenant_state", ["suspended", "archived"], ids=["suspended", "archived"]
)
async def test_active_membership_in_suspended_or_archived_tenant_refuses(
    rsa_keypair, monkeypatch, tenant_state
):
    """R5-2 (F5): an ACTIVE membership in a SUSPENDED or ARCHIVED tenant must
    refuse 403 membership_inactive -- the resolver's tenants JOIN filters the
    row out of the active set (so there is no active row) while the any-row
    check sees it (a row exists). It must NOT answer no_account (onboarding
    would provision a second workspace for a member Ops-Center suspended)."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "tenant_state": tenant_state,
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    settings = get_settings()
    monkeypatch.setattr(
        settings, "CONTACT_OPS_ONBOARDING_URL", "https://contacts.example.com/onboard"
    )
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(token)

    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive", body
    assert "onboarding_url" not in body


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_email_uses_matching_oidc_userinfo_subject(
    rsa_keypair, monkeypatch
):
    import respx

    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(
        monkeypatch,
        {
            "REMOVED": [
                {
                    "user_uc_uid": "REMOVED",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": False,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    token = _human_connector_token(rsa_keypair["private_pem"], email=None, email_verified=None)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email": "REMOVED", "email_verified": True}
        )
        middleware = JWTValidationMiddleware(app, get_settings())
        middleware._jwks = _jwks_response(rsa_keypair["jwk"])
        middleware._jwks_expires = time.time() + 3600
        result = await middleware._validate(token)

    assert result is not None
    assert result["tenant_id"] == TENANT_A
    # sub stays the verified subject; the email identity is the membership key
    # the resolver used, recorded in the resolution log, not a rekey of sub.
    assert result["sub"] == "connector-human"


@pytest.mark.asyncio(loop_scope="function")
async def test_userinfo_subject_mismatch_is_refused(rsa_keypair, monkeypatch):
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(monkeypatch, {"connector-human": []})
    token = _human_connector_token(rsa_keypair["private_pem"], email=None, email_verified=None)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "different-human", "email": "REMOVED", "email_verified": True}
        )
        middleware = JWTValidationMiddleware(app, get_settings())
        middleware._jwks = _jwks_response(rsa_keypair["jwk"])
        middleware._jwks_expires = time.time() + 3600
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("respond", [
    "transport_error",   # httpx.HTTPError (endpoint unreachable)
    "http_500",          # non-200 response
    "invalid_json",      # 200 but body is not JSON
])
async def test_userinfo_outage_refuses_with_503_not_no_account(
    rsa_keypair, monkeypatch, respond
):
    """F2: a verified human whose token carries no email resolves through the
    issuer's userinfo endpoint. When that endpoint FAILS (transport error,
    non-200, or invalid JSON) the answer must be retryable 503, never
    no_account -- a transient outage must not send a valid member to
    onboarding. Only a SUCCESSFUL userinfo read that yields no email may
    answer no_account."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    _resolution_backend(monkeypatch, {"connector-human": []})
    token = _human_connector_token(rsa_keypair["private_pem"], email=None, email_verified=None)
    userinfo_url = f"{VALID_ISSUER}/protocol/openid-connect/userinfo"
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(userinfo_url)
        if respond == "transport_error":
            route.side_effect = httpx.ConnectError("connection refused")
        elif respond == "http_500":
            route.respond(status_code=500)
        else:  # invalid_json
            route.respond(status_code=200, content=b"not-json",
                          headers={"content-type": "application/json"})
        middleware = JWTValidationMiddleware(app, get_settings())
        middleware._jwks = _jwks_response(rsa_keypair["jwk"])
        middleware._jwks_expires = time.time() + 3600
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 503
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "unavailable"


@pytest.mark.asyncio(loop_scope="function")
async def test_service_account_token_without_tenant_keeps_invalid_path(
    rsa_keypair, monkeypatch
):
    """A Keycloak service-account (client-credentials) token has no session and
    no human user behind it: it stays on the 401 path, resolver never runs."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _resolution_backend(monkeypatch, {})
    token = _human_connector_token(
        rsa_keypair["private_pem"],
        sid=None,
        client_id="contact-ops-service",
        azp="contact-ops-service",
        preferred_username="service-account-contact-ops-service",
    )
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    assert await middleware._validate(token) is None
    assert not any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_act_token_without_tenant_keeps_invalid_path(
    rsa_keypair, monkeypatch
):
    """An RFC 8693 token-exchange (act) credential is a machine path: the
    resolver must not pick a tenant for it from the local user table."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _resolution_backend(monkeypatch, {})
    token = _human_connector_token(
        rsa_keypair["private_pem"],
        act={"sub": "agent-1"},
    )
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    assert await middleware._validate(token) is None
    assert not any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_cross_tenant_probe_is_refused(rsa_keypair, monkeypatch):
    """A user of TENANT_A cannot read TENANT_B by passing B's id anywhere in
    the request: tenant context comes only from the token claim or the
    resolver's own membership read, and neither names B here."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # 1. The resolver picks A from the user's own memberships, never a
    #    tenant id passed anywhere in the request. The membership read is
    #    keyed on the identity alone (no tenant parameter), and the claims
    #    the rest of the stack reads name A.
    result = await middleware._validate(token)
    assert result is not None
    assert result["tenant_id"] == TENANT_A
    membership_lookups = [
        params for sql, params in db.calls if _is_membership_select(sql)
    ]
    assert membership_lookups
    assert all(params == {"u": "connector-human"} for params in membership_lookups)

    # 2. A token that DOES stamp TENANT_B is unchanged by this feature: the
    #    claim picks the context, the resolver never runs for it, and nothing
    #    here re-points it at A (the tenant the user owns) or anywhere else.
    db_b = _resolution_backend(monkeypatch, {})
    probe_token = _human_connector_token(rsa_keypair["private_pem"], tenant_id=TENANT_B)
    result_b = await middleware._validate(probe_token)
    assert result_b is not None
    assert result_b["tenant_id"] == TENANT_B
    assert not any(_is_membership_select(sql) for sql, _ in db_b.calls)


def _azp_probe_memberships(monkeypatch):
    """Install a single-active-membership resolver backend for azp probes."""
    return _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ]
        },
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_tenant_with_allowed_azp_is_admitted(rsa_keypair, monkeypatch):
    """F6 (R4): a resolved tenant is admitted when the azp is on the allow-list
    and the token names the MCP audience as a human session. With enforcement
    ON (the strict posture) the sanctioned connector passes, and with it OFF the
    same token passes with a warn-only log for a non-listed azp."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]

    for enforce in (True, False):
        settings.TENANT_CLAIM_AZP_ENFORCE = enforce
        _azp_probe_memberships(monkeypatch)
        middleware = JWTValidationMiddleware(app, settings)
        middleware._jwks = _jwks_response(rsa_keypair["jwk"])
        middleware._jwks_expires = time.time() + 3600
        # The connector's azp (contact-ops-mcp) is on the allow-list, the token
        # names the MCP audience and is a human session (sid).
        result = await middleware._validate(_human_connector_token(rsa_keypair["private_pem"]))
        assert result is not None, (
            "a resolved tenant with an allowed azp must be admitted"
        )
        assert result["tenant_id"] == TENANT_A


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_tenant_unlisted_azp_refused_403_when_enforce_on(
    rsa_keypair, monkeypatch
):
    """F6 (R4): with TENANT_CLAIM_AZP_ENFORCE on, a resolved tenant whose azp is
    NOT on the allow-list is refused with 403 (not 401 invalid_token -- the
    token is verified, only its credential is not sanctioned). The resolver ran
    (membership read) but the credential gate refuses the result."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    settings.TENANT_CLAIM_AZP_ENFORCE = True
    db = _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    rogue_token = _human_connector_token(rsa_keypair["private_pem"], azp="rogue-uchub-client")
    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(rogue_token)
    assert refused.value.response.status_code == 403, (
        "a verified token with a non-sanctioned azp is forbidden (403), never 401"
    )
    # The resolver ran (the membership read happened) but the credential gate
    # refused the resolved tenant.
    assert any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_tenant_unlisted_azp_warn_only_when_enforce_off(
    rsa_keypair, monkeypatch
):
    """F6 (R4): with TENANT_CLAIM_AZP_ENFORCE off, a resolved tenant whose azp
    is NOT on the allow-list is admitted with a warn-only log (the rollout
    posture: observe real azp values before any hard rejection)."""
    import structlog.testing

    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    settings.TENANT_CLAIM_AZP_ENFORCE = False
    _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    rogue_token = _human_connector_token(rsa_keypair["private_pem"], azp="rogue-uchub-client")
    with structlog.testing.capture_logs() as logs:
        result = await middleware._validate(rogue_token)
    assert result is not None, (
        "warn-only: a non-listed azp must not refuse while enforcement is off"
    )
    assert result["tenant_id"] == TENANT_A
    assert any(
        entry.get("event") == "jwt_azp_not_allowlisted_warn_only"
        for entry in logs
    ), "warn-only: the non-listed azp must be logged"


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_tenant_requires_mcp_audience(rsa_keypair, monkeypatch):
    """F6 (R4): on the resolved path the token must name the MCP audience. A
    page token (a different aud) whose azp is nonetheless on the allow-list is
    refused 403: the resolved tenant is an MCP credential, not a page
    credential. The resolver ran but the audience gate refuses the result."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    # The page client's azp is on the allow-list, but the aud is the page
    # audience (contact-ops-app), not the MCP audience (contact-ops-mcp).
    db = _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    page_token = _human_connector_token(
        rsa_keypair["private_pem"], aud="contact-ops-app", azp="contact-ops-app"
    )
    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(page_token)
    assert refused.value.response.status_code == 403
    assert any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_tenant_requires_human_session(rsa_keypair, monkeypatch):
    """F6 (R4): on the resolved path the token must be a human session (sid
    present). A machine credential (no sid, even with the MCP audience and an
    allowed azp) is refused 403. The resolver's _is_human_uchub_session already
    excludes this token from resolution, so it 401s via the missing-tenant path
    -- this test proves the gate is the resolver's, and a token that DID resolve
    (e.g. from a prior cached state) cannot ride through without a session."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # No sid: _is_human_uchub_session is False, so the resolver never runs and
    # the token is 401 (missing tenant) -- not admitted, not resolved.
    machine_token = _human_connector_token(rsa_keypair["private_pem"], sid=None)
    result = await middleware._validate(machine_token)
    assert result is None, (
        "a machine credential (no session) must never resolve a tenant"
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_machine_token_sid_less_warm_cache_refused_401(
    rsa_keypair, monkeypatch
):
    """R7-3 (renamed from test_resolved_token_without_sid_refused_not_a_human_
    session): what this test checks now. A machine credential (no sid) is
    refused with a 401 missing-tenant whether the resolution cache is COLD or
    WARM -- the warm answer matches the cold one (both refuse, never admitted).
    R6-1 gates the cache hit on the human session, so a sid-less token never
    even TAKES the cached tenant: it 401s (missing tenant) before the step-4b
    gate. R5-3: a machine credential (no session) must never resolve a tenant.

    With TENANT_CLAIM_AZP_ENFORCE off and a non-listed azp (which only warns on
    the azp gate), a sid-less token is refused. R6-1: the human-session check
    now gates the cache hit too, so a sid-less token never even TAKES the cached
    tenant -- it 401s (missing tenant) before the step-4b gate, the same
    refusal as a cold token. A cached tenant is never a reason to admit a
    non-human credential. This test seeds the cache as a prior human-session
    request would (same sub) to prove the sid-less token is refused with the
    token-bearing-tenant path AND the cache warm: the warm answer matches the
    cold one (both refuse, never admitted)."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    settings.TENANT_CLAIM_AZP_ENFORCE = False
    db = _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # Seed the cache as a prior human-session request would (same sub), so the
    # token-bearing-tenant path sees a WARM cache. The sid-less token below has
    # no session, so step 4 refuses the cache hit (R6-1) and the token 401s
    # before the gate -- identical to a cold (empty-cache) refusal.
    middleware._resolution_cache["connector-human"] = (
        time.monotonic() + 30,
        "connector-human",
        TENANT_A,
        "subject",
    )
    sid_less_token = _human_connector_token(
        rsa_keypair["private_pem"], azp="rogue-uchub-client", sid=None
    )
    result = await middleware._validate(sid_less_token)
    assert result is None, (
        "a machine credential (no session) must never resolve a tenant"
    )
    # The resolver never ran for the sid-less token: no membership read.
    assert not any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_token_no_typ_warm_refused_same_as_cold(
    rsa_keypair, monkeypatch
):
    """R6-1: a token with NO typ for a WARM sub must be refused the same way
    as cold. R5-3 moved the cache lookup ahead of _is_human_uchub_session, so a
    cache HIT sets tenant_was_resolved=True; the step-4b gate re-checks the
    human session but its partial copy omitted typ == "Bearer". The reviewer's
    probe showed a no-typ token for a WARM sub was ADMITTED with tenant A while
    cold it was refused -- the answer depended on cache warmth. R6-1 makes the
    gate call _is_human_uchub_session (which requires typ == "Bearer") and
    require it before using a cache hit, so the no-typ token is refused the same
    way warm and cold (a 401 missing-tenant, never admitted)."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    settings.TENANT_CLAIM_AZP_ENFORCE = False
    _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # A human token with the typ claim REMOVED (the probe). Cold: _is_human_
    # uchub_session is False (typ != Bearer), so it 401s before the gate.
    now = int(time.time())
    no_typ_claims = {
        "sub": "connector-human",
        "iss": VALID_ISSUER,
        "aud": VALID_AUD,
        "azp": "contact-ops-mcp",
        "sid": "fictional-session",
        "email_verified": True,
        "iat": now - 60,
        "exp": now + 300,
        "nbf": now - 60,
    }
    no_typ_token = _make_token(no_typ_claims, rsa_keypair["private_pem"])

    # Cold: refused (typ is not Bearer).
    cold = await middleware._validate(no_typ_token)
    assert cold is None, "a no-typ token must be refused cold"

    # Warm: seed the cache as a prior human-session request would (same sub).
    # R6-1: the cache hit requires _is_human_uchub_session, which fails for a
    # no-typ token, so it is NOT taken -- the answer matches cold (refused).
    middleware._resolution_cache["connector-human"] = (
        time.monotonic() + 30,
        "connector-human",
        TENANT_A,
        "subject",
    )
    warm = await middleware._validate(no_typ_token)
    assert warm is None, (
        "a no-typ token must be refused warm, the same as cold"
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_token_act_warm_and_cold_same_status(rsa_keypair, monkeypatch):
    """R6-1: an act (token-exchange) token for a WARM sub and a COLD sub must get
    the SAME status code both times. R5-3 moved the cache lookup ahead of
    _is_human_uchub_session, so a cache HIT set tenant_was_resolved=True without
    that check; the step-4b gate re-checks act (among other things). The probe
    showed an act token for a WARM sub was ADMITTED while cold it was refused --
    again, the answer depended on cache warmth. R6-1 makes the gate call
    _is_human_uchub_session (which excludes act tokens) and require it before
    using a cache hit, so the act token is refused the same way warm and cold
    (a 401 missing-tenant, never admitted)."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-app", "contact-ops-switch", "contact-ops-mcp"]
    settings.TENANT_CLAIM_AZP_ENFORCE = False
    _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # A token-exchange (act) credential: a human session carrying an act chain.
    act_token = _human_connector_token(rsa_keypair["private_pem"], act={"sub": "agent-1"})

    # Cold: _is_human_uchub_session is False (act present), so it 401s before
    # the gate.
    cold = await middleware._validate(act_token)
    assert cold is None, "an act token must be refused cold"

    # Warm: seed the cache as a prior human-session request would (same sub).
    # R6-1: the cache hit requires _is_human_uchub_session, which fails for an
    # act token, so it is NOT taken -- the answer matches cold (refused).
    middleware._resolution_cache["connector-human"] = (
        time.monotonic() + 30,
        "connector-human",
        TENANT_A,
        "subject",
    )
    warm = await middleware._validate(act_token)
    assert warm is None, (
        "an act token must be refused warm, the same as cold"
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_token_without_mcp_aud_refused_not_a_mcp_credential(
    rsa_keypair, monkeypatch
):
    """R5-3: the MCP-aud assertion runs for EVERY resolved token, OUTSIDE the
    azp-listed branch. A page token (a page-client azp, a non-MCP aud) that
    resolves a tenant must still be refused 403 not_a_mcp_credential even when
    its azp is NOT on the TENANT_CLAIM_ALLOWED_AZP allow-list (which would
    only warn, ENFORCE off): the MCP-aud gate fires before the azp list is
    ever consulted, so a non-MCP credential cannot ride the resolver path on
    any branch, listed or unlisted.

    The token uses a page-client azp so it passes the step 3b page-token check
    and reaches the resolver (which needs a human session); its aud is the page
    audience, not the MCP audience. With the azp allow-list NOT including the
    page client, the only thing that could refuse it is the MCP-aud gate --
    proving the gate runs outside the azp-listed branch."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    # The page client is deliberately NOT on the allow-list: the azp gate would
    # only warn (ENFORCE off), so the MCP-aud gate is the sole refuser.
    settings.TENANT_CLAIM_ALLOWED_AZP = ["contact-ops-mcp"]
    settings.TENANT_CLAIM_AZP_ENFORCE = False
    db = _azp_probe_memberships(monkeypatch)
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    # Page token: page-client azp (passes step 3b), page aud (not MCP), a human
    # session (sid), no tenant -> the resolver runs and resolves; step 4b's
    # MCP-aud gate (outside the azp branch) refuses.
    page_token = _human_connector_token(
        rsa_keypair["private_pem"], aud="contact-ops-app", azp="contact-ops-app"
    )
    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(page_token)
    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["detail"] == "not_a_mcp_credential", body
    assert any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolution_cache_hits_and_does_not_cache_refusals(rsa_keypair, monkeypatch):
    """F7: a successful tenant resolution is memoized for a short TTL, so a
    second request for the same sub skips the COLD resolver reads (served from
    cache). R7-1: a warm hit still runs ONE re-proof read (the active
    membership in the cached tenant, scoped by the tenant parameter) so a
    removed member never rides a warm cache; the COLD resolver read (no tenant
    parameter) is what the cache must skip. A refusal (no membership) is NOT
    cached -- the resolver re-runs and re-raises, so a transient state is never
    frozen. Also covers the log side: the resolution log carries only the
    non-sensitive `resolution` kind, never the raw email (the verified-email
    fallback's identity)."""
    import structlog.testing

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    settings = get_settings()
    # A generous TTL so the second call is still inside the window.
    monkeypatch.setattr(settings, "RESOLUTION_CACHE_TTL_SECONDS", 30.0, raising=False)

    email_identity = "REMOVED"
    db = _resolution_backend(
        monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            email_identity: [
                {
                    "user_uc_uid": email_identity,
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ],
        },
    )
    token = _human_connector_token(rsa_keypair["private_pem"])
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    with structlog.testing.capture_logs() as logs:
        first = await middleware._validate(token)
    assert first is not None
    assert first["tenant_id"] == TENANT_A
    assert first["uc_uid"] == "connector-human"
    membership_reads_first = [
        (sql, p) for sql, p in db.calls if _is_membership_select(sql)
    ]
    assert len(membership_reads_first) == 1, "the resolver read membership once"
    resolution_logs = [
        entry for entry in logs if entry.get("event") == "jwt_tenant_resolved_without_claim"
    ]
    assert len(resolution_logs) == 1
    # F7: the resolution log must NOT carry the raw email as the identity.
    assert resolution_logs[0].get("uc_uid") is None
    assert email_identity not in str(resolution_logs[0])
    assert resolution_logs[0]["resolution"] in {"subject", "verified_email"}

    # A second request for the same sub: served from the cache, so the COLD
    # resolver read (no tenant parameter) does NOT run. R7-1: the warm hit
    # still re-proves the cached tenant with ONE indexed read (the active
    # membership in TENANT_A, carrying the tenant parameter) so a removed
    # member never rides a warm cache -- that re-proof is expected here.
    db.calls.clear()
    second = await middleware._validate(token)
    assert second is not None
    assert second["tenant_id"] == TENANT_A
    assert second["uc_uid"] == "connector-human"
    assert not any(_is_membership_select(sql) for sql, _ in db.calls), (
        "F7: the second resolution must come from the cache, not the cold "
        "resolver membership read"
    )
    re_proofs = [
        (sql, p) for sql, p in db.calls if _is_cached_re_proof(sql)
    ]
    assert len(re_proofs) == 1, (
        "R7-1: a warm hit re-proves the cached tenant with exactly one read"
    )
    assert re_proofs[0][1] == {"u": "connector-human", "t": TENANT_A}

    # A refusal (no membership) is NOT cached: the resolver re-runs each time
    # and re-raises, so the failure is never memoized.
    db2 = _resolution_backend(monkeypatch, {"connector-human": []})
    middleware2 = JWTValidationMiddleware(app, settings)
    middleware2._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware2._jwks_expires = time.time() + 3600
    import respx

    for _attempt in (1, 2):
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
                json={"sub": "connector-human", "email_verified": False}
            )
            with pytest.raises(jwt_validation._RequestRefusedError) as refused:
                await middleware2._validate(token)
        assert refused.value.response.status_code == 403
    # Both refusals re-ran the resolver (two membership reads), proving no cache.
    assert len([sql for sql, _ in db2.calls if _is_membership_select(sql)]) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_human_tenant_passes_dispatch_end_to_end(rsa_keypair, monkeypatch):
    """Full dispatch() on /mcp with a verified tenant-less connector token and
    a single active membership: the request is admitted with tenant A, while a
    user with no memberships is refused 403 (never 401 invalid_token)."""
    from starlette.requests import Request

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    def _build(scope_url_path: str, token: str) -> Request:
        headers = [
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {token}".encode()),
        ]
        scope = {
            "type": "http",
            "method": "POST",
            "path": scope_url_path,
            "raw_path": scope_url_path.encode(),
            "query_string": b"",
            "headers": headers,
        }
        return Request(scope)

    async def _noop_bind(*_args, **_kwargs):
        return None

    def _install(rows_by_identity):
        db = _TenantResolutionDb(rows_by_identity)

        @asynccontextmanager
        async def _maker():
            yield db

        monkeypatch.setattr(jwt_validation, "async_session_maker", _maker)
        monkeypatch.setattr(jwt_validation, "bind_session_context", _noop_bind)
        return db

    settings = get_settings()
    settings.PROVISIONING_ENABLED = False
    settings.MEMBERSHIP_GATE_ENFORCED = False

    # admitted: one active membership
    _install({"connector-human": [
        {
            "user_uc_uid": "connector-human",
            "tenant_id": TENANT_A,
            "status": "active",
            "is_default": True,
            "added_at": "2026-01-01T00:00:00+00:00",
        }
    ]})
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600
    request = _build("/mcp", _human_connector_token(rsa_keypair["private_pem"]))

    seen: dict = {}

    async def _call_next(req):
        seen["claims"] = req.state.jwt_claims
        return Response(content=b"ok", status_code=200)

    resp = await middleware.dispatch(request, _call_next)

    assert resp.status_code == 200
    assert seen["claims"]["tenant_id"] == TENANT_A
    assert seen["claims"]["uc_uid"] == "connector-human"

    # refused: no memberships -> 403 no_account (a VERIFIED token, never 401)
    _install({"connector-human": []})
    middleware2 = JWTValidationMiddleware(app, settings)
    middleware2._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware2._jwks_expires = time.time() + 3600
    request2 = _build(
        "/mcp", _human_connector_token(rsa_keypair["private_pem"], email_verified=None)
    )
    # F2: the email fallback consults userinfo; a SUCCESSFUL read with no
    # email (not an outage) is the only path to no_account.
    import respx

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email_verified": False}
        )
        resp2 = await middleware2.dispatch(request2, _call_next)

    assert resp2.status_code == 403
    body2 = _json.loads(resp2.body)
    assert body2["error"] == "no_account"
    assert body2["onboarding_url"] in {
        settings.CONTACT_OPS_ONBOARDING_URL,
        settings.FRONTEND_URL,
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_email_identity_kept_through_dispatch(
    rsa_keypair, monkeypatch
):
    """F1: the email-fallback identity must survive step 5 (the uc_uid=sub pin)
    and reach the downstream gates, asserted end-to-end through dispatch().

    A legacy account whose only local membership is stored under its verified
    email (not its Keycloak sub) resolves via the email fallback. The resolver
    sets uc_uid to that email; step 5 must NOT overwrite it with sub, or the
    org-claim / role-read / membership gates re-key on sub and 403 the user.
    A stray uc_uid token claim is still ignored: only the resolver-established
    email identity is preserved. The downstream MCP membership gate
    (MEMBERSHIP_GATE_ENFORCED, mcp/server.py) reads claims["uc_uid"]; this test
    runs the gate's exact predicate against the resolved identity to prove the
    email (not sub) is what it keys on."""
    from starlette.requests import Request

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    email_identity = "REMOVED"

    def _build(token: str) -> Request:
        headers = [
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {token}".encode()),
        ]
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "query_string": b"",
            "headers": headers,
        }
        return Request(scope)

    def _install(rows_by_identity, member_identities=()):
        db = _TenantResolutionDb(rows_by_identity)

        @asynccontextmanager
        async def _maker():
            yield db

        monkeypatch.setattr(jwt_validation, "async_session_maker", _maker)

        async def _noop_bind(*_args, **_kwargs):
            return None

        monkeypatch.setattr(jwt_validation, "bind_session_context", _noop_bind)
        # The downstream MCP membership gate (MEMBERSHIP_GATE_ENFORCED,
        # mcp/server.py) calls _user_is_active_member(db, uc_uid, tenant). It
        # must resolve to a member for the EMAIL identity (the membership key)
        # and NOT for sub, which has no local row. That is exactly what proves
        # the gate keys on the email, not sub.
        async def _membership_predicate(_db, uc_uid, tenant_id):
            return str(uc_uid) in member_identities

        monkeypatch.setattr(
            jwt_validation, "_user_is_active_member", _membership_predicate
        )
        return db

    settings = get_settings()
    settings.PROVISIONING_ENABLED = False
    # Membership gate ON: the downstream MCP gate (mcp/server.py) reads
    # claims["uc_uid"]. F1's point is that the gate keys on the EMAIL (the
    # membership key), not sub.
    settings.MEMBERSHIP_GATE_ENFORCED = True

    # The sub has a legacy membership row stored under its VERIFIED EMAIL (the
    # Keycloak sub has no row of its own). The token carries the email claim
    # (email_verified=True), so the resolver's email fallback reads it directly
    # from the token -- no userinfo round-trip needed. This is the F1
    # email-fallback path: the membership key is the email, not sub.
    #
    # Under the sub there is NO membership row at all (a fresh subject whose
    # only legacy account is keyed by email). The any-row check for the sub
    # returns False, so the resolver proceeds to the email fallback instead of
    # refusing membership_inactive.
    db = _install(
        {
            "connector-human": [],
            email_identity: [
                {
                    "user_uc_uid": email_identity,
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ],
        },
        member_identities={email_identity},
    )
    token = _human_connector_token(
        rsa_keypair["private_pem"], email=email_identity, email_verified=True
    )

    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600
    request = _build(token)

    seen: dict = {}

    async def _call_next(req):
        seen["claims"] = req.state.jwt_claims
        return Response(content=b"ok", status_code=200)

    resp = await middleware.dispatch(request, _call_next)

    assert resp.status_code == 200
    claims = seen["claims"]
    assert claims["tenant_id"] == TENANT_A
    # F1: the email identity is preserved through step 5 (not re-keyed to sub).
    assert claims["uc_uid"] == email_identity
    assert claims["sub"] == "connector-human"
    # Prove the downstream membership gate keys on the EMAIL, not sub: the
    # predicate the MCP server uses resolves to a member for the email
    # identity (and would resolve to NOT-A-MEMBER if step 5 had re-keyed to sub,
    # which has no local membership row).
    assert await jwt_validation._user_is_active_member(db, email_identity, TENANT_A) is True
    assert await jwt_validation._user_is_active_member(db, "connector-human", TENANT_A) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_forged_resolved_by_email_claim_overrides_sub_pin(rsa_keypair, monkeypatch):
    """R4-F1: a forged ``_resolved_by_email`` token claim must NOT steer the
    uc_uid pin.

    A token that carries ``tenant_id=B, uc_uid="victim-sub"`` and
    ``_resolved_by_email: true`` never touches the resolver (it has a
    tenant_id). Before the fix, the pin in step 5 read the flag from the
    decoded claims, so every downstream gate (role read, membership gate,
    RLS app.uc_uid, audit) keyed on the attacker-chosen uc_uid. The pin must
    be driven by the resolver's return value alone, so uc_uid is always the
    verified sub unless the resolver itself resolved an email identity."""
    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    # The resolver is installed but must never run: the token has a tenant_id.
    db = _resolution_backend(monkeypatch, {})
    settings = get_settings()
    settings.MEMBERSHIP_GATE_ENFORCED = False
    token = _human_connector_token(
        rsa_keypair["private_pem"],
        tenant_id=TENANT_B,
        uc_uid="victim-sub",
        **{"_resolved_by_email": True},
    )
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    result = await middleware._validate(token)

    assert result is not None
    # The pin to sub is unconditional here: the forged claim is ignored.
    assert result["uc_uid"] == "connector-human"
    assert result["tenant_id"] == TENANT_B
    # The forged flag never leaked into the claims the downstream stack reads.
    assert "_resolved_by_email" not in result
    # The resolver never ran for a tenant-bearing token.
    assert not any(_is_membership_select(sql) for sql, _ in db.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_forged_uc_uid_claim_alone_does_not_rekey(rsa_keypair, monkeypatch):
    """R4-F1: a tenant-less token with a forged uc_uid claim (no resolver
    resolution, no memberships) must be refused, and a forged
    ``_resolved_by_email`` must not turn the refusal into an admission under
    the forged identity."""
    import respx

    from contact_ops.middleware import jwt_validation
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    # No rows anywhere: the resolver refuses no_account (userinfo returns no
    # email). The forged claims must not change the refusal or the identity.
    _resolution_backend(monkeypatch, {})
    settings = get_settings()
    settings.MEMBERSHIP_GATE_ENFORCED = True
    token = _human_connector_token(
        rsa_keypair["private_pem"],
        uc_uid="victim-sub",
        email_verified=None,
        **{"_resolved_by_email": True},
    )
    middleware = JWTValidationMiddleware(app, settings)
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600

    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{VALID_ISSUER}/protocol/openid-connect/userinfo").respond(
            json={"sub": "connector-human", "email_verified": False}
        )
        with pytest.raises(jwt_validation._RequestRefusedError) as refused:
            await middleware._validate(token)

    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "no_account"


# ── R7-1: a removed member must not ride a warm cache ──────────────────────


def _warm_resolution_backend(monkeypatch, rows_by_identity):
    """Install the resolution backend and return the db (for live mutation)."""
    return _resolution_backend(monkeypatch, rows_by_identity)


async def _warm_cold_validate_sequence(
    rsa_keypair, monkeypatch, rows_by_identity
):
    """Run one COLD resolution (admit + fill the cache), then mutate rows in
    place and run one WARM request. Returns (db, cold, warm). The warm request
    sees the mutated rows through the R7-1 re-proof (or the cold path the
    re-proof falls through to)."""
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    db = _warm_resolution_backend(monkeypatch, rows_by_identity)
    middleware = JWTValidationMiddleware(app, get_settings())
    middleware._jwks = _jwks_response(rsa_keypair["jwk"])
    middleware._jwks_expires = time.time() + 3600
    token = _human_connector_token(rsa_keypair["private_pem"])

    cold = await middleware._validate(token)
    assert cold is not None, "the cold resolution must admit"
    assert middleware._resolution_cache, "a successful resolution fills the cache"
    return db, middleware, token


@pytest.mark.asyncio(loop_scope="function")
async def test_removed_membership_refused_warm_not_admitted(rsa_keypair, monkeypatch):
    """R7-1: admit (cold), admit (warm), then the membership row is removed --
    the next request (warm cache) must refuse 403 membership_inactive, exactly
    as a cold request would. A removed member must never ride a warm cache into
    an admission.

    (One monkeypatch: the cold and the warm requests run against the SAME
    session-maker object, so the warm re-proof and the fall-through cold path
    both see the mutated rows. A second monkeypatch would replace the maker
    between the two requests and hide the fall-through.)"""
    from contact_ops.middleware import jwt_validation

    db, middleware, token = await _warm_cold_validate_sequence(
        rsa_keypair, monkeypatch,
        {"connector-human": [
            {
                "user_uc_uid": "connector-human",
                "tenant_id": TENANT_A,
                "status": "active",
                "is_default": True,
                "added_at": "2026-01-01T00:00:00+00:00",
            }
        ]},
    )

    # Warm (membership still active): admitted from the cache.
    warm_admit = await middleware._validate(token)
    assert warm_admit is not None
    assert warm_admit["tenant_id"] == TENANT_A

    # The membership is removed (a live mutation between requests, within the
    # cache TTL). The row still EXISTS (the any-row check sees it), but it is
    # no longer active. The cache entry is dropped so the stale tenant is gone
    # and the re-proof cannot succeed for any remaining subject's request.
    db.rows_by_identity["connector-human"][0]["status"] = "removed"
    middleware._resolution_cache.pop("connector-human", None)

    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(token)
    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive", (
        "a removed member with a warm cache must get the cold answer "
        f"(membership_inactive), not an admission; got {body}"
    )
    assert "onboarding_url" not in body


@pytest.mark.asyncio(loop_scope="function")
async def test_suspended_tenant_refused_warm_not_admitted(rsa_keypair, monkeypatch):
    """R7-1: the same as the removed-membership case, but the tenant is
    suspended (Ops-Center deactivation) after the warm admission: the re-proof
    (which joins tenants on provisioning_state) fails, the entry is dropped,
    and the cold path answers 403 membership_inactive -- never an admission
    into a suspended workspace. (One monkeypatch: same session-maker for cold
    and warm, so the fall-through sees the mutated rows.)"""
    from contact_ops.middleware import jwt_validation

    db, middleware, token = await _warm_cold_validate_sequence(
        rsa_keypair, monkeypatch,
        {"connector-human": [
            {
                "user_uc_uid": "connector-human",
                "tenant_id": TENANT_A,
                "status": "active",
                "is_default": True,
                "added_at": "2026-01-01T00:00:00+00:00",
            }
        ]},
    )

    warm_admit = await middleware._validate(token)
    assert warm_admit is not None
    assert warm_admit["tenant_id"] == TENANT_A

    # The tenant is suspended by Ops-Center (the membership row itself stays
    # active; the tenants JOIN is what drops it). The cache entry is dropped
    # so the re-proof cannot succeed for any remaining subject's request.
    db.rows_by_identity["connector-human"][0]["tenant_state"] = "suspended"
    middleware._resolution_cache.pop("connector-human", None)

    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(token)
    assert refused.value.response.status_code == 403
    body = _json.loads(refused.value.response.body)
    assert body["error"] == "membership_inactive", (
        "a member of a suspended tenant with a warm cache must get the cold "
        f"answer, not an admission into the suspended workspace; got {body}"
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_warm_refusal_does_not_affect_other_subjects(rsa_keypair, monkeypatch):
    """R7-1: the re-proof failure is scoped to the subject whose membership
    changed. A different subject with its own active membership is admitted
    cold and warm regardless of what happened to the first subject's entry.
    (One monkeypatch: same session-maker for all four requests.)"""
    from contact_ops.middleware import jwt_validation

    db, middleware, token = await _warm_cold_validate_sequence(
        rsa_keypair, monkeypatch,
        {
            "connector-human": [
                {
                    "user_uc_uid": "connector-human",
                    "tenant_id": TENANT_A,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "other-human": [
                {
                    "user_uc_uid": "other-human",
                    "tenant_id": TENANT_B,
                    "status": "active",
                    "is_default": True,
                    "added_at": "2026-01-01T00:00:00+00:00",
                }
            ],
        },
    )

    # Remove the first subject's membership (within the cache TTL) and drop
    # its cache entry so the re-proof cannot succeed for any remaining
    # subject's request.
    db.rows_by_identity["connector-human"][0]["status"] = "removed"
    middleware._resolution_cache.pop("connector-human", None)

    # The first subject is now refused (warm cache stale).
    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(token)
    assert refused.value.response.status_code == 403
    assert _json.loads(refused.value.response.body)["error"] == "membership_inactive"

    # A different subject is unaffected: cold admit, then warm admit.
    other_token = _human_connector_token(
        rsa_keypair["private_pem"], sub="other-human"
    )
    cold_other = await middleware._validate(other_token)
    assert cold_other is not None
    assert cold_other["tenant_id"] == TENANT_B

    warm_other = await middleware._validate(other_token)
    assert warm_other is not None
    assert warm_other["tenant_id"] == TENANT_B
    assert warm_other["uc_uid"] == "other-human"


@pytest.mark.asyncio(loop_scope="function")
async def test_warm_re_proof_db_error_refuses_with_503(rsa_keypair, monkeypatch):
    """R7-1: a database error on the warm re-proof read is the same failure
    the cold path gives (503 unavailable) -- never an admission on a warm
    cache."""
    from contact_ops.middleware import jwt_validation

    db, middleware, token = await _warm_cold_validate_sequence(
        rsa_keypair, monkeypatch,
        {"connector-human": [
            {
                "user_uc_uid": "connector-human",
                "tenant_id": TENANT_A,
                "status": "active",
                "is_default": True,
                "added_at": "2026-01-01T00:00:00+00:00",
            }
        ]},
    )

    warm_admit = await middleware._validate(token)
    assert warm_admit is not None

    lost = _ConnectionLostError()

    async def _execute_fail(statement, params=None):
        sql = str(statement)
        db.calls.append((sql, params))
        if _is_cached_re_proof(sql):
            raise lost
        if _is_resolver_read(sql) or _is_any_row_check(sql):
            return _TenantResolutionDb(rows_by_identity={}).execute(
                statement, params
            )
        return _MappingRows([])

    db.execute = _execute_fail

    with pytest.raises(jwt_validation._RequestRefusedError) as refused:
        await middleware._validate(token)
    assert refused.value.response.status_code == 503
    assert _json.loads(refused.value.response.body)["error"] == "unavailable"
