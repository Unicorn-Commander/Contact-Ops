"""ERR-CNT-2: external purge failures must not echo raw exceptions to callers.

Both offboard paths (``offboard_tenant`` via tenancy._purge_tenant_external_best_effort
and the person erase via compliance_erasure._purge_external_best_effort) used to
return ``{"error": str(exc)}`` from Garage / FalkorDB / Qdrant. The raw text can
carry internal hostnames. The answer now carries a fixed ``external_purge_failed``
marker (the store name is the dict key); the detail stays in the log.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

import contact_ops.main  # noqa: F401  (configures structlog onto stdlib for caplog)
import contact_ops.services.compliance_erasure as ce
from contact_ops.mcp.tools.tenancy import _purge_tenant_external_best_effort

_LEAK = "SECRET_HOST:6379"


class _RaisingGarage:
    async def delete_tenant_buckets(self, *, tenant_slug: str, settings: Any = None) -> dict:
        raise RuntimeError(f"garage unreachable at {_LEAK}")


class _RaisingFalkor:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"falkordb unreachable at {_LEAK}")


@pytest.mark.asyncio
async def test_offboard_external_purge_hides_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    async def _boom(*, tenant_slug: str, settings: Any = None) -> dict:
        raise RuntimeError(f"garage unreachable at {_LEAK}")

    monkeypatch.setattr(
        "contact_ops.services.garage_lifecycle.delete_tenant_buckets", _boom
    )
    monkeypatch.setattr(
        "contact_ops.agents.graph_sync.falkordb_client.FalkorDBGraphClient",
        _RaisingFalkor,
    )

    out = await _purge_tenant_external_best_effort(
        slug="acme", graph_name="contact_ops__acme"
    )

    assert out["garage"] == {"error": "external_purge_failed"}
    assert out["falkordb"] == {"error": "external_purge_failed"}
    assert _LEAK not in str(out)
    # The caller can still tell WHICH store failed (the dict key), and the raw
    # detail (with the internal host) is in the log.
    assert _LEAK in caplog.text


class _FakeDb:
    async def scalar(self, *_a: Any, **_k: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_person_erase_external_purge_hides_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    def _boom_voice() -> Any:
        raise RuntimeError(f"qdrant unreachable at {_LEAK}")

    monkeypatch.setattr(
        "contact_ops.services.qdrant_voice.get_voice_service", _boom_voice
    )

    out = await ce._purge_external_best_effort(
        _FakeDb(), "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
    )

    assert out["qdrant"] == {"error": "external_purge_failed"}
    assert _LEAK not in str(out)
    assert _LEAK in caplog.text
