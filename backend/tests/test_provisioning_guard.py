"""Contract D P1: one guard in front of every Ops-Center provisioning route.

Ops-Center calls ``/api/v1/provisioning/workspaces...`` with an HS256 service
token (``iss`` "ops-center", ``aud`` "contact-ops", ``iat``, ``exp`` = iat + 60,
``jti``) signed with the per-app secret. The guard answers, in order:

  * ``PROVISIONING_ENABLED`` off: 404, the answer an unknown path gets;
  * secret unset or under 32 bytes: 503;
  * no bearer, a bad signature, a wrong ``aud`` / ``iss``, an expired token, a
    token without ``jti``, or a ``jti`` already seen: 401.

Each ``jti`` is stored with its expiry (``provisioning_jti``, migration 0058)
and refused on replay; expired rows are pruned. A person's Keycloak token is
never a provisioning credential, and the provisioning token is never a person
credential on any other route.

The real guard runs against the real schema (scratch DB, rolled back). Every
secret, subject and id here is invented.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient

from contact_ops.core.config import get_settings

SECRET = "fictional-provisioning-secret-0123456789abcdef"  # noqa: S105 (fixture, 46 bytes)
ISS = "ops-center"
AUD = "contact-ops"


def service_token(
    secret: str = SECRET,
    *,
    iss: str | None = ISS,
    aud: str | None = AUD,
    iat: int | None = None,
    exp: int | None = None,
    jti: str | None = "",
    alg: str = "HS256",
) -> str:
    from jose import jwt

    now = int(time.time())
    issued = now if iat is None else iat
    claims: dict[str, Any] = {
        "iss": iss,
        "aud": aud,
        "iat": issued,
        "exp": issued + 60 if exp is None else exp,
        "jti": uuid.uuid4().hex if jti == "" else jti,
    }
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, secret, algorithm=alg)


def _session_factory(session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _ctx() -> AsyncGenerator[AsyncSession, None]:
        await session.commit()
        yield session

    return cast(Any, _ctx)


@pytest.fixture
def guard(db_session, monkeypatch):
    from contact_ops.api import provisioning

    s = get_settings()
    monkeypatch.setattr(s, "PROVISIONING_ENABLED", True, raising=False)
    monkeypatch.setattr(s, "PROVISIONING_JWT_SECRET", SECRET, raising=False)
    monkeypatch.setattr(provisioning, "async_session_maker", _session_factory(db_session))

    app = FastAPI()

    caller_dep = Depends(provisioning.require_control_plane)

    @app.get("/probe")
    async def probe(caller: Any = caller_dep) -> dict[str, Any]:
        return {"jti": caller.jti, "issued_at": caller.issued_at.isoformat()}

    async def call(token: str | None) -> Any:
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/probe", headers=headers)

    return call


async def test_a_valid_service_token_passes(guard):
    resp = await guard(service_token())
    assert resp.status_code == 200, resp.text


async def test_flag_off_is_404(guard, monkeypatch):
    monkeypatch.setattr(get_settings(), "PROVISIONING_ENABLED", False, raising=False)
    resp = await guard(service_token())
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("secret", ["", "x" * 31])
async def test_unset_or_short_secret_is_503(guard, monkeypatch, secret):
    monkeypatch.setattr(get_settings(), "PROVISIONING_JWT_SECRET", secret, raising=False)
    resp = await guard(service_token(secret or "y" * 32))
    assert resp.status_code == 503


async def test_flag_off_wins_over_a_short_secret(guard, monkeypatch):
    monkeypatch.setattr(get_settings(), "PROVISIONING_ENABLED", False, raising=False)
    monkeypatch.setattr(get_settings(), "PROVISIONING_JWT_SECRET", "", raising=False)
    assert (await guard(service_token())).status_code == 404


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(None, id="missing"),
        pytest.param("not-a-jwt", id="garbage"),
        pytest.param(service_token("another-secret-of-at-least-32-bytes!!"), id="wrong-secret"),
        pytest.param(service_token(aud="meeting-ops"), id="wrong-aud"),
        pytest.param(service_token(aud=None), id="no-aud"),
        pytest.param(service_token(iss="not-ops-center"), id="wrong-iss"),
        pytest.param(service_token(iss=None), id="no-iss"),
        pytest.param(
            service_token(iat=int(time.time()) - 600, exp=int(time.time()) - 300), id="expired"
        ),
        pytest.param(service_token(jti=None), id="no-jti"),
        pytest.param(
            service_token(iat=int(time.time()), exp=int(time.time()) + 3600), id="lifetime-too-long"
        ),
        pytest.param(service_token(alg="HS512"), id="other-alg"),
    ],
)
async def test_bad_tokens_are_401(guard, token):
    resp = await guard(token)
    assert resp.status_code == 401, resp.text
    assert resp.headers.get("www-authenticate", "").startswith("Bearer")


async def test_a_person_rs256_token_is_401(guard):
    from jose import jwt

    from tests.test_mcp_oauth_discovery import make_rsa_keypair

    keys = make_rsa_keypair()
    now = int(time.time())
    person = jwt.encode(
        {"iss": ISS, "aud": AUD, "iat": now, "exp": now + 60, "jti": "person-jti",
         "sub": "a1a1a1a1-0000-4000-8000-0000000000a1"},
        keys["private_pem"],
        algorithm="RS256",
        headers={"kid": "fictional-test-key"},
    )
    assert (await guard(person)).status_code == 401


async def test_a_replayed_jti_is_401_and_stored_until_expiry(guard, db_session):
    token = service_token(jti="fictional-jti-replay-0001")
    assert (await guard(token)).status_code == 200
    assert (await guard(token)).status_code == 401
    row = (
        await db_session.execute(
            text("SELECT expires_at > now() FROM provisioning_jti WHERE jti = :j"),
            {"j": "fictional-jti-replay-0001"},
        )
    ).scalar_one()
    assert row is True


async def test_expired_jti_rows_are_pruned(guard, db_session):
    await db_session.execute(
        text(
            "INSERT INTO provisioning_jti (jti, expires_at) "
            "VALUES ('fictional-old-jti', now() - interval '1 hour')"
        )
    )
    await db_session.commit()
    assert (await guard(service_token())).status_code == 200
    left = (
        await db_session.execute(
            text("SELECT count(*) FROM provisioning_jti WHERE jti = 'fictional-old-jti'")
        )
    ).scalar_one()
    assert left == 0


async def test_jti_store_failure_is_503_not_a_pass(guard, monkeypatch):
    from contact_ops.api import provisioning

    @asynccontextmanager
    async def _down() -> AsyncGenerator[Any, None]:
        raise ConnectionError("fictional database outage")
        yield  # pragma: no cover

    monkeypatch.setattr(provisioning, "async_session_maker", _down)
    assert (await guard(service_token())).status_code == 503


def test_the_app_mounts_the_prefix_behind_the_guard(monkeypatch):
    """Flag off: the real app answers 404 on every provisioning path."""
    from contact_ops.main import app

    monkeypatch.setattr(get_settings(), "PROVISIONING_ENABLED", False, raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/api/v1/provisioning/workspaces",
        json={"org_id": "not-checked-while-dormant"},
        headers={"Authorization": f"Bearer {service_token()}"},
    )
    assert resp.status_code == 404


def test_the_jwt_middleware_skips_the_provisioning_prefix():
    from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

    assert "/api/v1/provisioning" in JWTValidationMiddleware.SKIP_PREFIXES


def test_the_service_token_is_no_person_credential_elsewhere(monkeypatch):
    """The HS256 provisioning token never passes the general middleware."""
    from contact_ops.main import app

    s = get_settings()
    monkeypatch.setattr(s, "PROVISIONING_ENABLED", True, raising=False)
    monkeypatch.setattr(s, "PROVISIONING_JWT_SECRET", SECRET, raising=False)
    monkeypatch.setattr(s, "STANDALONE_MODE", False, raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get(
        "/api/auth/workspaces", headers={"Authorization": f"Bearer {service_token()}"}
    )
    assert resp.status_code == 401
