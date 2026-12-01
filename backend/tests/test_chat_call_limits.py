"""Each analyst model call is bounded: length cap, read timeout, low temperature."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest

from contact_ops.services import chat_orchestrator as orch
from contact_ops.services.chat_tools import ChatRequestContext


def _ctx() -> ChatRequestContext:
    return ChatRequestContext(
        tenant_id=uuid.uuid4(),
        user_id="user-1",
        actor_chain={"sub": "user-1"},
        human_authority="user-1",
        claims={"sub": "user-1"},
        request_id="req-1",
    )


def _fake_httpx(monkeypatch: pytest.MonkeyPatch, handler: Any, model: str) -> dict[str, Any]:
    """Route the client through ``handler`` and record the timeout it asked for."""
    seen: dict[str, Any] = {}
    real = httpx.AsyncClient

    def build(*_args: Any, **kwargs: Any) -> httpx.AsyncClient:
        seen["timeout"] = kwargs["timeout"]
        return real(transport=httpx.MockTransport(handler), timeout=kwargs["timeout"])

    monkeypatch.setattr(orch.httpx, "AsyncClient", build)
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setenv("LLM_MODEL", model)
    return seen


async def _payload_for(monkeypatch: pytest.MonkeyPatch, model: str) -> dict[str, Any]:
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    seen = _fake_httpx(monkeypatch, handler, model)
    async for _ in orch.OpenAICompatibleClient().stream_chat_completion([], []):
        pass
    assert seen["timeout"].read == orch._READ_TIMEOUT_SECONDS
    return sent


@pytest.mark.asyncio
async def test_qwen_call_sends_cap_low_temperature_and_a_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = await _payload_for(monkeypatch, "qwen3.6-35b")
    assert 0 < sent["max_tokens"] <= 2000
    assert sent["temperature"] <= 0.3


@pytest.mark.asyncio
async def test_other_models_get_the_cap_but_keep_their_own_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = await _payload_for(monkeypatch, "gpt-4.1-mini")
    assert 0 < sent["max_tokens"] <= 2000
    assert "temperature" not in sent


@pytest.mark.asyncio
async def test_a_silent_model_gives_a_readable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    _fake_httpx(monkeypatch, handler, "qwen3.6-35b")
    with pytest.raises(RuntimeError, match="did not answer in time"):
        async for _ in orch.OpenAICompatibleClient().stream_chat_completion([], []):
            pass


class _CutOffClient:
    def __init__(self, delta: dict[str, Any]) -> None:
        self.delta = delta
        self.calls = 0

    async def stream_chat_completion(
        self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> AsyncIterator[dict[str, Any]]:
        self.calls += 1
        yield {"choices": [{"delta": self.delta, "finish_reason": "length"}]}


class _RefusingExecutor:
    def definitions(self) -> list[dict[str, Any]]:
        return []

    async def execute(
        self, name: str, args: dict[str, Any], ctx: ChatRequestContext
    ) -> dict[str, Any]:
        raise AssertionError("a cut-off tool call must not run")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delta",
    [
        {"content": "A long list"},
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "propose_merge", "arguments": "{}"},
                }
            ]
        },
    ],
)
async def test_a_cut_off_answer_says_so_and_runs_no_tool(delta: dict[str, Any]) -> None:
    client = _CutOffClient(delta)
    events = [
        e
        async for e in orch.ChatOrchestrator(
            llm_client=client, tool_executor=_RefusingExecutor()
        ).stream(
            messages=[orch.ChatMessage(role="user", content="list everyone")],
            conversation_id=None,
            ctx=_ctx(),
        )
    ]
    assert client.calls == 1
    assert "cut off" in "".join(e["content"] for e in events if e["event"] == "delta")
    assert not [e for e in events if e["event"] in ("tool_call", "tool_result")]
    assert events[-1]["event"] == "done"
