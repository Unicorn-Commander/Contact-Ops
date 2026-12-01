"""CO-CONFIG-F2: Settings refuses wildcard CORS with credentials.

main.py's CORS comment promises "the Settings validator refuses that combo
at startup"; this test pins the validator down.
"""

from __future__ import annotations

import pytest

from contact_ops.core.config import Settings


def _settings(**kwargs: object) -> Settings:
    return Settings(
        DATABASE_URL="postgresql+asyncpg://runtime:password@localhost/contact_ops_db",
        ENV="test",
        STANDALONE_MODE=True,
        **kwargs,
    )


def test_wildcard_cors_with_credentials_is_refused() -> None:
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        _settings(CORS_ORIGINS=["*"], CORS_ALLOW_CREDENTIALS=True)


def test_wildcard_cors_without_credentials_is_accepted() -> None:
    settings = _settings(CORS_ORIGINS=["*"], CORS_ALLOW_CREDENTIALS=False)
    assert settings.CORS_ORIGINS == ["*"]


def test_named_origin_with_credentials_is_accepted() -> None:
    settings = _settings(
        CORS_ORIGINS=["https://contacts.example.com"],
        CORS_ALLOW_CREDENTIALS=True,
    )
    assert settings.CORS_ORIGINS == ["https://contacts.example.com"]
    assert settings.CORS_ALLOW_CREDENTIALS is True


def test_default_empty_cors_list_stays_valid() -> None:
    settings = _settings()
    assert settings.CORS_ORIGINS == []
