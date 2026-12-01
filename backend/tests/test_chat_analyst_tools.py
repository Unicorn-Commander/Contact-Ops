"""The in-app analyst: which tools the model gets, and how it finds people by name."""

from __future__ import annotations

from typing import Any

from contact_ops.services.chat_orchestrator import SYSTEM_PROMPT
from contact_ops.services.chat_tools import (
    ChatToolExecutor,
    _compact_rows,
)


def _definitions() -> dict[str, dict[str, Any]]:
    return {d["function"]["name"]: d["function"] for d in ChatToolExecutor().definitions()}


def test_name_search_tools_are_offered_with_a_query_parameter() -> None:
    definitions = _definitions()
    for name in ("search_people", "search_organizations"):
        assert "query" in definitions[name]["parameters"]["properties"]


def test_prompt_requires_a_name_search_before_saying_a_record_is_missing() -> None:
    assert "search_people" in SYSTEM_PROMPT
    assert "search_organizations" in SYSTEM_PROMPT
    assert "Never say a record does not exist until a name search" in SYSTEM_PROMPT


def test_compact_rows_drops_empty_fields_and_keeps_values() -> None:
    result = {
        "items": [
            {
                "person_id": "p1",
                "display_name": "Dana Fictional",
                "primary_email": None,
                "tags": [],
                "etag": "abc",
                "communication_strength": 0.0,
            }
        ],
        "count": 1,
        "total_count": 1,
    }
    assert _compact_rows(result) == {
        "items": [
            {"person_id": "p1", "display_name": "Dana Fictional", "communication_strength": 0.0}
        ],
        "count": 1,
        "total_count": 1,
    }
