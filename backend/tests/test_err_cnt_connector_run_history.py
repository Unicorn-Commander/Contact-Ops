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
