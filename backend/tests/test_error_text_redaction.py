"""F86: arbitrary exception text must not reach a log sink unredacted.

The global handlers (main.py) and the MCP dispatcher (mcp/server.py) used to log
``str(exc)`` with ``exc_info=True``. ``str(exc)`` of an httpx error includes the
full request URL (query string, which can carry a one-time OAuth code), and a
client/credential error can echo an Authorization header or a BYOK key. These
tests pin the shared redactor and guard that the handlers no longer emit raw
exception text.
"""
from __future__ import annotations

import inspect

import uuid

import pytest
from structlog.testing import capture_logs

from contact_ops.mcp import server as mcp_server
from contact_ops.observability.error_text import (
    MAX_STACK_LEN,
    describe_exception,
    describe_stack,
    redact_message,
)

# Secrets of the shapes that reach an exception message or a frame local. None
# of these may appear anywhere in a handler's log record.
_PW = "Hunter2PwSecret"
_QS = "QueryTokenSecret"
_LOCAL = "FrameLocalSecret"
_DSN = f"postgresql+asyncpg://svc_user:{_PW}@db.internal.test:5432/app?sslkey={_QS}"


def test_redact_message_strips_query_and_authorization() -> None:
    msg = "GET https://api.example.com/v1/contacts?access_token=SECRET&state=abc failed"
    out = redact_message(msg)
    assert "SECRET" not in out
    assert "state=abc" not in out
    assert "https://api.example.com/v1/contacts?" in out  # host/path kept

    auth = "request rejected REMOVED"
    out2 = redact_message(auth)
    assert "sk-live-abcdef123456" not in out2
    assert "Authorization:" in out2


def test_redact_message_truncates_to_limit() -> None:
    out = redact_message("x" * 500, limit=200)
    assert len(out) == 200


def test_describe_exception_never_returns_raw_secret() -> None:
    exc = RuntimeError("connect https://user:REMOVED:5432/app?token=TOPSECRET")
    out = describe_exception(exc)
    assert "TOPSECRET" not in out
    # Round 2 finding 8: the userinfo half (user:password@) is dropped too.
    assert "user:pw" not in out
    assert "pw@" not in out
    assert "db.example.com:5432" in out  # host and port kept for diagnosis


def test_mcp_server_handler_has_no_raw_exc_log() -> None:
    src = inspect.getsource(mcp_server)
    assert 'error=str(exc), exc_info=True' not in src
    assert "error_class=type(exc).__name__" in src


def test_main_global_handler_has_no_raw_exc_log() -> None:
    import contact_ops.main as main_mod

    src = inspect.getsource(main_mod)
    # The unhandled_exception handler must not log the raw exception text.
    assert "unhandled_exception" in src
    assert 'error=str(exc),\n            exc_info=True' not in src


# ---------------------------------------------------------------------------
# Round 2 finding 8: URL userinfo
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        f"could not connect to {_DSN}",
        f"redis://:{_PW}@cache.internal.test:6379/0 timed out",
        # A password that itself contains '@' must leave no tail behind.
        f"amqp://svc:p@{_PW}@mq.internal.test:5672/vhost refused",
        f"https://svc:{_PW}@api.internal.test/v1/items?token={_QS} returned 500",
    ],
)
def test_redact_message_strips_url_userinfo(message: str) -> None:
    out = redact_message(message)
    assert _PW not in out
    assert _QS not in out
    assert "svc" not in out
    assert "internal.test" in out  # host kept


def test_redact_message_leaves_a_url_without_userinfo_alone() -> None:
    msg = "GET https://api.example.com:8443/v1/contacts failed"
    assert redact_message(msg) == msg


# ---------------------------------------------------------------------------
# Round 2 finding 3: the handlers keep a traceback, without message or locals
# ---------------------------------------------------------------------------


def _innermost_failure() -> None:
    frame_local = _LOCAL  # a secret held in a frame local
    assert frame_local
    raise ConnectionError(f"could not connect to {_DSN}")


