"""CO-LOG-LEVEL-1: INFO logs are actually emitted, not silently dropped.

The deployed app kept the stdlib root logger at its WARNING default, so
structlog's ``filter_by_level`` dropped every INFO line, including
``contact_ops_starting`` and the ``contact_ops_controls`` boot line.
``configure_logging()`` must wire the stdlib root level (and the structlog
filter) to the LOG_LEVEL setting, default INFO.
"""

from __future__ import annotations

import io
import json
import logging

import pytest
import structlog

from contact_ops.core.config import Settings, controls_summary, get_settings
from contact_ops.main import configure_logging, resolve_log_level

_DB_URL = "postgresql+asyncpg://runtime:password@localhost/contact_ops_db"


@pytest.fixture(autouse=True)
def _restore_root_logging():
    root = logging.getLogger()
    saved_level = root.level
    saved_handlers = list(root.handlers)
    yield
    root.setLevel(saved_level)
    root.handlers[:] = saved_handlers


def _emit_controls_line() -> None:
    # Mirrors the real boot call in contact_ops/main.py lifespan.
    log = structlog.get_logger("contact_ops.main")
    log.info("contact_ops_controls", **controls_summary(get_settings()))


def test_contact_ops_controls_line_emitted_at_default_level(caplog) -> None:
    """Must FAIL on the old code: root stayed WARNING, INFO line dropped."""
    configure_logging()
    _emit_controls_line()
    matches = [
        record
        for record in caplog.records
        if "contact_ops_controls" in record.getMessage()
    ]
    assert matches, "contact_ops_controls INFO line was not emitted"
    assert matches[0].levelno == logging.INFO


def test_handler_emits_pure_json_lines() -> None:
    """SB1: must FAIL on the pre-fix head: basicConfig's default format
    prefixed every line with 'INFO:name:', breaking JSON log ingestion."""
    root = logging.getLogger()
    root.handlers.clear()
    configure_logging()
    assert root.handlers, "configure_logging must install a root handler"
    handler = root.handlers[0]
    assert handler.formatter is not None
    assert handler.formatter._fmt == "%(message)s"
    stream = io.StringIO()
    saved_stream = handler.stream
    handler.setStream(stream)
    try:
        structlog.get_logger("contact_ops.main").info("sb1_pure_json_probe")
        handler.flush()
    finally:
        handler.setStream(saved_stream)
    line = stream.getvalue().strip()
    payload = json.loads(line)
    assert payload["event"] == "sb1_pure_json_probe"


def test_default_root_level_is_info() -> None:
    configure_logging()
    assert logging.getLogger().getEffectiveLevel() == logging.INFO


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("debug", logging.DEBUG),
        ("Info", logging.INFO),
        ("warning", logging.WARNING),
        ("ERROR", logging.ERROR),
        ("critical", logging.CRITICAL),
    ],
)
def test_levels_accepted_case_insensitively(raw: str, expected: int) -> None:
    configure_logging(raw)
    assert logging.getLogger().level == expected


def test_unknown_level_falls_back_to_info_with_one_warn(caplog) -> None:
    configure_logging("verbose")
    assert logging.getLogger().level == logging.INFO
    warns = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "log_level_unknown" in record.getMessage()
    ]
    assert len(warns) == 1


def test_settings_log_level_case_insensitive_and_unknown_survives_load() -> None:
    lower = Settings(DATABASE_URL=_DB_URL, LOG_LEVEL="debug")
    assert lower.LOG_LEVEL == "DEBUG"
    unknown = Settings(DATABASE_URL=_DB_URL, LOG_LEVEL="verbose")
    assert unknown.LOG_LEVEL == "VERBOSE"
    assert resolve_log_level(unknown.LOG_LEVEL) == "INFO"
