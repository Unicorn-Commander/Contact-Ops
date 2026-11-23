"""SECURITY regression: uvicorn access log must not record OAuth code/state.

uvicorn logs each request line with the raw query string appended
(``get_path_with_query_string``). The connector OAuth callbacks are
``GET /api/connectors/{gmail,m365}/oauth/callback?code=...&state=...``
(api/connectors.py), so the single-use ``code`` and ``state`` used to be written
to the access log on every callback. A ``logging.Filter`` on the
``uvicorn.access`` logger rewrites those values to ``[redacted]`` while keeping
the keys and every other parameter. The access log itself stays on.
"""
from __future__ import annotations

import logging

from contact_ops.observability import access_log
from contact_ops.observability.access_log import (
    AccessLogQueryRedactionFilter,
    install_access_log_redaction,
)
from contact_ops.observability.query_redaction import SENSITIVE_QUERY_KEYS

# uvicorn's default access-log format and the positional args it passes:
#   '%s - "%s %s HTTP/%s" %d' % (host, method, path_with_query, http_version, status)
_UVICORN_MSG = '%s - "%s %s HTTP/%s" %d'


def _make_record(path_with_query: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=_UVICORN_MSG,
        args=("203.0.113.7:54321", "GET", path_with_query, "1.1", 200),
        exc_info=None,
    )


def _render(path_with_query: str) -> str:
    record = _make_record(path_with_query)
    assert AccessLogQueryRedactionFilter().filter(record) is True
    return record.getMessage()


def test_access_log_redacts_oauth_code_and_state() -> None:
    line = _render("/api/connectors/gmail/oauth/callback?code=abc&state=xyz")
    assert "abc" not in line
    assert "xyz" not in line
    assert "code=[redacted]" in line
    assert "state=[redacted]" in line
    # The route and method survive; only the secret values are masked.
    assert "GET /api/connectors/gmail/oauth/callback" in line


def test_access_log_keeps_non_sensitive_params() -> None:
    line = _render("/api/connectors/gmail/oauth/callback?code=abc&provider=gmail&foo=1")
    assert "abc" not in line
    assert "provider=gmail" in line
    assert "foo=1" in line


def test_access_log_redacts_full_sensitive_key_set() -> None:
    query = "&".join(f"{k}=secretvalue" for k in sorted(SENSITIVE_QUERY_KEYS))
    line = _render(f"/api/connectors/m365/oauth/callback?{query}")
    assert "secretvalue" not in line
    for key in SENSITIVE_QUERY_KEYS:
        assert f"{key}=[redacted]" in line


def test_access_log_leaves_query_free_path_untouched() -> None:
    line = _render("/api/persons")
    assert "GET /api/persons" in line
    assert "[redacted]" not in line


def test_install_is_idempotent_and_attaches_one_filter() -> None:
    logger = logging.getLogger("uvicorn.access")
    original = list(logger.filters)
    original_installed = access_log._INSTALLED
    try:
        access_log._INSTALLED = False
        for f in [x for x in logger.filters if isinstance(x, AccessLogQueryRedactionFilter)]:
            logger.removeFilter(f)
        install_access_log_redaction()
        install_access_log_redaction()
        attached = [f for f in logger.filters if isinstance(f, AccessLogQueryRedactionFilter)]
        assert len(attached) == 1
    finally:
        for f in [x for x in logger.filters if isinstance(x, AccessLogQueryRedactionFilter)]:
            logger.removeFilter(f)
        for f in original:
            logger.addFilter(f)
        access_log._INSTALLED = original_installed
