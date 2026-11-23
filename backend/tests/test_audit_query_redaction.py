"""SECURITY regression: audit middleware must redact OAuth secrets in query.

``AuditMiddleware`` records ``request.url.query`` into ``action_event.payload``
on every authenticated request. Connector OAuth callbacks arrive as
``?code=...&state=...`` (api/connectors.py), so those single-use secrets used to
be persisted verbatim. The fix redacts the values of a fixed set of sensitive
keys while keeping every other param.
"""
from __future__ import annotations

from contact_ops.middleware.audit import _SENSITIVE_QUERY_KEYS, _redact_query


def test_redact_query_redacts_oauth_code_and_state() -> None:
    assert (
        _redact_query("code=abc&state=xyz&foo=1")
        == "code=[redacted]&state=[redacted]&foo=1"
    )


def test_redact_query_keeps_non_sensitive_params() -> None:
    assert _redact_query("provider=gmail&foo=bar") == "provider=gmail&foo=bar"
    assert _redact_query("") == ""


def test_redact_query_covers_full_sensitive_key_set() -> None:
    expected = "&".join(f"{k}=[redacted]" for k in sorted(_SENSITIVE_QUERY_KEYS))
    query = "&".join(f"{k}=secretvalue" for k in sorted(_SENSITIVE_QUERY_KEYS))
    assert _redact_query(query) == expected


def test_redact_query_is_case_insensitive_on_key() -> None:
    assert _redact_query("Code=abc&State=xyz") == "Code=[redacted]&State=[redacted]"


def test_redact_query_preserves_order_and_duplicates() -> None:
    assert (
        _redact_query("a=1&code=two&b=3&code=four")
        == "a=1&code=[redacted]&b=3&code=[redacted]"
    )


def test_redact_query_keeps_encoded_value_of_safe_param() -> None:
    # A safe param whose value contains reserved chars stays encoded.
    assert _redact_query("q=a%26b") == "q=a%26b"


def test_redact_query_redacts_pkce_and_client_secret() -> None:
    # CO50-R2-3: client_secret and code_verifier joined the audit key list.
    assert "client_secret" in _SENSITIVE_QUERY_KEYS
    assert "code_verifier" in _SENSITIVE_QUERY_KEYS
    assert (
        _redact_query("client_secret=abc&code_verifier=xyz&foo=1")
        == "client_secret=[redacted]&code_verifier=[redacted]&foo=1"
    )
