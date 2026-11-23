"""SECURITY regression: /health/ready must not leak exception text or DSNs.

The readiness probe is unauthenticated (SKIP_PATHS) and answers 200 on
production. A dependency failure used to echo ``str(exc)`` into the HTTP body,
which can carry a connection string with ``user:password@`` credentials. These
tests pin the fix: the body carries only a fixed reason word, and the log line
keeps the exception class name but never the secret userinfo.
"""
from __future__ import annotations

import json

import pytest
from structlog.testing import capture_logs

from contact_ops.routers import health
from contact_ops.routers.health import (
    _check_redis,
    _classify_reason,
    _redact_url_userinfo,
)

_LEAKY_MSG = "redis://user:s3cret@redis:6379 refused"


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

    body_json = json.dumps(body)
    assert "s3cret" not in body_json
    assert "redis://" not in body_json
    assert body["status"] == "unhealthy"
    assert body["reason"] == "connect_failed"
    assert "error" not in body

    log_json = json.dumps(logs)
    assert "s3cret" not in log_json
    failure = next(x for x in logs if x.get("event") == "redis_health_check_failed")
    assert failure["error_class"] == "Exception"
    assert "s3cret" not in failure["error"]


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
