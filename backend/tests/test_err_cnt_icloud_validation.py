"""ERR-CNT-5: validate_icloud_credentials must not echo the upstream body.

On an unexpected (non-200/207) CardDAV response the connector used to raise a
ValueError embedding the first 200 bytes of Apple's body, which the configure
tool surfaced verbatim to the caller. The message is now fixed; the status +
body go to the log only.
"""

from __future__ import annotations

import logging

import httpx
import pytest

import contact_ops.main  # noqa: F401  (configures structlog onto stdlib for caplog)
from contact_ops.connectors.icloud import validate_icloud_credentials

_LEAK = "SECRET_HOST:6379"


class _FakeClient:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def request(self, *_args: object, **_kwargs: object) -> httpx.Response:
        return self.response


@pytest.mark.asyncio
async def test_unexpected_response_message_is_fixed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: _FakeClient(httpx.Response(502, text=f"upstream {_LEAK} blew up")),
    )

    with pytest.raises(ValueError) as exc:
        await validate_icloud_credentials("REMOVED", "app-pass")

    assert str(exc.value) == "iCloud validation failed"
    assert _LEAK not in str(exc.value)
    # The body is still diagnosable, but only in the log.
    assert _LEAK in caplog.text
