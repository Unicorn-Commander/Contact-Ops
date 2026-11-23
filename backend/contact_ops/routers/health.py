"""
Health check endpoints for Contact-Ops API.

Provides endpoints for Kubernetes probes and monitoring:
- /health - Basic health check
- /health/ready - Readiness probe (checks all downstream dependencies)
- /health/live - Liveness probe
"""

from __future__ import annotations

import re
import time as _time
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, Request, Response, status

from contact_ops.core.config import get_settings
from contact_ops.core.database import engine
from contact_ops.mcp.rbac import get_role, get_scopes
from contact_ops.ops.rls_status import get_rls_status
from contact_ops.ops.schema_guard import get_schema_version

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/health", tags=["Health"])

_KEYCLOAK_CACHE: dict[str, Any] = {"data": None, "expires": 0.0}


@router.get(
    "",
    summary="Basic health check",
    response_model=dict[str, Any],
)
async def health_check() -> dict[str, Any]:
    """Basic health check — no dependency probes."""
    settings = get_settings()
    return {
        "status": "healthy",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get(
    "/ready",
    summary="Readiness probe",
    response_model=dict[str, Any],
)
async def readiness_check(response: Response) -> dict[str, Any]:
    """Readiness probe — checks all downstream dependencies.

    Returns 200 if ready, 503 if any check fails.
    """
    settings = get_settings()
    checks: dict[str, dict[str, Any]] = {}
    all_healthy = True

    # Database — use shared engine, not a fresh one per call.
    checks["database"] = await _check_postgres(engine)
    checks["schema"] = await _check_schema(engine)

    # Redis
    checks["redis"] = await _check_redis(settings.REDIS_URL)

    # Qdrant
    checks["qdrant"] = await _check_qdrant(settings.QDRANT_URL)

    # FalkorDB
    checks["falkordb"] = await _check_falkordb(settings.FALKORDB_URL)

    # Garage
    checks["garage"] = await _check_garage(
        settings.GARAGE_ENDPOINT, settings.GARAGE_ADMIN_ENDPOINT
    )

    # Keycloak
    if settings.KEYCLOAK_ISSUER:
        checks["keycloak"] = await _check_keycloak(settings.KEYCLOAK_ISSUER)

    for v in checks.values():
        if v.get("status") != "healthy":
            all_healthy = False

    if not all_healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": "ready" if all_healthy else "not_ready",
        "service": settings.APP_NAME,
        "checks": checks,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get(
    "/live",
    summary="Liveness probe",
    response_model=dict[str, Any],
)
async def liveness_check() -> dict[str, Any]:
    return {
        "status": "alive",
        "timestamp": datetime.now(UTC).isoformat(),
    }


@router.get(
    "/rls",
    summary="RLS boot self-test status",
    response_model=dict[str, Any],
)
async def rls_health_check(request: Request, response: Response) -> dict[str, Any]:
    """Report safe RLS status; reveal probe details only to admin debug callers."""
    result = get_rls_status()
    if result["status"] not in {"passed", "inert_privileged"}:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    claims = getattr(request.state, "jwt_claims", {})
    if (
        isinstance(claims, dict)
        and get_role(claims) == "ADMIN"
        and "admin:debug" in get_scopes(claims)
    ):
        return result
    return {
        "status": result.get("status", "not_run"),
        "reason": result.get("reason")
        or {
            "passed": "self_test_passed",
            "inert_privileged": "privileged_role_not_proven",
            "not_run": "self_test_not_run",
        }.get(result.get("status"), "self_test_failed"),
    }


# ---------------------------------------------------------------------------
# Per-service check helpers
# ---------------------------------------------------------------------------

# Matches the userinfo component of any URL/DSN: ``scheme://user:pass@``.
# Userinfo never legitimately appears in a health-check message, so it is
# always stripped before the text reaches a log line. The userinfo run is every
# character up to the authority terminator (``/``, ``?`` or ``#``); the
# credentials end at the LAST ``@`` in that run, so a password that itself
# contains ``@`` (or its ``%40`` form) is fully removed rather than leaving a
# tail in the userinfo position. The run deliberately allows the literal space
# and ``+`` that SQLAlchemy's ``URL.render_as_string(hide_password=False)``
# leaves unescaped in userinfo (it quotes with ``safe=" +"``).
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]*@")


def _redact_url_userinfo(message: str) -> str:
    """Strip ``user:password@`` userinfo from any URL/DSN embedded in *message*.

    Connection failures can echo back the DSN they were handed (Redis, Postgres,
    FalkorDB, ...). The userinfo half of those URLs can carry credentials, so it
    must never be logged. The host and port are kept for diagnosability. A
    password containing a raw ``/`` is a documented limitation (the ``/`` ends
    the authority match); SQLAlchemy percent-encodes it to ``%2F``, which is
    stripped.
    """
    return _URL_USERINFO_RE.sub(r"\1", message)


