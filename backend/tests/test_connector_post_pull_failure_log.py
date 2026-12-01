"""CO-SILENT-5: a failing post-pull agent pipeline must be logged, not silent.

Before the fix ``asyncio.create_task(_run_post_pull_agent_pipeline(...))``
had no done-callback, so a pipeline failure was an unretrieved task
exception on stderr only. The task is now tracked and its failure logged
at ERROR level as ``post_pull_pipeline_failed`` with the tenant id and the
exception type only (no message bodies).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from structlog.testing import capture_logs

from contact_ops.connectors import base


async def test_pipeline_failure_emits_error_log_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(tenant_id: uuid.UUID) -> None:
        raise RuntimeError("secret provider payload must not be logged")

    monkeypatch.setattr(base, "_run_post_pull_agent_pipeline", boom)
    tenant_id = uuid.uuid4()

    with capture_logs() as logs:
        task = base._start_post_pull_agent_pipeline(tenant_id)
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)  # let the done-callback run

    events = [e for e in logs if e["event"] == "post_pull_pipeline_failed"]
    assert len(events) == 1
    assert events[0]["log_level"] == "error"
    assert events[0]["tenant_id"] == str(tenant_id)
    assert events[0]["exception_type"] == "RuntimeError"
    # No message bodies in the log line.
    assert "secret provider payload" not in str(logs)


async def test_pipeline_success_logs_nothing_and_releases_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fine(tenant_id: uuid.UUID) -> None:
        return None

    monkeypatch.setattr(base, "_run_post_pull_agent_pipeline", fine)

    with capture_logs() as logs:
        task = base._start_post_pull_agent_pipeline(uuid.uuid4())
        assert task in base._POST_PULL_PIPELINE_TASKS
        await task
        await asyncio.sleep(0)

    assert not [e for e in logs if e["event"] == "post_pull_pipeline_failed"]
    assert task not in base._POST_PULL_PIPELINE_TASKS
