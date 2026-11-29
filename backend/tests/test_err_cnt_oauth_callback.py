"""ERR-CNT-6: the OAuth callback redirect must carry a fixed error code.

When the token exchange raised, the callback redirected back to the frontend
with ``str(exc)`` in the ``error`` query param, leaking internal hostnames /
upstream detail into a user-visible redirect. It now redirects with the fixed
code ``oauth_exchange_failed``; the raw exception goes to the log.
"""

from __future__ import annotations

import logging

import pytest

import contact_ops.main  # noqa: F401  (configures structlog onto stdlib for caplog)
from contact_ops.api.connectors import connector_oauth_callback

_LEAK = "SECRET_HOST:6379"


@pytest.mark.asyncio
async def test_oauth_callback_redirect_uses_fixed_code(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    def _boom(*_a: object, **_k: object) -> None:
        raise RuntimeError(f"token endpoint unreachable at {_LEAK}")

    monkeypatch.setattr("contact_ops.api.connectors.consume_state", _boom)

    response = await connector_oauth_callback(
        provider="gmail", code="c", state="s", error=None, error_description=None
    )

    location = response.headers["location"]
    assert "oauth_exchange_failed" in location
    assert _LEAK not in location
    assert _LEAK in caplog.text
