"""CO-CONFIG-F3: boot log line naming which protections are on/off.

The helper under test builds the kwargs dict for the `contact_ops_controls`
startup log. Names and booleans only: never a secret or URL value.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from contact_ops.core.config import Settings, controls_summary

EXPECTED_KEYS = {
    "rate_limit_enabled",
    "rate_limit_shadow",
    "security_headers_enabled",
    "security_headers_shadow",
    "ssrf_guard_enabled",
    "ssrf_shadow",
    "body_size_limit_enabled",
    "body_size_shadow",
    "entitlement_enforced",
    "billing_quota_enforced",
    "membership_gate_enforced",
    "retention_sweep_enabled",
    "retention_sweep_shadow",
    "cors_origins_empty",
}

SECRET_LOOKING = ("secret", "token", "password", "dsn", "url")


def _settings(**kwargs: object) -> Settings:
    return Settings(
        DATABASE_URL="postgresql+asyncpg://runtime:password@localhost/contact_ops_db",
        ENV="test",
        STANDALONE_MODE=True,
        **kwargs,
    )


def test_controls_summary_has_expected_keys_and_only_booleans() -> None:
    summary = controls_summary(_settings())
    assert EXPECTED_KEYS <= set(summary)
    assert all(isinstance(value, bool) for value in summary.values())


def test_controls_summary_exposes_no_secret_looking_fields() -> None:
    summary = controls_summary(_settings())
    for name in summary:
        lowered = name.lower()
        assert not any(marker in lowered for marker in SECRET_LOOKING), name


def test_controls_summary_tracks_flag_values() -> None:
    summary = controls_summary(
        _settings(
            RATE_LIMIT_ENABLED=True,
            RATE_LIMIT_SHADOW=False,
            RETENTION_SWEEP_ENABLED=True,
            CORS_ORIGINS=["https://contacts.example.com"],
        )
    )
    assert summary["rate_limit_enabled"] is True
    assert summary["rate_limit_shadow"] is False
    assert summary["retention_sweep_enabled"] is True
    assert summary["cors_origins_empty"] is False


def test_defaults_report_protections_off() -> None:
    summary = controls_summary(_settings())
    assert summary["rate_limit_enabled"] is False
    assert summary["cors_origins_empty"] is True


def test_main_logs_the_controls_line_at_startup() -> None:
    main_py = (
        Path(__file__).resolve().parents[1] / "contact_ops" / "main.py"
    ).read_text(encoding="utf-8")
    assert '"contact_ops_controls"' in main_py
    assert "controls_summary(settings)" in main_py


@pytest.mark.parametrize("flag", ["RATE_LIMIT_ENABLED", "SSRF_GUARD_ENABLED"])
def test_flags_are_real_settings_fields(flag: str) -> None:
    assert hasattr(_settings(), flag)
