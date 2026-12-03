"""CNT-SC-3: the JSON-RPC batch is capped; over the cap nothing in it runs."""

from __future__ import annotations

import json
import uuid
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from contact_ops.main import app
from contact_ops.mcp import server as mcp_server
from contact_ops.mcp.server import MAX_JSONRPC_BATCH_SIZE


@pytest.fixture(autouse=True)
def _set_standalone():
    from contact_ops.core.config import get_settings

    settings = get_settings()
    settings.STANDALONE_MODE = True
    yield
    settings.STANDALONE_MODE = False


class _ExplodingInput:
    def model_validate(self, args: Any) -> Any:
        raise AssertionError("a rejected batch must not dispatch any of its entries")


class _ExplodingTool:
    name = "explode"
    input_model = _ExplodingInput()
    annotations: dict[str, Any] = {}


def _post(client: TestClient, payload: Any) -> tuple[int, Any]:
    response = client.post(
        "/mcp",
        data=json.dumps(payload),
        headers={"content-type": "application/json"},
    )
    return response.status_code, response.json()


def _batch(size: int) -> list[dict[str, Any]]:
    return [
        {"jsonrpc": "2.0", "method": "tools/list", "id": f"batch-{i}"} for i in range(size)
    ]


def test_batch_at_the_cap_is_accepted_and_runs_every_entry() -> None:
    assert MAX_JSONRPC_BATCH_SIZE == 25
    client = TestClient(app)
    status_code, body = _post(client, _batch(MAX_JSONRPC_BATCH_SIZE))
    assert status_code == 200
    assert isinstance(body, list)
    assert len(body) == MAX_JSONRPC_BATCH_SIZE
    assert all(entry["result"]["tools"] for entry in body)


def test_batch_just_over_the_cap_gets_one_error_and_runs_nothing(monkeypatch) -> None:
    assert MAX_JSONRPC_BATCH_SIZE == 25
    monkeypatch.setattr(mcp_server, "get_tool", lambda name: _ExplodingTool())
    client = TestClient(app)
    status_code, body = _post(client, _batch(MAX_JSONRPC_BATCH_SIZE + 1))
    assert status_code == 200
    assert isinstance(body, dict)
    assert body["error"]["code"] == -32600
    assert str(MAX_JSONRPC_BATCH_SIZE) in body["error"]["message"]


def test_batch_cap_is_a_module_constant() -> None:
    assert isinstance(MAX_JSONRPC_BATCH_SIZE, int)
    assert 1 <= MAX_JSONRPC_BATCH_SIZE < 1000
