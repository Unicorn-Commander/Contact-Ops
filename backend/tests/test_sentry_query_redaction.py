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

from contact_ops.observability.query_redaction import (
    is_sensitive_query_key,
    redact_query_values,
)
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


# --- CNT-R3-1: transaction events carry the query in more than spans[] ---------


def test_before_send_transaction_scrubs_all_query_sinks() -> None:
    # The exact shape the orchestrator flagged: query_string, the root-span
    # http.query under contexts.trace.data, and an empty spans list.
    event = {
        "type": "transaction",
        "request": {"query_string": "code=SECRET&state=S2"},
        "contexts": {"trace": {"data": {"http.query": "code=SECRET"}}},
        "spans": [],
    }
    out = _before_send_transaction(event, {})
    rendered = json.dumps(out)
    assert "SECRET" not in rendered
    assert "S2" not in rendered


def test_before_send_transaction_scrubs_request_url_query() -> None:
    event = {
        "type": "transaction",
        "request": {"url": "https://example.com/cb?code=SECRET&state=S2&foo=1"},
    }
    out = _before_send_transaction(event, {})
    rendered = json.dumps(out)
    assert "SECRET" not in rendered
    assert "S2" not in rendered
    assert "foo=1" in rendered


def test_before_send_transaction_scrubs_list_form_query_string() -> None:
    event = {
        "type": "transaction",
        "request": {"query_string": [["code", "SECRET"], ["state", "S2"], ["foo", "1"]]},
    }
    out = _before_send_transaction(event, {})
    rendered = json.dumps(out)
    assert "SECRET" not in rendered
    assert "S2" not in rendered
    assert ["foo", "1"] in out["request"]["query_string"]


def test_before_send_scrubs_request_url_query() -> None:
    event = {"request": {"url": "https://example.com/cb?code=SECRET&foo=1"}}
    out = _before_send(event, {})
    rendered = json.dumps(out)
    assert "SECRET" not in rendered
    assert "foo=1" in rendered


# --- CNT-R3-2: sensitive keys match after percent-decoding --------------------


def test_is_sensitive_query_key_percent_decodes_key() -> None:
    assert is_sensitive_query_key("c%6Fde") is True
    assert is_sensitive_query_key("code") is True
    assert is_sensitive_query_key("CODE") is True
    assert is_sensitive_query_key("foo") is False


def test_redact_query_values_scrubs_percent_encoded_key() -> None:
    assert (
        redact_query_values("c%6Fde=SECRET&state=S2&foo=1")
        == "c%6Fde=[redacted]&state=[redacted]&foo=1"
    )


def test_before_send_transaction_scrubs_percent_encoded_key_in_span() -> None:
    event = {"type": "transaction", "spans": [{"data": {"http.query": "c%6Fde=SECRET"}}]}
    out = _before_send_transaction(event, {})
    assert "SECRET" not in json.dumps(out)
