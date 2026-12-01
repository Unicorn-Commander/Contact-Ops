"""CO-CONFIG-F5: unset PROJECT_OPS_BASE_URL warns once, still returns [].

Before the fix the inbox "Related work" card silently read as "no case
files" when the federation peer was never configured.
"""

from __future__ import annotations

import uuid

import pytest
from structlog.testing import capture_logs

from contact_ops.services import case_file_links


@pytest.fixture(autouse=True)
def _unset_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROJECT_OPS_BASE_URL", raising=False)
    monkeypatch.setattr(case_file_links, "_missing_base_url_warned", False)


async def test_unset_base_url_logs_warning_once_across_two_calls() -> None:
    tenant_id = uuid.uuid4()
    aggregate_id = uuid.uuid4()

    with capture_logs() as logs:
        first = await case_file_links.link_case_files(
            redis=None, tenant_id=tenant_id, aggregate_id=aggregate_id
        )
        second = await case_file_links.link_case_files(
            redis=None, tenant_id=tenant_id, aggregate_id=aggregate_id
        )

    assert first == []
    assert second == []
    warnings = [e for e in logs if e["log_level"] == "warning"]
    assert len(warnings) == 1
    assert "PROJECT_OPS_BASE_URL" in str(warnings[0])


async def test_empty_base_url_also_warns_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROJECT_OPS_BASE_URL", "")
    with capture_logs() as logs:
        result = await case_file_links.link_case_files(
            redis=None, tenant_id=uuid.uuid4(), aggregate_id=uuid.uuid4()
        )
    assert result == []
    assert sum(1 for e in logs if e["log_level"] == "warning") == 1
