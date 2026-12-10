"""F15: the Contact-Ops page's own sign-in token is accepted at /mcp, for its own tenant only.

The SPA signs in through the ``contact-ops-app`` client and sends that access
token as the bearer on ``POST /mcp`` (frontend/src/lib/mcp.ts). The documented
client topology (docs/KEYCLOAK_CLIENTS.md) gives such a token
``aud=contact-ops-app``; the SPA never performs the RFC 8693 exchange to
``aud=contact-ops-mcp`` the docs describe, and the server accepted only
``aud=contact-ops-mcp``, so a realm without the bootstrap script's extra
audience mapper answered every page call with 401.

The server now also accepts a token whose audience is a configured page client
when ``azp`` is that same client, and for those tokens it ALWAYS requires an
active membership in the claimed tenant (even with the global membership gate
off). Everything else is unchanged: signature, issuer, expiry, the tenant_id
claim and the UUID check.
"""

from __future__ import annotations

import base64
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from contact_ops.core.config import get_settings
from contact_ops.main import create_application
from contact_ops.mcp import server
from contact_ops.middleware import jwt_validation
from tests.test_mcp_oauth_discovery import (
    BRIGADE_JWKS_URL,
    CANONICAL_MCP_URL,
    ISSUER,
    JWKS_URL,
    TENANT_ID,
    _noop_bind,
    _serve_jwks,
    _session_maker,
    _tools_list_payload,
    make_rsa_keypair,
)

USER = "fictional-page-user-555-0103"
OTHER_TENANT_ID = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(scope="module")
def rsa_keypair() -> dict[str, Any]:
    return make_rsa_keypair()


def _page_token(
    private_pem: str,
    *,
    aud: str | list[str] | None = "contact-ops-app",
    azp: str | None = "contact-ops-app",
    tenant_id: str | None = TENANT_ID,
    issuer: str = ISSUER,
    typ: str | None = "Bearer",
) -> str:
    from jose import jwt

    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": USER,
        "iss": issuer,
        "iat": now - 30,
        "exp": now + 300,
        "nbf": now - 30,
    }
    if aud is not None:
        claims["aud"] = aud
    if azp is not None:
        claims["azp"] = azp
    if typ is not None:
        claims["typ"] = typ
    if tenant_id is not None:
        claims["tenant_id"] = tenant_id
    return jwt.encode(
        claims, private_pem, algorithm="RS256", headers={"kid": "fictional-test-key"}
    )


@pytest.fixture
def page_app(monkeypatch: pytest.MonkeyPatch):
    """The real app with the membership gate OFF (the production default).

    Membership is tenant-aware: USER is an active member of TENANT_ID only.
    """
    settings = get_settings()
    names = (
        "STANDALONE_MODE", "ENV", "KEYCLOAK_ISSUER", "KEYCLOAK_JWKS_URL",
        "KEYCLOAK_AUDIENCE", "MCP_CANONICAL_URL", "MEMBERSHIP_GATE_ENFORCED",
        "BRIGADE_JWKS_URL",
    )
    previous = {name: getattr(settings, name) for name in names}
    settings.STANDALONE_MODE = False
    settings.ENV = "test"
    settings.KEYCLOAK_ISSUER = ISSUER
    settings.KEYCLOAK_JWKS_URL = JWKS_URL
    settings.KEYCLOAK_AUDIENCE = "contact-ops-mcp"
    settings.MCP_CANONICAL_URL = CANONICAL_MCP_URL
    settings.MEMBERSHIP_GATE_ENFORCED = False
    settings.BRIGADE_JWKS_URL = BRIGADE_JWKS_URL

    maker = _session_maker(True)
    monkeypatch.setattr(jwt_validation, "async_session_maker", maker)
    monkeypatch.setattr(server, "async_session_maker", maker)
    monkeypatch.setattr(jwt_validation, "bind_session_context", _noop_bind)
    monkeypatch.setattr(server, "bind_session_context", _noop_bind)
    monkeypatch.setattr(jwt_validation, "verify_brigade_jwt", lambda _token: None)

    checked: list[tuple[str, str]] = []

    async def membership(_db: Any, uc_uid: str, tenant_id: str) -> bool:
        checked.append((uc_uid, str(tenant_id)))
        return uc_uid == USER and str(tenant_id) == TENANT_ID

    monkeypatch.setattr(jwt_validation, "_user_is_active_member", membership)
    monkeypatch.setattr("contact_ops.core.database._user_is_active_member", membership)
    application = create_application()
    application.state.membership_checks = checked
    yield application
    for name, value in previous.items():
        setattr(settings, name, value)


