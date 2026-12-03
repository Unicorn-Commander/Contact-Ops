"""CNT-SC-2: POST /chat refuses oversized prompts with a 422, before the LLM."""

from __future__ import annotations

from collections.abc import AsyncIterator, Generator, Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient

from contact_ops.api import chat as chat_api
from contact_ops.api.chat import MAX_CHAT_MESSAGE_CHARS, MAX_CHAT_MESSAGES, ChatRequest
from contact_ops.main import app
from contact_ops.services.chat_orchestrator import ChatOrchestrator


class _RecordingLLMClient:
    def __init__(self) -> None:
        self.seen: list[Sequence[dict[str, Any]]] = []

    async def stream_chat_completion(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
    ) -> AsyncIterator[dict[str, Any]]:
        self.seen.append(list(messages))
        yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}


class _RefusingExecutor:
    def definitions(self) -> list[dict[str, Any]]:
        return []

    async def execute(
        self, name: str, args: dict[str, Any], ctx: Any
    ) -> dict[str, Any]:
        raise AssertionError("a refused chat request must not run any tool")


@pytest.fixture(autouse=True)
def _set_standalone() -> Generator[None]:
    from contact_ops.core.config import get_settings

    settings = get_settings()
    previous = settings.STANDALONE_MODE
    settings.STANDALONE_MODE = True
    yield
    settings.STANDALONE_MODE = previous


def _client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, _RecordingLLMClient]:
    llm = _RecordingLLMClient()
    orchestrator = ChatOrchestrator(llm_client=llm, tool_executor=_RefusingExecutor())
    monkeypatch.setattr(chat_api, "ChatOrchestrator", lambda: orchestrator)
    return TestClient(app), llm


def _post(client: TestClient, messages: list[dict[str, str]]) -> int:
    return client.post("/chat", json={"messages": messages}).status_code


def test_message_cap_is_a_module_constant() -> None:
    assert MAX_CHAT_MESSAGES == 100
    assert MAX_CHAT_MESSAGE_CHARS == 32_000


def test_messages_at_the_cap_are_accepted_and_reach_the_llm(monkeypatch) -> None:
    client, llm = _client(monkeypatch)
    messages = [{"role": "user", "content": f"m{i}"} for i in range(MAX_CHAT_MESSAGES)]
    assert _post(client, messages) == 200
    assert len(llm.seen) == 1
    assert len(llm.seen[0]) == MAX_CHAT_MESSAGES + 1  # + the system prompt


def test_messages_just_over_the_cap_are_a_422_and_reach_no_llm(monkeypatch) -> None:
    client, llm = _client(monkeypatch)
    messages = [
        {"role": "user", "content": f"m{i}"} for i in range(MAX_CHAT_MESSAGES + 1)
    ]
    assert _post(client, messages) == 422
    assert llm.seen == []


def test_message_content_at_the_char_cap_is_accepted(monkeypatch) -> None:
    client, llm = _client(monkeypatch)
    messages = [{"role": "user", "content": "x" * MAX_CHAT_MESSAGE_CHARS}]
    assert _post(client, messages) == 200
    assert len(llm.seen) == 1


def test_message_content_just_over_the_char_cap_is_a_422(monkeypatch) -> None:
    client, llm = _client(monkeypatch)
    messages = [{"role": "user", "content": "x" * (MAX_CHAT_MESSAGE_CHARS + 1)}]
    assert _post(client, messages) == 422
    assert llm.seen == []


def test_validation_error_names_the_message_and_the_limit() -> None:
    with pytest.raises(ValueError) as excinfo:
        ChatRequest(messages=[{"role": "user", "content": "x" * (MAX_CHAT_MESSAGE_CHARS + 1)}])
    message = str(excinfo.value)
    assert "message 0" in message
    assert str(MAX_CHAT_MESSAGE_CHARS) in message
