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

from contact_ops.mcp import server as mcp_server
from contact_ops.observability.error_text import describe_exception, redact_message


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