def _post(app: Any, token: str | None) -> Any:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return TestClient(app, raise_server_exceptions=False).post(
        "/mcp", headers=headers, json=_tools_list_payload()
    )


def test_signed_in_page_token_is_accepted_for_its_own_tenant(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    response = _post(page_app, _page_token(rsa_keypair["private_pem"]))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["tools"]
    assert (USER, TENANT_ID) in page_app.state.membership_checks


def test_page_token_with_both_audiences_is_accepted(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    """A realm that already maps aud=contact-ops-mcp onto the page token keeps working."""
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud=["contact-ops-app", "contact-ops-mcp"])
    assert _post(page_app, token).status_code == 200


def test_page_token_for_another_tenant_is_refused_even_with_the_gate_off(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], tenant_id=OTHER_TENANT_ID)
    response = _post(page_app, token)
    assert response.status_code == 403
    assert "tools" not in response.text


def test_unsigned_call_is_refused(page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    missing = _post(page_app, None)
    assert missing.status_code == 401
    assert "resource_metadata=" in missing.headers["www-authenticate"]

    header, payload, _sig = _page_token(rsa_keypair["private_pem"]).split(".")
    unsigned = _post(page_app, f"{header}.{payload}.")
    assert unsigned.status_code == 401

    none_header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    alg_none = _post(page_app, f"{none_header}.{payload}.")
    assert alg_none.status_code == 401


def test_page_token_signed_by_another_key_is_refused(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    assert _post(page_app, _page_token(other)).status_code == 401


@pytest.mark.parametrize(
    ("aud", "azp"),
    [
        ("contact-ops-app", "some-other-client"),
        ("contact-ops-app", None),
        ("some-other-client", "some-other-client"),
    ],
)
def test_page_audience_needs_the_matching_page_client(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: str, azp: str | None
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud=aud, azp=azp)
    assert _post(page_app, token).status_code == 401


def test_page_token_without_tenant_or_from_another_issuer_is_refused(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    pem = rsa_keypair["private_pem"]
    assert _post(page_app, _page_token(pem, tenant_id=None)).status_code == 401
    evil = _page_token(pem, issuer="https://evil.example/realms/uchub")
    assert _post(page_app, evil).status_code == 401


def test_page_audience_is_off_when_no_page_client_is_configured(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    monkeypatch.setattr(get_settings(), "KEYCLOAK_PAGE_CLIENT_IDS", [], raising=False)
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    assert _post(page_app, _page_token(rsa_keypair["private_pem"])).status_code == 401


# ---------------------------------------------------------------------------
# Round 2 (DESK-241 (1)): an ID token is never an API credential.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "aud",
    ["contact-ops-app", ["contact-ops-app", "contact-ops-mcp"], "contact-ops-mcp"],
)
def test_id_token_is_refused_at_mcp(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: str | list[str]
):
    """A contact-ops-app ID token (typ "ID") names the client as aud and azp; still 401."""
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud=aud, typ="ID")
    response = _post(page_app, token)
    assert response.status_code == 401
    assert "tools" not in response.text


def test_id_token_is_refused_at_onboard_and_switch(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    client = TestClient(page_app, raise_server_exceptions=False)
    for tenant_id in (None, TENANT_ID):
        token = _page_token(rsa_keypair["private_pem"], typ="ID", tenant_id=tenant_id)
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post("/api/auth/onboard", headers=headers).status_code == 401
        switched = client.post(
            "/api/auth/switch-workspace",
            headers=headers,
            json={"target_tenant_id": TENANT_ID},
        )
        assert switched.status_code == 401


@pytest.mark.parametrize("typ", ["Refresh", "Logout", "", "bearer"])
def test_non_access_token_types_are_refused(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, typ: str
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], typ=typ)
    assert _post(page_app, token).status_code == 401


# ---------------------------------------------------------------------------
# Round 2 (DESK-241 (2)): the decided page rule. A real contact-ops-app access
# token names the client as azp but not as aud (only contact-ops-mcp has an
# audience mapper), so the page path keys on typ == "Bearer" + azp, never on
# aud, keeps signature/iss/exp, and ALWAYS checks membership. The live realm's
# token shape is not measured yet, so both shapes are pinned.
# ---------------------------------------------------------------------------

ACCESS_SHAPES = {
    "standard-realm": "account",
    "no-aud": None,
    "mcp-mapper": ["contact-ops-mcp", "account"],
}


@pytest.mark.parametrize("aud", ACCESS_SHAPES.values(), ids=ACCESS_SHAPES.keys())
def test_page_access_token_is_accepted_for_its_own_tenant(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: Any
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    response = _post(page_app, _page_token(rsa_keypair["private_pem"], aud=aud))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["tools"]
    assert set(page_app.state.membership_checks) == {(USER, TENANT_ID)}


@pytest.mark.parametrize("aud", ACCESS_SHAPES.values(), ids=ACCESS_SHAPES.keys())
def test_page_access_token_is_refused_for_another_tenant(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: Any
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud=aud, tenant_id=OTHER_TENANT_ID)
    response = _post(page_app, token)
    assert response.status_code == 403, response.text
    assert "tools" not in response.text
    assert set(page_app.state.membership_checks) == {(USER, OTHER_TENANT_ID)}


@pytest.mark.parametrize("aud", ACCESS_SHAPES.values(), ids=ACCESS_SHAPES.keys())
def test_page_path_keeps_signature_issuer_and_expiry(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: Any
):
    from jose import jwt

    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    pem = rsa_keypair["private_pem"]
    forged = _page_token(pem, aud=aud, issuer="https://evil.example/realms/uchub")
    assert _post(page_app, forged).status_code == 401
    header, payload, _sig = _page_token(pem, aud=aud).split(".")
    assert _post(page_app, f"{header}.{payload}.").status_code == 401
    now = int(time.time())
    expired = jwt.encode(
        {"sub": USER, "iss": ISSUER, "azp": "contact-ops-app", "typ": "Bearer",
         "tenant_id": TENANT_ID, "iat": now - 900, "nbf": now - 900, "exp": now - 600},
        pem, algorithm="RS256", headers={"kid": "fictional-test-key"},
    )
    assert _post(page_app, expired).status_code == 401


def test_page_path_requires_an_explicit_access_token_type(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud="account", typ=None)
    assert _post(page_app, token).status_code == 401


def test_non_page_client_without_mcp_audience_is_refused(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    for azp in ("some-other-client", None):
        token = _page_token(rsa_keypair["private_pem"], aud="account", azp=azp)
        assert _post(page_app, token).status_code == 401


# ---------------------------------------------------------------------------
# Round 2 (DESK-241 (4)): a member removed from the CURRENT workspace can still
# switch to a workspace they belong to. The token still names the old tenant;
# switch-workspace authorizes from the TARGET membership itself.
# ---------------------------------------------------------------------------


@pytest.fixture
def switch_backend(monkeypatch: pytest.MonkeyPatch):
    from contact_ops.api import auth as auth_mod

    settings = get_settings()
    monkeypatch.setattr(settings, "KEYCLOAK_SWITCH_CLIENT_SECRET", "fixture-secret", raising=False)
    writes: list[dict[str, str]] = []

    async def membership(_db: Any, uc_uid: str, tenant_id: str) -> bool:
        return uc_uid == USER and str(tenant_id) == TENANT_ID

    async def target(_db: Any, _uc_uid: str, tenant_id: str) -> dict[str, Any] | None:
        if tenant_id != TENANT_ID:
            return None
        return {"slug": "fixture-still-member", "hipaa_mode": False, "isolation_mode": "standard"}

    async def kc_write(_settings: Any, **kwargs: str) -> None:
        writes.append(kwargs)

    async def no_audit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(auth_mod, "async_session_maker", _session_maker(True))
    monkeypatch.setattr(auth_mod, "bind_session_context", _noop_bind)
    monkeypatch.setattr(auth_mod, "_user_is_active_member", membership)
    monkeypatch.setattr(auth_mod, "_load_target_tenant", target)
    monkeypatch.setattr(auth_mod, "_set_keycloak_tenant_attributes", kc_write)
    monkeypatch.setattr(auth_mod, "_emit_switch_audit_event", no_audit)
    return writes


def _switch(app: Any, token: str, target: str) -> Any:
    return TestClient(app, raise_server_exceptions=False).post(
        "/api/auth/switch-workspace",
        headers={"Authorization": f"Bearer {token}"},
        json={"target_tenant_id": target},
    )


@pytest.mark.parametrize("aud", ACCESS_SHAPES.values(), ids=ACCESS_SHAPES.keys())
def test_removed_member_can_switch_to_a_workspace_they_still_belong_to(
    page_app, switch_backend, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: Any
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud=aud, tenant_id=OTHER_TENANT_ID)
    assert _post(page_app, token).status_code == 403, "the removed workspace stays closed"

    response = _switch(page_app, token, TENANT_ID)
    assert response.status_code == 200, response.text
    assert response.json()["tenant_id"] == TENANT_ID
    assert switch_backend == [
        {"uc_uid": USER, "tenant_id": TENANT_ID, "tenant_slug": "fixture-still-member"}
    ]


def test_removed_member_cannot_switch_to_a_workspace_they_do_not_belong_to(
    page_app, switch_backend, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud="account", tenant_id=OTHER_TENANT_ID)
    third = "33333333-3333-4333-8333-333333333333"
    assert _switch(page_app, token, third).status_code == 403
    assert _switch(page_app, token, OTHER_TENANT_ID).status_code == 403
    assert switch_backend == []


def test_switch_exemption_is_post_switch_workspace_only(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    token = _page_token(rsa_keypair["private_pem"], aud="account", tenant_id=OTHER_TENANT_ID)
    client = TestClient(page_app, raise_server_exceptions=False)
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/auth/switch-workspace", headers=headers).status_code == 403
    assert client.post("/api/auth/switch-workspace/x", headers=headers).status_code == 403


# ---------------------------------------------------------------------------
# Round 2 (DESK-241 (5)): a database error in the membership lookup is 503,
# not 403 "not a member": still fail closed, but distinguishable.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("aud", ACCESS_SHAPES.values(), ids=ACCESS_SHAPES.keys())
def test_membership_lookup_error_is_503_not_403(
    page_app, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: Any
):
    from sqlalchemy.exc import OperationalError

    async def broken(_db: Any, _uc_uid: str, _tenant_id: str) -> bool:
        raise OperationalError("SELECT user_is_active_member", {}, Exception("fixture outage"))

    monkeypatch.setattr(jwt_validation, "_user_is_active_member", broken)
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    response = _post(page_app, _page_token(rsa_keypair["private_pem"], aud=aud))
    assert response.status_code == 503, response.text
    assert "not a member" not in response.text
    assert "tools" not in response.text
    assert "fixture outage" not in response.text
    assert response.headers.get("retry-after")


# ---------------------------------------------------------------------------
# GATE-201: the org-lookup audience is refused by the general middleware on
# every path (the lookup route authenticates itself, outside the middleware).
# ---------------------------------------------------------------------------

LOOKUP_AUD = "contact-ops-org-lookup"
LOOKUP_CLIENT = "fixture-org-lookup-client"


@pytest.fixture
def lookup_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "ORG_LOOKUP_AUDIENCE", LOOKUP_AUD, raising=False)
    monkeypatch.setattr(
        settings,
        "ORG_LOOKUP_CLIENT_ID",
        f"{LOOKUP_CLIENT}, fixture-customer-ops-client",
        raising=False,
    )


@pytest.mark.parametrize(
    ("aud", "azp"),
    [
        # EVERY listed lookup client is refused here, not only the first.
        ("contact-ops-mcp", "fixture-customer-ops-client"),
        (LOOKUP_AUD, "fixture-customer-ops-client"),
        # A lookup token a realm mapper also gave the MCP audience.
        ([LOOKUP_AUD, "contact-ops-mcp"], LOOKUP_CLIENT),
        # The lookup audience on a page-client token (the page path needs no aud).
        (LOOKUP_AUD, "contact-ops-app"),
        ([LOOKUP_AUD, "contact-ops-mcp"], "contact-ops-app"),
        # The lookup client with the MCP audience only.
        ("contact-ops-mcp", LOOKUP_CLIENT),
    ],
)
def test_lookup_audience_and_client_are_refused_everywhere_else(
    page_app, lookup_configured, monkeypatch: pytest.MonkeyPatch, rsa_keypair, aud: Any, azp: str
):
    _serve_jwks(monkeypatch, rsa_keypair["jwk"])
    client = TestClient(page_app, raise_server_exceptions=False)
    for tenant_id in (None, TENANT_ID):
        token = _page_token(rsa_keypair["private_pem"], aud=aud, azp=azp, tenant_id=tenant_id)
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post("/api/auth/onboard", headers=headers).status_code == 401
        assert _post(page_app, token).status_code == 401
