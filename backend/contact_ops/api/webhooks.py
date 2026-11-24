"""Inbound billing webhooks — Lago subscription events drive plan entitlement.

``POST /api/webhooks/lago`` is how a payment event becomes an entitlement change:
Lago fires ``subscription.created`` / ``subscription.started`` when a tenant
subscribes to a plan and ``subscription.terminated`` when it ends, and this
endpoint translates the plan code into a ``tenants.plan_tier`` via the plan
catalog, then writes it (audited, under the admin DSN) through
:func:`contact_ops.billing.plan_admin.set_tenant_plan_tier`.

This is a MONEY path, so authentication and the tier map are strict:

  * AUTH FAILS CLOSED. Real Lago does NOT send a static shared secret — it signs
    every delivery with a per-payload RS256 JWT (its private key) and exposes the
    matching public key at ``GET {LAGO_API_URL}/webhooks/public_key`` (a
    base64-encoded PEM). The DEFAULT auth path therefore verifies the
    ``X-Lago-Signature`` JWT with RS256 against that public key (fetched+cached,
    or a configured PEM in ``LAGO_WEBHOOK_PUBLIC_KEY``) and fails closed on an
    invalid / missing signature (401). When no public key can be obtained the
    endpoint is disabled (503) — an unauthenticated caller can NEVER move a
    tenant's entitlement.
  * STATIC-SECRET path is OPT-IN ONLY. For deployments where a trusted reverse
    proxy / Lago sidecar already validates the real signature and injects a
    static shared secret, set ``LAGO_WEBHOOK_STATIC_SECRET``; when it is set the
    endpoint constant-time-compares that secret against ``X-Lago-Signature`` (or
    ``Authorization: Bearer``) INSTEAD of JWT verification. Blank (the default)
    => real JWT verification.
  * The JWT middleware bypasses ``/api/webhooks`` (Lago cannot send a bearer
    Keycloak JWT); the signature check above is this route's ONLY auth, so it is
    mandatory.
  * UNKNOWN PLAN CODE -> NO CHANGE. ``tier_for_lago_plan_code`` returns None for a
    code we do not recognise; we log and return ``ignored`` rather than guess a
    tier. Only a recognised event type + a recognised plan code moves entitlement.
  * TERMINATION -> free. A terminated subscription drops the tenant to the free
    rung (loss of the paid plan == loss of paid entitlement).
  * A well-formed but unactionable event (unknown tenant, unknown code, unhandled
    type) returns HTTP 200 with a status so Lago does not retry a benign event
    forever; a genuine server error surfaces as 5xx so Lago DOES retry.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import threading
import time
import uuid
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, HTTPException, Request, status
from jose import jwt as jose_jwt
from jose.exceptions import JWTError
from sqlalchemy import text

from contact_ops.billing.catalog import DEFAULT_TIER, tier_for_lago_plan_code
from contact_ops.billing.plan_admin import PlanTierError, set_tenant_plan_tier
from contact_ops.core.config import get_settings
from contact_ops.core.database import async_session_maker

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Webhooks"])

# Replay window: a Lago token's iat (or exp) must be within this many seconds
# of the server clock, allowing up to 2 minutes of future skew. Tokens outside
# this window are refused, bounding the useful lifetime of a captured token.
_LAGO_REPLAY_WINDOW_SECONDS = 10 * 60
_LAGO_FUTURE_SKEW_SECONDS = 2 * 60

# Lago event types that create/refresh an active paid subscription. Lago has used
# both ``subscription.started`` and ``subscription.created`` across versions; we
# accept both so a version bump does not silently stop granting entitlement.
_ACTIVATION_EVENTS = frozenset({"subscription.created", "subscription.started"})
_TERMINATION_EVENTS = frozenset({"subscription.terminated"})

# Lago signs its webhooks with RS256 (RSA private key). Pin RS256 ONLY — never
# accept ``none`` or an HMAC alg against a public key (JWT alg-confusion surface).
_LAGO_JWT_ALGORITHMS = ["RS256"]
# How long a fetched Lago public key is trusted before a re-fetch. Lago's
# webhook keypair is long-lived; an hour bounds staleness after a rotation.
_LAGO_PUBLIC_KEY_TTL_SECONDS = 60 * 60


def _provided_signature(request: Request) -> str | None:
    """Extract the presented ``X-Lago-Signature`` (or bearer) value.

    For the JWT path this is Lago's RS256 token; for the static-secret path it is
    the injected shared secret. Prefers ``X-Lago-Signature``; falls back to a
    bearer token in ``Authorization``. Returns None when neither is present.
    """
    sig = request.headers.get("X-Lago-Signature")
    if sig:
        return sig
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _authenticate_static(request: Request, configured_secret: str) -> None:
    """Constant-time shared-secret check (opt-in proxy path). Raises 401.

    ``configured_secret`` is guaranteed non-empty by the caller.
    """
    provided = _provided_signature(request)
    if not provided or not hmac.compare_digest(provided, configured_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        )


def _normalize_pem(raw: str) -> str | None:
    """Normalise a public key blob to a PEM string, or None if unusable.

    Accepts a raw PEM (already contains a ``-----BEGIN`` marker) or the
    base64-encoded PEM that Lago's ``/webhooks/public_key`` endpoint returns.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    if "-----BEGIN" in raw:
        return raw
    try:
        decoded = base64.b64decode(raw, validate=True).decode("utf-8")
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return decoded if "-----BEGIN" in decoded else None


