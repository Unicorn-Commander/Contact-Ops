"""SECURITY regression: /health/ready must not leak exception text or DSNs.

The readiness probe is unauthenticated (SKIP_PATHS) and answers 200 on
production. A dependency failure used to echo ``str(exc)`` into the HTTP body,
which can carry a connection string with ``user:password@`` credentials. These
tests pin the fix: the body carries only a fixed reason word, and the log line
keeps the exception class name but never the secret userinfo.

CO50-R2-1: the userinfo redactor matches through the LAST '@' before the first
'/', '?' or '#' of the authority and allows the literal space and '+' that
SQLAlchemy leaves in userinfo.

CO50-R2-2: every check helper's failure path is exercised (not just redis), and
the userinfo redactor is tested directly against the userinfo shapes SQLAlchemy
actually renders.
"""
from __future__ import annotations

import json
from typing import Any

import pytest
from structlog.testing import capture_logs

from contact_ops.routers import health
from contact_ops.routers.health import (
    _check_falkordb,
    _check_garage,
    _check_keycloak,
    _check_postgres,
    _check_qdrant,
    _check_redis,
    _check_schema,
    _classify_reason,
    _redact_url_userinfo,
)

_LEAKY_MSG = "redis://user:s3cret@redis:6379 refused"

# A DSN whose userinfo carries a literal space (SQLAlchemy leaves it unescaped)
# and a host that must survive redaction.
_SPACE_MSG = "postgresql+asyncpg://app_user:my REMOVED:5432/app"
# A DSN whose password itself contains an '@' (two '@' in the authority).
_AT_MSG = "redis+sentinel://user:p@ss@sentinel:26379 refused"

# Substrings that must never appear in a response body or a log record.
_SECRETS = ("s3cret", "app_user", "p@ss")


def _assert_clean(body: dict[str, Any], logs: list[dict[str, Any]], event: str) -> None:
    """Body and the matching log record must carry no secret userinfo."""
    body_json = json.dumps(body)
    for secret in _SECRETS:
        assert secret not in body_json
    assert body["status"] == "unhealthy"
    assert "error" not in body
    assert body["reason"] in {
        "connect_failed",
        "timeout",
        "auth_failed",
        "bad_status",
        "revision_mismatch",
    }

    log_json = json.dumps(logs)
    for secret in _SECRETS:
        assert secret not in log_json
    failure = next(x for x in logs if x.get("event") == event)
    assert failure["error_class"] == "Exception"


class _RaisingConnect:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def __aenter__(self) -> Any:
        raise self._exc

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _RaisingEngine:
    """Stand-in for an async SQLAlchemy engine whose connect() always fails."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def connect(self) -> _RaisingConnect:
        return _RaisingConnect(self._exc)


class _RaisingClient:
    """Stand-in for httpx.AsyncClient whose get()/head() always fail."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def __aenter__(self) -> _RaisingClient:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, *args: object, **kwargs: object) -> Any:
        raise self._exc

    async def head(self, *args: object, **kwargs: object) -> Any:
        raise self._exc


