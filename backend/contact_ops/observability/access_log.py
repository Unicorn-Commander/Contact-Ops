"""Redact OAuth one-time secrets from the uvicorn access log.

uvicorn logs every request line with ``get_path_with_query_string``, which
appends the raw query string (uvicorn/protocols/utils.py). The connector OAuth
callbacks are ``GET /api/connectors/{gmail,m365}/oauth/callback?code=...&state=...``
(api/connectors.py), so without redaction the single-use ``code`` and ``state``
land in the access log on every callback.

This installs a ``logging.Filter`` on the ``uvicorn.access`` logger that rewrites
the query string of the logged path, replacing the values of the sensitive keys
with ``[redacted]`` while keeping the keys and every other parameter. The access
log itself stays ON; only the secret values are masked.
"""
from __future__ import annotations

import logging
from typing import Any

from contact_ops.observability.query_redaction import redact_query_values

_ACCESS_LOGGER_NAME = "uvicorn.access"

_INSTALLED = False


class AccessLogQueryRedactionFilter(logging.Filter):
    """Rewrite sensitive query-param values in a uvicorn access-log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple):
                record.args = tuple(
                    redact_query_values(a) if isinstance(a, str) and "?" in a else a
                    for a in args
                )
            elif isinstance(args, str) and "?" in args:
                record.args = redact_query_values(args)
        except Exception:  # noqa: BLE001, S110 — redaction must never drop a log line
            pass
        return True


def install_access_log_redaction() -> Any:
    """Attach the redaction filter to the uvicorn access logger (idempotent).

    Called once at boot where logging is configured. Returns the filter so the
    caller/tests can reason about it; repeated calls do not stack filters.
    """
    global _INSTALLED
    access_logger = logging.getLogger(_ACCESS_LOGGER_NAME)
    if _INSTALLED:
        return next(
            (f for f in access_logger.filters if isinstance(f, AccessLogQueryRedactionFilter)),
            None,
        )
    access_filter = AccessLogQueryRedactionFilter()
    access_logger.addFilter(access_filter)
    _INSTALLED = True
    return access_filter