class _LagoPublicKeyCache:
    """Thread-safe, TTL'd cache of Lago's webhook public key PEM.

    Resolution order per :func:`get`: an explicitly-configured PEM
    (``LAGO_WEBHOOK_PUBLIC_KEY``) wins and is never fetched; otherwise the key is
    fetched from ``{LAGO_API_URL}/webhooks/public_key`` and cached for
    :data:`_LAGO_PUBLIC_KEY_TTL_SECONDS`. On a transient fetch failure the last
    good key is kept rather than blanking the cache (avoids rejecting genuine
    deliveries during a brief Lago outage).
    """

    def __init__(self) -> None:
        self._pem: str | None = None
        self._source: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def get(self, settings: Any) -> str | None:
        # Configured PEM short-circuits — no network, no cache staleness.
        configured = _normalize_pem(getattr(settings, "LAGO_WEBHOOK_PUBLIC_KEY", "") or "")
        if configured:
            return configured

        api_url = (getattr(settings, "LAGO_API_URL", "") or "").strip()
        if not api_url:
            return None

        with self._lock:
            now = time.time()
            if self._pem and self._source == api_url and now < self._expires_at:
                return self._pem
            fetched = _fetch_lago_public_key(api_url)
            if fetched is None:
                # Keep the prior key (if any and still same source) through a
                # transient failure; otherwise there is nothing to serve.
                if self._pem and self._source == api_url:
                    return self._pem
                return None
            self._pem = fetched
            self._source = api_url
            self._expires_at = now + _LAGO_PUBLIC_KEY_TTL_SECONDS
            return self._pem

    def reset(self) -> None:
        with self._lock:
            self._pem = None
            self._source = None
            self._expires_at = 0.0


_public_key_cache = _LagoPublicKeyCache()


def _fetch_lago_public_key(api_url: str) -> str | None:
    """Fetch + normalise Lago's webhook public key PEM, or None on failure."""
    url = f"{api_url.rstrip('/')}/webhooks/public_key"
    try:
        with httpx.Client(timeout=10) as client:
            response = client.get(url)
            response.raise_for_status()
            pem = _normalize_pem(response.text)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("lago_public_key_fetch_failed", url=url, error=str(exc))
        return None
    if pem is None:
        logger.warning("lago_public_key_unparseable", url=url)
    return pem


