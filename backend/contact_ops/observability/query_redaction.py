"""Shared redaction of one-time secrets carried in HTTP query strings.

OAuth connector callbacks arrive as ``GET /api/connectors/{provider}/oauth/
callback?code=...&state=...`` (api/connectors.py). Those values are single-use
secrets. They leak through several sinks that copy the raw query string:

* the uvicorn access log (``get_path_with_query_string`` appends the raw query);
* Sentry events, whose ASGI integration copies ``request.query_string``.

This module holds the one redactor those sinks share so the key set stays in
one place. It is intentionally minimal: it keeps every non-sensitive parameter
byte-for-byte and only replaces the value of a sensitive key, so it never
re-encodes a legitimate path or query.
"""
from __future__ import annotations

from urllib.parse import unquote

# Query keys whose values are one-time secrets. Keys are matched case-insensitively
# and after percent-decoding (so an encoded form such as ``c%6Fde`` is caught too).
SENSITIVE_QUERY_KEYS = frozenset(
    {
        "code",
        "state",
        "client_secret",
        "code_verifier",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
    }
)

REDACTED = "[redacted]"


def is_sensitive_query_key(key: str) -> bool:
    """True if a query key names a one-time secret.

    The single matcher every sink shares. The key is percent-decoded before the
    case-insensitive lookup, so ``c%6Fde`` matches ``code`` the same as a literal
    ``code`` would.
    """
    return unquote(key).lower() in SENSITIVE_QUERY_KEYS


def _redact_kv(query: str) -> str:
    if not query:
        return query
    parts: list[str] = []
    for part in query.split("&"):
        key, _sep, _value = part.partition("=")
        if is_sensitive_query_key(key):
            parts.append(f"{key}={REDACTED}")
        else:
            parts.append(part)
    return "&".join(parts)


def redact_query_values(text: str) -> str:
    """Replace sensitive query-param values with ``[redacted]``.

    *text* may be a bare query string (``code=abc&state=xyz``) or a full path
    with query (``/callback?code=abc&state=xyz``); the part after the first
    ``?`` is treated as the query. Keys are kept (original case), non-sensitive
    parameters are returned unchanged.
    """
    if not text:
        return text
    if "?" in text:
        head, sep, tail = text.partition("?")
        return head + sep + _redact_kv(tail)
    return _redact_kv(text)
