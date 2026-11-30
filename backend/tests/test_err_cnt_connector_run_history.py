"""F86: connector run history stores a classified token, not the raw upstream text.

``run_connector_pull`` used to persist ``str(exc)`` into ``connector_runs`` /
``connector_configs.last_error`` (owner-visible), which can carry the provider
host and an upstream body. It now stores a classified token (timeout /
unreachable / auth_failed:<status> / error:<status>) and logs the raw text only,
redacted + truncated, with the exception class.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

import contact_ops.connectors.base as base
from contact_ops.connectors.base import (
    Connector,
    _classify_connector_error,
    run_connector_pull,
)
from contact_ops.importers.base import CanonicalImportRecord
from contact_ops.mcp.registry import MCPContext

_LEAK = "https://people.googleapis.test/v1?access_token=SECRET"


def _ctx() -> MCPContext:
    return MCPContext(
        tenant_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        user_id="user-1",
        actor_chain={"sub": "user-1"},
        human_authority="user-1",
        db=None,  # type: ignore[arg-type]
        audit_db=None,  # type: ignore[arg-type]
        request_id="test",
        claims={"uc_uid": "user-1", "realm_access": {"roles": ["STAFF"]}},
    )


class _RaisingConnector(Connector):
    provider = "gmail"

    def __init__(self, exc: BaseException) -> None:
        super().__init__({})
        self._exc = exc

    async def pull(self, ctx: MCPContext, since: datetime | None) -> list[CanonicalImportRecord]:
        raise self._exc


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", _LEAK)
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError("boom", request=request, response=response)


def test_classify_connector_error_tokens() -> None:
    assert _classify_connector_error(httpx.ConnectError(_LEAK)) == "unreachable"
    assert _classify_connector_error(TimeoutError(_LEAK)) == "timeout"
    assert _classify_connector_error(httpx.ReadTimeout(_LEAK)) == "timeout"
    assert _classify_connector_error(_status_error(401)) == "auth_failed:401"
    assert _classify_connector_error(_status_error(403)) == "auth_failed:403"
    assert _classify_connector_error(_status_error(503)) == "error:503"
    assert _classify_connector_error(ValueError(_LEAK)) == "error"
    # Round 2 finding 2: a revoked grant keeps its owner-actionable text.
    reconnect = base.ConnectorReconnectRequiredError(base.RECONNECT_REQUIRED_MESSAGE)
    assert _classify_connector_error(reconnect) == base.RECONNECT_REQUIRED_MESSAGE
    assert base.RECONNECT_REQUIRED_MESSAGE.startswith("reconnect_required: ")


@pytest.mark.asyncio
async def test_run_connector_pull_stores_classified_token_not_raw(monkeypatch) -> None:
    stored: dict[str, Any] = {}

    async def _fake_start_run(_ctx, _connector_id, _triggered_by):
        return uuid.UUID("00000000-0000-0000-0000-000000000099")

    async def _fake_persist_failure(_ctx, _connector_id, _triggered_by, _result, error_message):
        stored["error_message"] = error_message

    monkeypatch.setattr(base, "_start_run", _fake_start_run)
    monkeypatch.setattr(base, "_persist_run_failure", _fake_persist_failure)

    connector = _RaisingConnector(httpx.ConnectError(_LEAK))
    with capture_logs() as logs:
        with pytest.raises(httpx.ConnectError):
            await run_connector_pull(
                ctx=_ctx(),
                connector_id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
                connector=connector,
                dry_run=True,
            )

    # Owner-visible run history carries only the classified token.
    assert stored["error_message"] == "unreachable"
    assert "SECRET" not in stored["error_message"]

    failure = next(x for x in logs if x.get("event") == "connector_pull_failed")
    assert failure["error_class"] == "ConnectError"
    # The logged message keeps the host for diagnosis but drops the query secret.
    assert "SECRET" not in failure["error"]


class _RevokedConnector(Connector):
    """A connector whose OAuth refresh answers invalid_grant (consent revoked)."""

    provider = "gmail"

    def __init__(self) -> None:
        super().__init__({})
        self.pulled = False

    async def ensure_fresh_token(self) -> bool:
        request = httpx.Request(
            "POST", "https://oauth2.googleapis.test/token?client_secret=SECRET"
        )
        response = httpx.Response(
            400,
            request=request,
            json={"error": "invalid_grant", "error_description": "Token has been revoked SECRET"},
        )
        raise httpx.HTTPStatusError("boom SECRET", request=request, response=response)

    async def pull(self, ctx: MCPContext, since: datetime | None) -> list[CanonicalImportRecord]:
        self.pulled = True
        return []


@pytest.mark.asyncio
async def test_revoked_grant_keeps_reconnect_required_in_last_error(monkeypatch) -> None:
    """Round 2 finding 2: recording the failed run must not replace
    ``reconnect_required: ...`` with a bare "error".

    The refresh path writes last_error first (``_mark_connector_error``), then
    the failed run is recorded (``_persist_run_failure``), which writes
    last_error again. Both writes land in ``last_error`` here in call order, as
    they do on connector_configs.
    """
    last_error: list[str] = []
    run_history: list[str] = []

    async def _fake_start_run(_ctx, _connector_id, _triggered_by):
        return uuid.UUID("00000000-0000-0000-0000-000000000099")

    async def _fake_mark(*, tenant_id, connector_id, message):
        last_error.append(message)

    async def _fake_persist_failure(_ctx, _connector_id, _triggered_by, result, error_message):
        run_history.append(error_message)
        last_error.append(error_message)
        assert result.errors == [error_message]

    monkeypatch.setattr(base, "_start_run", _fake_start_run)
    monkeypatch.setattr(base, "_mark_connector_error", _fake_mark)
    monkeypatch.setattr(base, "_persist_run_failure", _fake_persist_failure)

    connector = _RevokedConnector()
    with capture_logs() as logs:
        with pytest.raises(base.ConnectorReconnectRequiredError):
            await run_connector_pull(
                ctx=_ctx(),
                connector_id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
                connector=connector,
                dry_run=True,
            )

    assert connector.pulled is False
    # Two writes, and the LAST one (what the owner sees) still says reconnect.
    assert len(last_error) == 2
    assert last_error[-1].startswith("reconnect_required: ")
    assert last_error[-1] == last_error[0] == base.RECONNECT_REQUIRED_MESSAGE
    assert run_history == [base.RECONNECT_REQUIRED_MESSAGE]
    assert "SECRET" not in "".join(last_error)

    failure = next(x for x in logs if x.get("event") == "connector_pull_failed")
    assert failure["error_class"] == "ConnectorReconnectRequiredError"
    assert failure["reason"] == base.RECONNECT_REQUIRED_MESSAGE
    assert "SECRET" not in str(failure)