async def _authenticate_jwt(
    request: Request, public_key_pem: str
) -> dict[str, Any]:
    """Verify the ``X-Lago-Signature`` RS256 JWT against Lago's public key.

    Fails closed (401) on a missing token or any signature/decode error. Only
    RS256 is accepted; ``none`` and HMAC algs are rejected before decode.

    The token's ``data`` claim must equal the raw request body (decoded as
    UTF-8). Lago signs the exact bytes it sends, so a captured token cannot be
    attached to a different body: the RSA signature proves authenticity of the
    *token*, and the ``data`` binding proves the *body* is the one that token
    was minted for. Without this check a single captured genuine token would
    validate against any body, letting an attacker set any tenant's plan tier.

    The token must carry an ``iat`` or ``exp`` claim within the replay window
    (10 minutes past, 2 minutes future skew). Tokens without either claim are
    refused. This bounds the useful lifetime of a captured token.

    Returns the decoded payload on success.
    """
    token = _provided_signature(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing webhook signature",
        )
    try:
        header = jose_jwt.get_unverified_header(token)
    except JWTError as exc:
        logger.warning("lago_webhook_bad_jwt_header", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        ) from exc
    if header.get("alg") not in _LAGO_JWT_ALGORITHMS:
        logger.warning("lago_webhook_alg_rejected", alg=header.get("alg"))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        )
    try:
        # Signature verification; the decoded payload is checked against the
        # raw body below. ``data`` is required (Lago always sends it); ``exp``
        # is verified when present. Audience is not asserted by Lago.
        payload = jose_jwt.decode(
            token,
            public_key_pem,
            algorithms=_LAGO_JWT_ALGORITHMS,
            options={"verify_aud": False},
        )
    except JWTError as exc:
        logger.warning("lago_webhook_signature_invalid", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        ) from exc

    # Replay window: require iat or exp within the allowed window.
    iat = payload.get("iat")
    exp = payload.get("exp")
    now = time.time()
    if iat is not None:
        try:
            iat = float(iat)
        except (TypeError, ValueError) as exc:
            logger.warning("lago_webhook_iat_not_numeric", iat=iat)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid webhook signature",
            ) from exc
        if now - iat > _LAGO_REPLAY_WINDOW_SECONDS or iat - now > _LAGO_FUTURE_SKEW_SECONDS:
            logger.warning("lago_webhook_iat_outside_window", iat=iat, now=now)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid webhook signature",
            )
    elif exp is not None:
        try:
            exp = float(exp)
        except (TypeError, ValueError) as exc:
            logger.warning("lago_webhook_exp_not_numeric", exp=exp)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid webhook signature",
            ) from exc
        if exp - now > _LAGO_REPLAY_WINDOW_SECONDS + _LAGO_FUTURE_SKEW_SECONDS or now - exp > _LAGO_REPLAY_WINDOW_SECONDS:
            logger.warning("lago_webhook_exp_outside_window", exp=exp, now=now)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid webhook signature",
            )
    else:
        logger.warning("lago_webhook_no_iat_or_exp")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        )

    data_claim = payload.get("data")
    if not isinstance(data_claim, str) or not data_claim:
        logger.warning("lago_webhook_missing_data_claim")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        )

    raw = await request.body()
    try:
        raw_text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raw_text = None
    if raw_text != data_claim:
        logger.warning("lago_webhook_body_mismatch")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook signature",
        )

    return payload


async def _authenticate(
    request: Request, settings: Any
) -> dict[str, Any] | None:
    """Authenticate an inbound Lago webhook. Raises 503/401 on failure.

    Default: verify the per-payload RS256 JWT against Lago's public key
    (configured PEM or the fetched ``/webhooks/public_key`` endpoint); 503 when no
    key can be obtained (endpoint disabled). Opt-in: when
    ``LAGO_WEBHOOK_STATIC_SECRET`` is set, constant-time-compare that shared
    secret instead (proxy-injected deployments).

    Returns the decoded JWT payload (JWT path) or None (static-secret path).
    """
    static_secret = (getattr(settings, "LAGO_WEBHOOK_STATIC_SECRET", "") or "").strip()
    if static_secret:
        _authenticate_static(request, static_secret)
        return None

    public_key_pem = _public_key_cache.get(settings)
    if not public_key_pem:
        logger.warning("lago_webhook_not_configured")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="lago webhook not configured",
        )
    return await _authenticate_jwt(request, public_key_pem)


