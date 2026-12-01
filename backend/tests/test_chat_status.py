"""GET /chat/status tells the app whether the analyst can answer here."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient

from contact_ops.core.config import get_settings
from contact_ops.main import app


@pytest.fixture
def standalone() -> Generator[None]:
    settings = get_settings()
    previous = settings.STANDALONE_MODE
    settings.STANDALONE_MODE = True
    yield
    settings.STANDALONE_MODE = previous


@pytest.mark.parametrize(
    ("base_url", "api_key", "expected"),
    [("http://llm.test/v1", "k", True), ("", "k", False), ("http://llm.test/v1", "", False)],
)
def test_status_follows_the_model_settings(
    monkeypatch: pytest.MonkeyPatch,
    standalone: None,
    base_url: str,
    api_key: str,
    expected: bool,
) -> None:
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_API_KEY", api_key)
    response = TestClient(app).get("/chat/status")
    assert response.status_code == 200
    assert response.json() == {"enabled": expected}


def test_status_needs_a_sign_in() -> None:
    settings = get_settings()
    previous = settings.STANDALONE_MODE
    settings.STANDALONE_MODE = False
    try:
        assert TestClient(app).get("/chat/status").status_code == 401
    finally:
        settings.STANDALONE_MODE = previous
