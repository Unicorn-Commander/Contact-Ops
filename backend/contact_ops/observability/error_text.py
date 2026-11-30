"""Reduce an arbitrary exception to a safe, bounded string for logging.

Arbitrary exceptions raised inside request handling can carry secrets in their
message: an ``httpx`` error stringifies to include the full request URL (query
string included, which can hold a one-time OAuth ``code``), and a client or
credential error can echo an ``Authorization`` header or a BYOK key. The global
handlers and connector run history must never persist or log that raw text.

These helpers reduce an exception to the exception CLASS plus a message with
URL userinfo, URL query strings and Authorization values stripped, truncated to
a fixed length. The full, unredacted text is never returned.

``describe_stack`` gives the handlers the other half an operator needs: where
it happened. It returns frames only (file, line, function, source line) for the
exception and its causes, never an exception message and never frame locals, so
it can be logged where ``exc_info=True`` (which prints the unredacted message)
cannot.
"""
from __future__ import annotations

import re
import traceback

MAX_MESSAGE_LEN = 200
MAX_STACK_LEN = 8000
# How many chained exceptions (``raise ... from ...`` / implicit context) to walk.
MAX_CHAIN_DEPTH = 5

# ``user:password@`` in the authority of any URL or DSN. Same pattern as
# ``routers/health.py::_redact_url_userinfo`` (kept local so this low-level
# module does not import a router): greedy up to the LAST ``@`` before the
# first ``/``, ``?`` or ``#``, so a password that itself contains ``@`` leaves
# no tail behind. The host and port are kept.
_USERINFO_RE = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]*@")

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
    """Strip URL userinfo, URL query strings and Authorization values, then truncate.

    The result is always at most ``limit`` characters and never contains URL
    userinfo, a URL query string or an Authorization credential.
    """
    if not message:
        return ""
    redacted = _USERINFO_RE.sub(rf"\g<scheme>{REDACTED}@", message)
    redacted = _QUERY_RE.sub(rf"\g<base>?{REDACTED}", redacted)
    redacted = _AUTH_RE.sub(rf"\1{REDACTED}", redacted)
    redacted = _SCHEME_TOKEN_RE.sub(rf"\1 {REDACTED}", redacted)
    if len(redacted) > limit:
        redacted = redacted[:limit]
    return redacted


def describe_exception(exc: BaseException, *, limit: int = MAX_MESSAGE_LEN) -> str:
    """Return a redacted, length-bounded message for *exc* (never the raw text)."""
    return redact_message(str(exc), limit=limit)


def describe_stack(exc: BaseException, *, limit: int = MAX_STACK_LEN) -> str:
    """Return where *exc* was raised: frames only, for it and for its causes.

    Each block is the exception CLASS followed by ``traceback.format_tb`` of its
    own traceback: file, line number, function name and the source line. That is
    code, not data: no exception message, no ``repr`` and no frame locals are
    ever included, so a secret carried in a message or a variable cannot reach
    the log through this string. The chain follows ``__cause__``, else
    ``__context__`` unless suppressed, at most ``MAX_CHAIN_DEPTH`` deep. When
    the text is longer than ``limit`` the END is kept (the innermost frames of
    the last block are the ones that say where it broke).
    """
    blocks: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(blocks) < MAX_CHAIN_DEPTH:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        head = type(current).__name__ if not blocks else f"caused by {type(current).__name__}"
        blocks.append(f"{head}:\n{frames}")
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__suppress_context__:
            current = None
        else:
            current = current.__context__
    stack = "".join(blocks)
    if len(stack) > limit:
        stack = stack[-limit:]
    return stack


__all__ = [
    "MAX_MESSAGE_LEN",
    "MAX_STACK_LEN",
    "describe_exception",
    "describe_stack",
    "redact_message",
]
