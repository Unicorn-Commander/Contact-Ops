"""SECURITY regression: Sentry events must not carry the raw OAuth query string.

The Sentry ASGI integration copies ``request.query_string`` (unquoted) into every
event independent of ``send_default_pii``
(sentry_sdk/integrations/_asgi_common.py), and records the same string under the
``http.query`` span data key when tracing is on. An OAuth callback event would
otherwise carry its single-use ``code``/``state``. ``_before_send`` and
``_before_send_transaction`` redact those values. These tests drive the scrubbers
with plain dicts: no DSN, no network, no Sentry init.
"""
from __future__ import annotations

import json

from contact_ops.observability.sentry import (
    _before_send,
    _before_send_transaction,
)


def test_before_send_redacts_query_string() -> None:
    event = {
        "request": {
            "query_string": "code=abc&state=xyz&provider=gmail",
            "headers": {"Authorization": "Bearer t", "Accept": "*/*"},
        }
    }
    out = _before_send(event, {})
    rendered = json.dumps(out)
    assert "abc" not in rendered
    assert "xyz" not in rendered
    assert out["request"]["query_string"] == "code=[redacted]&state=[redacted]&provider=gmail"
    # Header scrubbing is preserved.
    assert out["request"]["headers"]["Authorization"] == "[scrubbed]"
    assert out["request"]["headers"]["Accept"] == "*/*"


def test_before_send_redacts_dict_query_string() -> None:
    event = {"request": {"query_string": {"code": "abc", "state": "xyz", "foo": "1"}}}
    out = _before_send(event, {})
    qs = out["request"]["query_string"]
    assert qs == {"code": "[redacted]", "state": "[redacted]", "foo": "1"}


def test_before_send_tolerates_missing_request() -> None:
    assert _before_send({"message": "boom"}, {}) == {"message": "boom"}
    assert _before_send({"request": {}}, {}) == {"request": {}}


def test_before_send_transaction_redacts_http_query_span() -> None:
    event = {
        "type": "transaction",
        "spans": [
            {"data": {"http.query": "code=abc&state=xyz&foo=1", "http.method": "GET"}},
            {"data": {"other": "keep"}},
            {"no_data": True},
        ],
    }
    out = _before_send_transaction(event, {})
    rendered = json.dumps(out)
    assert "abc" not in rendered
    assert "xyz" not in rendered
    span0 = out["spans"][0]["data"]
    assert span0["http.query"] == "code=[redacted]&state=[redacted]&foo=1"
    assert span0["http.method"] == "GET"
    assert out["spans"][1]["data"] == {"other": "keep"}


def test_before_send_transaction_tolerates_missing_spans() -> None:
    assert _before_send_transaction({"type": "transaction"}, {}) == {"type": "transaction"}