def _lago_event_key(body: dict[str, Any], raw_body: bytes) -> str:
    """Derive a 64-char dedup key for a Lago event.

    Prefers the Lago event id (``body["id"]``) when present; falls back to the
    SHA-256 hex digest of the raw request body. Both produce a 64-char string.
    """
    event_id = body.get("id")
    if isinstance(event_id, str) and event_id:
        return hashlib.sha256(event_id.encode("utf-8")).hexdigest()
    return hashlib.sha256(raw_body).hexdigest()


# A dedupe key older than this is treated as new (CNT57-R2-4): Lago's retry
# window is bounded, so a key seen more than 24h ago is safe to re-process if
# it somehow reappears (e.g. after a restore). This also bounds table growth.
_LAGO_DEDUPE_TTL_SECONDS = 24 * 60 * 60
# Prune rows older than this on every write to keep the table bounded.
_LAGO_DEDUPE_PRUNE_SECONDS = 7 * 24 * 60 * 60


async def _claim_lago_event(session: Any, event_key: str) -> bool:
    """Attempt to claim a Lago event key. Returns True if first-seen.

    CNT57-R2-4: a key whose existing row is older than 24h is treated as new
    (the ON CONFLICT UPDATE refreshes first_seen). Rows older than 7 days are
    pruned on every write to bound table growth.

    Uses INSERT ... ON CONFLICT DO UPDATE; the row is inserted if the key is
    new, or its first_seen is refreshed if the existing row is stale. A fresh
    duplicate (row present, < 24h old) returns False.
    """
    result = await session.execute(
        text(
            "INSERT INTO lago_webhook_events (event_key, first_seen) "
            "VALUES (:k, now()) "
            "ON CONFLICT (event_key) DO UPDATE "
            "SET first_seen = now() "
            "WHERE lago_webhook_events.first_seen < now() - make_interval(secs => :ttl) "
            "RETURNING event_key"
        ),
        {"k": event_key, "ttl": _LAGO_DEDUPE_TTL_SECONDS},
    )
    inserted = result.rowcount > 0  # type: ignore[union-attr]
    # Opportunistic prune: remove rows older than 7 days (CNT57-R2-4).
    await session.execute(
        text(
            "DELETE FROM lago_webhook_events "
            "WHERE first_seen < now() - make_interval(secs => :prune)"
        ),
        {"prune": _LAGO_DEDUPE_PRUNE_SECONDS},
    )
    return inserted


async def _write_plan_tier_in_session(
    session: Any,
    *,
    tenant_id: uuid.UUID,
    new_tier: str,
    settings: Any,
    webhook_type: str,
    plan_code: str | None,
) -> bool:
    """Write the plan tier change inside the caller's open session.

    CNT57-R2-1: this runs in the SAME transaction as the dedupe claim so the
    claim and the entitlement change commit atomically. If the tier write fails
    the transaction rolls back, including the claim, so the event is not marked
    as seen and the next delivery is not lost.

    Returns True when the claim should be kept (actionable change written, or
    unknown tenant which is a benign no-op that should not be retried), False
    when the claim should be rolled back (the change failed and the event
    should be retried on the next delivery).
    """
    try:
        await set_tenant_plan_tier(
            tenant_id=tenant_id,
            new_tier=new_tier,
            settings=settings,
            actor="lago_webhook",
            reason=f"lago {webhook_type} plan_code={plan_code}",
            source="lago_webhook",
            session=session,
        )
        return True
    except PlanTierError as exc:
        msg = str(exc)
        if "not found" in msg:
            # Unknown tenant: benign no-op. Keep the claim so Lago does not
            # retry an event we cannot act on.
            logger.warning(
                "lago_webhook_unknown_tenant",
                webhook_type=webhook_type,
                tenant_id=str(tenant_id),
            )
            return True
        logger.error("lago_webhook_write_unavailable", error=msg)
        raise


