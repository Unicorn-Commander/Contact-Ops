"""Ops-Center app provisioning (contract D): the control plane's receiver.

Ops-Center creates an organization's tenant and removes its members through
``/api/v1/provisioning/workspaces...``. Every call carries an HS256 service
token Ops-Center signs with the per-app secret (Ops-Center's
``PROVISIONING_CONTACT_OPS_JWT_SECRET``, held here as
``PROVISIONING_JWT_SECRET``): ``iss`` "ops-center", ``aud`` "contact-ops",
``iat``, ``exp`` 60 seconds later and a unique ``jti``.

One guard, :func:`require_control_plane`, runs before anything else on every
route here, in this order:

  * ``PROVISIONING_ENABLED`` off: 404, the answer an unknown path gets, so the
    surface does not exist while dormant;
  * secret unset or under 32 bytes: 503 (misconfigured, retryable);
  * the bearer must verify as HS256 with that secret, that issuer and that
    audience, unexpired, with ``iat`` and a ``jti``, and a lifetime no longer
    than :data:`MAX_TOKEN_LIFETIME_SECONDS`: else 401;
  * the ``jti`` is stored until the token stops being accepted
    (``provisioning_jti``, migration 0058) and a second use is 401. A store
    failure is 503, never a pass.

Only this token is accepted here: the JWT middleware skips the prefix
(``SKIP_PREFIXES``), so no person token, PAT or Brigade token reaches these
routes, and an RS256 Keycloak token fails the HS256-only check. The general
middleware accepts only the realm's algorithms, so the service token is never a
person credential anywhere else. Routes parse their bodies only after the
guard passed, so an unauthenticated caller learns nothing from validation.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import text

from contact_ops.core.config import get_settings
from contact_ops.core.database import async_session_maker

logger = structlog.get_logger(__name__)

PREFIX = "/api/v1/provisioning"
ISSUER = "ops-center"
AUDIENCE = "contact-ops"
MIN_SECRET_BYTES = 32
# Ops-Center mints 60-second tokens; anything much longer is not one of them.
MAX_TOKEN_LIFETIME_SECONDS = 300
# Clock skew allowed between Ops-Center and this host, both ways.
LEEWAY_SECONDS = 30

router = APIRouter(prefix=PREFIX, tags=["Provisioning"])


@dataclass(frozen=True)
class ControlPlaneCaller:
    """The verified provisioning token: its ``jti`` and when it was issued."""

    jti: str
    issued_at: datetime


_short_secret_logged = False
_log_lock = threading.Lock()


def _warn_short_secret() -> None:
    """Log the misconfiguration once per process; never the secret or its length."""
    global _short_secret_logged
    with _log_lock:
        if _short_secret_logged:
            return
        _short_secret_logged = True
    logger.error(
        "provisioning_secret_unusable",
        note="PROVISIONING_JWT_SECRET is unset or shorter than 32 bytes; "
        "every provisioning call answers 503 until it is set.",
    )


def _unauthorized(reason: str) -> HTTPException:
    logger.warning("provisioning_token_refused", reason=reason)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid service token",
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
    )


def _int_claim(claims: dict[str, object], name: str) -> int | None:
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


async def _remember_jti(jti: str, expires_at: datetime) -> bool:
    """Store ``jti`` until ``expires_at``; False when it was already stored.

    Prunes rows past their expiry in the same transaction: such a token is
    refused by its ``exp`` anyway, so its nonce no longer needs keeping.
    """
    async with async_session_maker() as session:
        try:
            await session.execute(text("DELETE FROM provisioning_jti WHERE expires_at < now()"))
            stored = (
                await session.execute(
                    text(
                        "INSERT INTO provisioning_jti (jti, expires_at) "
                        "VALUES (:jti, :exp) ON CONFLICT (jti) DO NOTHING RETURNING jti"
                    ),
                    {"jti": jti, "exp": expires_at},
                )
            ).first()
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    return stored is not None


async def require_control_plane(request: Request) -> ControlPlaneCaller:
    """The guard for every provisioning route (see the module docstring)."""
    settings = get_settings()
    if not settings.PROVISIONING_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    secret = settings.PROVISIONING_JWT_SECRET
    if len(secret.encode("utf-8")) < MIN_SECRET_BYTES:
        _warn_short_secret()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="provisioning not configured",
        )

    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not token:
        raise _unauthorized("missing bearer token")

    from jose import jwt
    from jose.exceptions import JWTError

    try:
        if jwt.get_unverified_header(token).get("alg") != "HS256":
            raise _unauthorized("algorithm not allowed")
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={
                "verify_signature": True,
                "verify_aud": True,
                "verify_iss": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "require_aud": True,
                "require_iss": True,
                "require_exp": True,
                "require_iat": True,
                "require_jti": True,
                "leeway": LEEWAY_SECONDS,
            },
        )
    except JWTError as exc:
        raise _unauthorized("verification failed") from exc

    iat = _int_claim(claims, "iat")
    exp = _int_claim(claims, "exp")
    jti = claims.get("jti")
    if iat is None or exp is None:
        raise _unauthorized("iat or exp not a number")
    if not isinstance(jti, str) or not 0 < len(jti) <= 255:
        raise _unauthorized("jti missing")
    if exp - iat > MAX_TOKEN_LIFETIME_SECONDS:
        raise _unauthorized("lifetime too long")

    issued_at = datetime.fromtimestamp(iat, tz=UTC)
    # Held for as long as the token could still pass the exp check above.
    held_until = datetime.fromtimestamp(exp + LEEWAY_SECONDS, tz=UTC)
    try:
        fresh = await _remember_jti(jti, held_until)
    except Exception as exc:  # noqa: BLE001 (a store failure never passes)
        logger.warning("provisioning_jti_store_failed", error_type=type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="provisioning temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from exc
    if not fresh:
        raise _unauthorized("jti replayed")
    return ControlPlaneCaller(jti=jti, issued_at=issued_at)
