"""CO-SILENT-P3: edge-event enqueues share ONE outbox engine.

``_enqueue_graph_sync`` used to call ``create_async_engine`` per enqueued
edge event and never dispose it, leaking a connection pool per auto-link.
The engine is now created lazily once and reused across enqueues.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

import contact_ops.agents.outbox as outbox_module
import contact_ops.agents.voice_match as voice_match
from contact_ops.agents.voice_match import VoiceMatchAgent


class _FakeEngine:
    def __init__(self, url: str) -> None:
        self.url = url


async def test_two_enqueues_create_the_engine_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str] = []

    def fake_create_async_engine(url: str, **kwargs: object) -> _FakeEngine:
        created.append(url)
        return _FakeEngine(url)

    published: list[dict] = []

    class FakeOutbox:
        def __init__(self, *, engine: object, **kwargs: object) -> None:
            self.engine = engine

        async def publish(self, **kwargs: object) -> int:
            published.append(kwargs)
            return 1

    monkeypatch.setattr(voice_match, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(voice_match, "_EDGE_OUTBOX_ENGINE", None)
    monkeypatch.setattr(outbox_module, "EventOutbox", FakeOutbox)

    agent = VoiceMatchAgent()
    ctx = SimpleNamespace(audit_db=None, tenant_id=uuid4())

    for _ in range(2):
        await agent._enqueue_graph_sync(
            ctx=ctx,
            operation="edge_upsert",
            diar_label="S1",
            meeting_id=uuid4(),
            person_id=uuid4(),
            score=0.9,
        )

    assert len(created) == 1, "engine must be created once, not per enqueue"
    assert len(published) == 2