def _resolve_tier(webhook_type: str, plan_code: str | None) -> str | None:
    """Map a Lago event + plan code to a target tier, or None if unactionable.

    Activation events resolve the plan code through the catalog reverse map
    (unknown code -> None -> caller ignores). Termination always resolves to the
    free rung. Any other event type is unhandled -> None.
    """
    if webhook_type in _TERMINATION_EVENTS:
        return DEFAULT_TIER
    if webhook_type in _ACTIVATION_EVENTS:
        return tier_for_lago_plan_code(plan_code or "")
    return None


@router.post("/api/webhooks/lago")
async def lago_webhook(request: Request) -> dict[str, Any]:
    settings = get_settings()

    # Fail closed: no verifiable signature (no public key AND no static secret)
    # => the endpoint is disabled, never open.
    jwt_payload = await _authenticate(request, settings)

    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001 — malformed body is a 400, not a 500
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid JSON body",
        ) from exc
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="webhook body must be a JSON object",
        )

    # Resolve the action before touching the DB: if the event is unactionable
    # (unknown type, unknown plan code, malformed customer id) we ack as a no-op
    # WITHOUT writing a dedupe row, so a later well-formed delivery of the same
    # event is not blocked by a stale claim.
    webhook_type = str(body.get("webhook_type") or "")
    subscription = body.get("subscription")
    if not isinstance(subscription, dict):
        # Well-formed but not a subscription event we handle — ack so Lago does
        # not retry a benign delivery.
        logger.info("lago_webhook_no_subscription", webhook_type=webhook_type)
        return {"status": "ignored", "reason": "no subscription object"}

    external_customer_id = subscription.get("external_customer_id")
    plan_code = subscription.get("plan_code")
    target_tier = _resolve_tier(webhook_type, plan_code)
    if target_tier is None:
        logger.info(
            "lago_webhook_unactionable",
            webhook_type=webhook_type,
            plan_code=plan_code,
        )
        return {
            "status": "ignored",
            "reason": "unhandled event type or unknown plan code",
        }

    # external_customer_id is the tenant uuid (ensure_customer sets Lago's
    # external_id = str(tenant_id)). A malformed / missing id is unactionable.
    try:
        tenant_id = uuid.UUID(str(external_customer_id))
    except (ValueError, TypeError, AttributeError):
        logger.warning(
            "lago_webhook_bad_customer_id",
            webhook_type=webhook_type,
            external_customer_id=external_customer_id,
        )
        return {"status": "ignored", "reason": "missing/invalid external_customer_id"}

    # Dedupe + tier write in ONE transaction (CNT57-R2-1): the claim and the
    # entitlement change commit atomically, so a failure in the tier write
    # rolls back the claim and the next delivery is not lost. A duplicate
    # delivery (claim already present) is acked as a no-op so Lago does not
    # retry. If the DB is unavailable we fail CLOSED (503) so Lago retries
    # rather than skipping the dedup guard (CNT57-R2-2).
    raw_body = await request.body()
    event_key = _lago_event_key(body, raw_body)

    try:
        async with async_session_maker() as session:
            first_seen = await _claim_lago_event(session, event_key)
            if first_seen:
                # Same transaction: the entitlement change and the claim commit
                # together. A tier-write failure rolls the claim back so the
                # event is not marked as seen (no lost update).
                keep_claim = await _write_plan_tier_in_session(
                    session,
                    tenant_id=tenant_id,
                    new_tier=target_tier,
                    settings=settings,
                    webhook_type=webhook_type,
                    plan_code=plan_code,
                )
                if keep_claim:
                    await session.commit()
                else:
                    await session.rollback()
            else:
                await session.rollback()
    except Exception:
        logger.warning("lago_webhook_dedupe_db_unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="lago webhook dedupe unavailable, please retry",
        )

    if not first_seen:
        logger.info("lago_webhook_duplicate", event_key=event_key)
        return {"status": "duplicate", "reason": "event already processed"}

    return {
        "status": "applied",
        "tenant_id": str(tenant_id),
        "event_key": event_key,
    }