async def test_redis_check_body_and_log_have_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connect failure whose message embeds a credential must not leak it."""
    import redis.asyncio as aioredis

    def _boom(*args: object, **kwargs: object) -> None:
        raise Exception(_LEAKY_MSG)

    monkeypatch.setattr(aioredis, "from_url", _boom)

    with capture_logs() as logs:
        body = await _check_redis("redis://user:s3cret@redis:6379/0")

    _assert_clean(body, logs, "redis_health_check_failed")
    assert "redis://" not in json.dumps(body)


async def test_postgres_check_failure_has_no_secret() -> None:
    with capture_logs() as logs:
        body = await _check_postgres(_RaisingEngine(Exception(_SPACE_MSG)))
    _assert_clean(body, logs, "database_health_check_failed")


async def test_schema_check_failure_has_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(*args: object, **kwargs: object) -> None:
        raise Exception(_SPACE_MSG)

    monkeypatch.setattr(health, "get_schema_version", _boom)
    with capture_logs() as logs:
        body = await _check_schema(object())
    _assert_clean(body, logs, "schema_health_check_failed")


async def test_falkordb_check_failure_has_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import redis.asyncio as aioredis

    def _boom(*args: object, **kwargs: object) -> None:
        raise Exception(_AT_MSG)

    monkeypatch.setattr(aioredis, "from_url", _boom)
    with capture_logs() as logs:
        body = await _check_falkordb("redis+sentinel://user:p@ss@sentinel:26379")
    _assert_clean(body, logs, "falkordb_health_check_failed")


async def test_qdrant_check_failure_has_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health.httpx,
        "AsyncClient",
        lambda *a, **k: _RaisingClient(Exception(_SPACE_MSG)),
    )
    with capture_logs() as logs:
        body = await _check_qdrant("http://qdrant.internal:6333")
    _assert_clean(body, logs, "qdrant_health_check_failed")


async def test_garage_check_failure_has_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Both the admin /health probe and the S3 HEAD fallback fail; the admin
    # failure is logged at debug (redacted) and the S3 failure returns the body.
    monkeypatch.setattr(
        health.httpx,
        "AsyncClient",
        lambda *a, **k: _RaisingClient(Exception(_AT_MSG)),
    )
    with capture_logs() as logs:
        body = await _check_garage("http://garage:3900", "http://garage:3902")
    _assert_clean(body, logs, "garage_health_check_failed")
    debug = next(
        x for x in logs if x.get("event") == "garage_admin_health_failed_trying_s3"
    )
    assert "p@ss" not in json.dumps(debug)


async def test_keycloak_check_failure_has_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health.httpx,
        "AsyncClient",
        lambda *a, **k: _RaisingClient(Exception(_SPACE_MSG)),
    )
    monkeypatch.setattr(health, "_KEYCLOAK_CACHE", {"data": None, "expires": 0.0})
    with capture_logs() as logs:
        body = await _check_keycloak("https://keycloak.internal/realms/uchub")
    _assert_clean(body, logs, "keycloak_health_check_failed")


def test_redact_url_userinfo_strips_credentials() -> None:
    assert _redact_url_userinfo(_LEAKY_MSG) == "redis://redis:6379 refused"
    assert (
        _redact_url_userinfo("could not connect postgres+asyncpg://u:p@db:5432/app")
        == "could not connect postgres+asyncpg://db:5432/app"
    )
    # No userinfo, no URL: unchanged.
    assert _redact_url_userinfo("connection refused") == "connection refused"
    # A URL with a path but no userinfo must not be mangled.
    assert (
        _redact_url_userinfo("see https://example.com/health for status")
        == "see https://example.com/health for status"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Literal space SQLAlchemy leaves in userinfo.
        (
            _SPACE_MSG,
            "postgresql+asyncpg://db.internal:5432/app",
        ),
        # '+' SQLAlchemy leaves unescaped (safe=" +").
        (
            "postgresql+asyncpg://app_user:REMOVED:5432/app",
            "postgresql+asyncpg://db.internal:5432/app",
        ),
        # '@' in the password, percent-encoded (%40).
        (
            "postgresql+asyncpg://app_user:REMOVED:5432/app",
            "postgresql+asyncpg://db.internal:5432/app",
        ),
        # '/' in the password, percent-encoded (%2F).
        (
            "postgresql+asyncpg://app_user:REMOVED:5432/app",
            "postgresql+asyncpg://db.internal:5432/app",
        ),
        # A literal second '@' in the authority: strip through the LAST '@'.
        (
            "postgresql+asyncpg://app_user:p@REMOVED:5432/app",
            "postgresql+asyncpg://db.internal:5432/app",
        ),
        # IPv6 host.
        (
            "redis://user:s3cret@[::1]:6379",
            "redis://[::1]:6379",
        ),
        # Two URLs in one message: both stripped, hosts kept.
        (
            "redis://u1:p1@h1:6379/0 postgres://u2:REMOVED@h2:5432/1",
            "redis://h1:6379/0 postgres://h2:5432/1",
        ),
        # Documented limitation: a raw '/' in the password ends the authority
        # match, so the userinfo is left in place (SQLAlchemy emits %2F, which
        # is stripped above).
        (
            "postgresql+asyncpg://app_user:p/REMOVED:5432/app",
            "postgresql+asyncpg://app_user:p/REMOVED:5432/app",
        ),
        # No userinfo, no URL: unchanged.
        ("connection refused", "connection refused"),
        # URL with a path but no userinfo must not be mangled.
        (
            "see https://example.com/health for status",
            "see https://example.com/health for status",
        ),
    ],
)
def test_redact_url_userinfo_edge_cases(raw: str, expected: str) -> None:
    assert _redact_url_userinfo(raw) == expected


def test_classify_reason_is_fixed_and_secret_free() -> None:
    assert _classify_reason(TimeoutError(_LEAKY_MSG)) == "timeout"
    assert _classify_reason(PermissionError(_LEAKY_MSG)) == "connect_failed"

    class AuthenticationError(Exception):
        pass

    assert _classify_reason(AuthenticationError(_LEAKY_MSG)) == "auth_failed"


def test_health_module_has_no_str_exc_in_response_builders() -> None:
    """Guard: no check helper returns a body built from str(exc)."""
    import inspect

    src = inspect.getsource(health)
    assert '"error": str(exc)' not in src
    assert '"error": f"status=' not in src