def _wrapping_failure() -> None:
    try:
        _innermost_failure()
    except ConnectionError as exc:
        raise RuntimeError(f"lookup failed for {_DSN}") from exc


def _raised() -> BaseException:
    try:
        _wrapping_failure()
    except RuntimeError as exc:
        return exc
    raise AssertionError("unreachable")


def _assert_safe_stack(stack: str) -> None:
    # Where it broke: both functions of the chain, and this file.
    assert "_wrapping_failure" in stack
    assert "_innermost_failure" in stack
    assert "test_error_text_redaction.py" in stack
    assert "caused by ConnectionError" in stack
    assert stack.startswith("RuntimeError:")
    # Never the message, the DSN, or a frame local.
    # (A frame's source line is code: it shows the f-string template, not its value.)
    for secret in (_PW, _QS, _LOCAL, "svc_user", "db.internal.test"):
        assert secret not in stack


def test_describe_stack_has_frames_of_the_whole_chain_and_no_message() -> None:
    _assert_safe_stack(describe_stack(_raised()))


def test_describe_stack_is_bounded_and_keeps_the_innermost_frames() -> None:
    exc = _raised()
    full = describe_stack(exc)
    assert len(full) <= MAX_STACK_LEN
    assert len(full) > 300
    # Over the limit, the END is kept: the innermost frames of the last block.
    short = describe_stack(exc, limit=300)
    assert len(short) == 300
    assert short == full[-300:]
    assert "_innermost_failure" in short


def test_describe_stack_of_an_exception_never_raised_is_just_the_class() -> None:
    assert describe_stack(ValueError(_PW)) == "ValueError:\n"


@pytest.mark.asyncio
async def test_global_handler_logs_a_stack_and_no_secret() -> None:
    """An unhandled 500 keeps file, line and function in the log (Sentry is off
    by default, so this record is all an operator has), and the record carries
    neither the exception message's secrets nor a frame local."""
    from types import SimpleNamespace

    import contact_ops.main as main_mod

    handler = main_mod.app.exception_handlers[Exception]
    request = SimpleNamespace(url=SimpleNamespace(path="/api/v1/people"), method="GET")
    with capture_logs() as logs:
        response = await handler(request, _raised())

    assert response.status_code == 500
    assert response.body == b'{"detail":"Internal server error"}'
    record = next(x for x in logs if x.get("event") == "unhandled_exception")
    assert record["error_class"] == "RuntimeError"
    assert "exc_info" not in record
    _assert_safe_stack(record["stack"])
    for secret in (_PW, _QS, _LOCAL, "svc_user"):
        assert secret not in str(record)


@pytest.mark.asyncio
async def test_mcp_dispatch_logs_a_stack_and_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same for an MCP internal error: -32603 with a fixed body to the caller,
    frames in the log, no secret in the record."""

    async def _failing_route(_server, _req):
        _wrapping_failure()

    monkeypatch.setattr(mcp_server, "_route", _failing_route)
    instance = mcp_server.MCPServerInstance(
        tenant_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        user_id="user-1",
        actor_chain={"sub": "user-1"},
        human_authority="user-1",
        claims={"sub": "user-1"},
        request_id="test",
    )
    with capture_logs() as logs:
        answer = await mcp_server._dispatch_one(
            instance, {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
        )

    assert answer is not None
    assert answer["error"]["code"] == -32603
    assert answer["error"]["message"] == "Internal error"
    for secret in (_PW, _QS, _LOCAL, "svc_user"):
        assert secret not in str(answer)
    record = next(x for x in logs if x.get("event") == "mcp_internal_error")
    assert record["error_class"] == "RuntimeError"
    assert record["method"] == "tools/list"
    assert "exc_info" not in record
    assert "_failing_route" in record["stack"]
    _assert_safe_stack(record["stack"])
    for secret in (_PW, _QS, _LOCAL, "svc_user"):
        assert secret not in str(record)
