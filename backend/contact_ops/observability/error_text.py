"""Reduce an arbitrary exception to a safe, bounded string for logging.

Arbitrary exceptions raised inside request handling can carry secrets in their
message: an ``httpx`` error stringifies to include the full request URL (query
string included, which can hold a one-time OAuth ``code``), and a client or
credential error can echo an ``Authorization`` header or a BYOK key. The global
handlers and connector run history must never persist or log that raw text.

These helpers reduce an exception to the exception CLASS plus a message with
URL query strings and Authorization values stripped, truncated to a fixed
length. The full, unredacted text is never returned.
"""
from __future__ import annotations

import re

MAX_MESSAGE_LEN = 200

# A URL query string: everything from the first '?' after a scheme up to the
# next whitespace. The scheme + path half is kept (diagnostic), the query half
# is replaced.
_QUERY_RE = re.compile(r"(?P<base>[a-zA-Z][a-zA-Z0-9+.-]*://[^\s?]*?)\?[^\s]*")
# An Authorization header value, e.g. "REMOVED" or
# "authorization=Basic ...". The whole credential (scheme + token) is dropped.
_AUTH_RE = re.compile(r"(?i)\b(authorization\s*[:=]\s*)\S+(?:\s+\S+)?")
# A bare bearer/basic token appearing anywhere in the message.
_SCHEME_TOKEN_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")

REDACTED = "[redacted]"


def redact_message(message: str, *, limit: int = MAX_MESSAGE_LEN) -> str:
    """Strip URL query strings and Authorization values, then truncate.

    The result is always at most ``limit`` characters and never contains a URL
    query string or an Authorization credential.
    """
    if not message:
        return ""
    redacted = _QUERY_RE.sub(rf"\g<base>?{REDACTED}", message)
    redacted = _AUTH_RE.sub(rf"\1{REDACTED}", redacted)
    redacted = _SCHEME_TOKEN_RE.sub(rf"\1 {REDACTED}", redacted)
    if len(redacted) > limit:
        redacted = redacted[:limit]
    return redacted


def describe_exception(exc: BaseException, *, limit: int = MAX_MESSAGE_LEN) -> str:
    """Return a redacted, length-bounded message for *exc* (never the raw text)."""
    return redact_message(str(exc), limit=limit)


__all__ = ["MAX_MESSAGE_LEN", "describe_exception", "redact_message"]
