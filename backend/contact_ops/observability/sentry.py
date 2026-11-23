"""Sentry error tracking — DORMANT until SENTRY_DSN is set.

Mirrors the dormant pattern used across Contact-Ops (entitlement, OTel): with no
DSN configured the whole path no-ops, so the SDK adds zero behavior in prod
until someone deliberately points it at a Sentry project. When enabled:

- send_default_pii is HARDCODED False (not a flag). This is multi-tenant contact
  PII under RLS; Sentry's PII mode would attach request bodies/headers/IPs — a
  cross-tenant leak and a tenants.gdpr_mode problem. A before_send scrubber also
  strips auth headers as defence-in-depth.
- APM tracing + profiling default OFF (0.0 sample) until raised via settings.
- Errors are tagged with tenant_id/uc_uid by the request middleware so they're
  attributable without exposing the underlying contact data.

Idempotent (mirrors otel.py's _INITIALIZED guard) so a reload can't double-init.
"""

from __future__ import annotations

from typing import Any

import structlog

from contact_ops.core.config import Settings
from contact_ops.observability.query_redaction import (
    REDACTED,
    is_sensitive_query_key,
    redact_query_values,
)

logger = structlog.get_logger(__name__)

_INITIALIZED = False

# Header keys scrubbed from any event before it leaves the process.
_SENSITIVE_HEADERS = frozenset(
    {"authorization", "cookie", "set-cookie", "x-api-key", "x-request-id"}
)


def _redact_query_field(query: Any) -> Any:
    """Redact sensitive values in a Sentry query_string field (str or dict)."""
    if isinstance(query, str):
        return redact_query_values(query)
    if isinstance(query, dict):
        for key in list(query):
            if is_sensitive_query_key(str(key)):
                query[key] = REDACTED
    return query


def _before_send(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Scrub sensitive request headers and the raw query string.

    The ASGI integration copies ``request.query_string`` (unquoted) into every
    event independent of ``send_default_pii`` (sentry_sdk/integrations/_asgi_common.py),
    so an OAuth callback event would otherwise carry its ``code``/``state``.
    Defence-in-depth on top of PII being hardcoded off.
    """
    try:
        request = event.get("request")
        if isinstance(request, dict):
            headers = request.get("headers")
            if isinstance(headers, dict):
                for key in list(headers):
                    if key.lower() in _SENSITIVE_HEADERS:
                        headers[key] = "[scrubbed]"
            if "query_string" in request:
                request["query_string"] = _redact_query_field(request["query_string"])
    except Exception:  # noqa: BLE001, S110 — scrubbing must never break error reporting
        pass
    return event


def _before_send_transaction(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Redact the ``http.query`` span attribute the same way as the event query.

    When tracing is on, the ASGI integration records the raw query string under
    the ``http.query`` span data key.
    """
    try:
        spans = event.get("spans")
        if isinstance(spans, list):
            for span in spans:
                if not isinstance(span, dict):
                    continue
                data = span.get("data")
                if isinstance(data, dict) and "http.query" in data:
                    data["http.query"] = _redact_query_field(data["http.query"])
    except Exception:  # noqa: BLE001, S110 — scrubbing must never break tracing
        pass
    return event


def init_sentry(settings: Settings) -> bool:
    """Initialise Sentry if SENTRY_DSN is set. Returns True iff active.

    No-op (returns False) when the DSN is empty or the SDK isn't installed.
    """
    global _INITIALIZED
    if _INITIALIZED:
        return True
    if not settings.SENTRY_DSN:
        logger.info("sentry_dormant", reason="SENTRY_DSN unset")
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration
    except ImportError:
        logger.warning("sentry_sdk_missing", reason="sentry-sdk not installed")
        return False

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.ENV,
        release=f"contact-ops@{settings.APP_VERSION}",
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        profiles_sample_rate=settings.SENTRY_PROFILES_SAMPLE_RATE,
        send_default_pii=False,  # NEVER true — multi-tenant contact PII
        integrations=[StarletteIntegration(), FastApiIntegration()],
        before_send=_before_send,
        before_send_transaction=_before_send_transaction,
    )
    _INITIALIZED = True
    logger.info("sentry_initialized", environment=settings.ENV)
    return True


def tag_request_scope(tenant_id: str | None, uc_uid: str | None) -> None:
    """Attach tenant_id/uc_uid tags to the active Sentry scope (no-op if off)."""
    if not _INITIALIZED:
        return
    try:
        import sentry_sdk

        if tenant_id:
            sentry_sdk.set_tag("tenant_id", tenant_id)
        if uc_uid:
            sentry_sdk.set_tag("uc_uid", uc_uid)
    except Exception:  # noqa: BLE001, S110 — tagging must never break the request
        pass