def _classify_reason(exc: BaseException) -> str:
    """Map an exception to a fixed, non-secret reason word.

    The readiness body must never carry exception text, so callers surface only
    one of these fixed tokens. Classification uses the exception type only, so
    a secret-bearing message can never influence the returned reason.
    """
    # In Python 3.11+ asyncio.TimeoutError and socket.timeout are aliases of the
    # builtin TimeoutError; library-specific timeout types (httpx, redis) are
    # caught by the class-name check below.
    if isinstance(exc, TimeoutError):
        return "timeout"
    name = type(exc).__name__.lower()
    if "timeout" in name or "timedout" in name:
        return "timeout"
    if "auth" in name:
        return "auth_failed"
    return "connect_failed"


def _unhealthy(exc: BaseException, latency_ms: float) -> dict[str, Any]:
    """Build an unhealthy check body carrying no exception text."""
    return {
        "status": "unhealthy",
        "reason": _classify_reason(exc),
        "latency_ms": latency_ms,
    }


def _log_check_failure(event: str, exc: BaseException) -> None:
    """Log a failed dependency check with the message redacted and class kept."""
    logger.error(
        event,
        error=_redact_url_userinfo(str(exc)),
        error_class=type(exc).__name__,
    )


async def _check_postgres(db_engine) -> dict[str, Any]:
    start = _time.monotonic()
    try:
        from sqlalchemy import text

        async with db_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        return {"status": "healthy", "latency_ms": latency_ms}
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("database_health_check_failed", exc)
        return _unhealthy(exc, latency_ms)


async def _check_schema(db_engine) -> dict[str, Any]:
    start = _time.monotonic()
    try:
        version = await get_schema_version(db_engine)
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        if version.matches:
            return {
                "status": "healthy",
                "expected": version.expected,
                "actual": version.actual,
                "latency_ms": latency_ms,
            }
        return {
            "status": "unhealthy",
            "reason": "revision_mismatch",
            "expected": version.expected,
            "actual": version.actual,
            "latency_ms": latency_ms,
        }
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("schema_health_check_failed", exc)
        return _unhealthy(exc, latency_ms)


async def _check_redis(redis_url: str) -> dict[str, Any]:
    start = _time.monotonic()
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(redis_url, socket_connect_timeout=3)
        await client.ping()
        await client.close()
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        return {"status": "healthy", "latency_ms": latency_ms}
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("redis_health_check_failed", exc)
        return _unhealthy(exc, latency_ms)


async def _check_qdrant(qdrant_url: str) -> dict[str, Any]:
    start = _time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{qdrant_url.rstrip('/')}/")
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        if resp.status_code == 200:
            return {"status": "healthy", "latency_ms": latency_ms}
        return {"status": "unhealthy", "reason": "bad_status", "latency_ms": latency_ms}
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("qdrant_health_check_failed", exc)
        return _unhealthy(exc, latency_ms)


async def _check_falkordb(falkordb_url: str) -> dict[str, Any]:
    """FalkorDB is Redis with the GRAPH module — PING is universal.

    Does NOT assume any specific db number.
    """
    start = _time.monotonic()
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(falkordb_url, socket_connect_timeout=3)
        await client.ping()
        await client.close()
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        return {"status": "healthy", "latency_ms": latency_ms}
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("falkordb_health_check_failed", exc)
        return _unhealthy(exc, latency_ms)


async def _check_garage(
    s3_endpoint: str, admin_endpoint: str
) -> dict[str, Any]:
    """Check Garage health via admin port /health first, fall back to S3 HEAD."""
    start = _time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{admin_endpoint.rstrip('/')}/health")
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        if resp.status_code == 200:
            return {"status": "healthy", "latency_ms": latency_ms}
    except Exception as exc:
        logger.debug(
            "garage_admin_health_failed_trying_s3",
            error=_redact_url_userinfo(str(exc)),
        )

    # Fallback: HEAD the S3 endpoint
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.head(f"{s3_endpoint.rstrip('/')}/")
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        if resp.status_code < 500:
            return {"status": "healthy", "latency_ms": latency_ms}
        return {"status": "unhealthy", "reason": "bad_status", "latency_ms": latency_ms}
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("garage_health_check_failed", exc)
        return _unhealthy(exc, latency_ms)


async def _check_keycloak(issuer_url: str) -> dict[str, Any]:
    """Fetch .well-known/openid-configuration. Cache for 60s."""
    global _KEYCLOAK_CACHE
    now = _time.time()
    if _KEYCLOAK_CACHE["data"] is not None and now < _KEYCLOAK_CACHE["expires"] - 5:
        return _KEYCLOAK_CACHE["data"]  # type: ignore[return-value]

    start = _time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(
                f"{issuer_url.rstrip('/')}/.well-known/openid-configuration"
            )
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        if resp.status_code == 200:
            result = {"status": "healthy", "latency_ms": latency_ms}
        else:
            result = {
                "status": "unhealthy",
                "reason": "bad_status",
                "latency_ms": latency_ms,
            }
    except Exception as exc:
        latency_ms = round((_time.monotonic() - start) * 1000, 1)
        _log_check_failure("keycloak_health_check_failed", exc)
        result = _unhealthy(exc, latency_ms)

    _KEYCLOAK_CACHE = {"data": result, "expires": now + 60}
    return result
