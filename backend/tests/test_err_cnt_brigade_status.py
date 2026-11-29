"""ERR-CNT-1: get_brigade_registration_status must not leak Brigade internals.

The tool used to return Brigade's raw response body (``last_response``) and the
last exception text (``last_error``) to any CLIENT-role caller. Both are now
log-only; the answer carries a fixed status word, the timestamps and the
attempt count.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, cast

import httpx
import pytest

# Import the app entrypoint first: it configures structlog onto the stdlib
# logging tree (so caplog captures the warnings) and resolves the mcp package
# import order before brigade_registration is touched directly.
import contact_ops.main  # noqa: F401
import contact_ops.services.brigade_registration as br
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools.agent_pipeline import (
    GetBrigadeRegistrationStatusInput,
    get_brigade_registration_status,
)

_LEAK = "SECRET_HOST:6379"


def _ctx() -> MCPContext:
    return MCPContext(
        tenant_id=uuid.uuid4(),
        user_id="caller",
        actor_chain={"sub": "caller"},
        human_authority="caller",
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="req",
        claims={"realm_access": {"roles": ["CLIENT"]}, "scope": ""},
    )


class _Settings:
    BRIGADE_SERVICE_TOKEN = "tok"  # noqa: S105  (fake settings, not a real secret)
    BRIGADE_REGISTRY_URL = "https://brigade.invalid/reg"


@pytest.mark.asyncio
async def test_brigade_status_hides_raw_body_and_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    # Reset process-local state so the result is deterministic.
    br._last_successful_registration_at = None
    br._last_response = None
    br._last_error = None
    br._last_attempt_at = None
    br._attempt_count = 0

    monkeypatch.setattr(br, "get_settings", lambda: _Settings())

    def _boom(*_a: object, **_k: object) -> None:
        raise httpx.ConnectError(f"connection refused {_LEAK}")

    monkeypatch.setattr(httpx, "AsyncClient", _boom)

    await br.register_with_brigade(_Settings())  # type: ignore[arg-type]

    out = await get_brigade_registration_status(
        _ctx(), GetBrigadeRegistrationStatusInput()
    )
    dumped = out.model_dump()

    # The secret never reaches the answer, and the two leaky fields are gone.
    assert _LEAK not in str(dumped)
    assert "last_response" not in dumped
    assert "last_error" not in dumped
    # ...but it IS in the log, and the answer is still useful.
    assert _LEAK in caplog.text
    assert dumped["status"] == "failed"
    assert dumped["attempt_count"] >= 1
