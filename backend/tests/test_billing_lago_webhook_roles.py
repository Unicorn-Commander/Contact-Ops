"""CNT57-R5-1: the Lago webhook writes plan tiers through the ADMIN engine.

These tests run the real webhook handler against the real test database with
the RUNTIME session factory forced onto the non-bypass ``contact_ops_app`` role
(NOBYPASSRLS, no ``app.tenant_id`` GUC), which is what production runs as. They
do NOT inject the BYPASSRLS ``db_session``: the handler opens its own
connections, so the tenant row and the effects are really committed and
cleaned up afterwards.

Before the fix the dedupe claim and the tier write ran in the runtime session.
Under the app role the ``tenants`` row is invisible, so the write reported
"tenant not found", the claim was kept, the response said "applied" and the
plan tier never changed: a lost entitlement that looked like success.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_SECRET = "role-test-secret"  # noqa: S105 - obvious test fixture value


class _Request:
    """Minimal stand-in for a Starlette Request (headers + json() + body())."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.headers = {"X-Lago-Signature": _SECRET}
        self._raw = json.dumps(body).encode("utf-8")

    async def json(self) -> Any:
        return json.loads(self._raw)

    async def body(self) -> bytes:
        return self._raw


def _settings(admin_dsn: str) -> Any:
    class _S:
        LAGO_WEBHOOK_STATIC_SECRET = _SECRET
        LAGO_WEBHOOK_PUBLIC_KEY = ""
        LAGO_API_URL = ""
        MIGRATION_DATABASE_URL = admin_dsn

    return _S()


def _event(event_id: str, tenant_id: uuid.UUID | str) -> dict[str, Any]:
    return {
        "id": event_id,
        "webhook_type": "subscription.created",
        "subscription": {
            "external_customer_id": str(tenant_id),
            "plan_code": "professional",
        },
    }


def _key(body: dict[str, Any]) -> str:
    from contact_ops.api.webhooks import _lago_event_key

    return _lago_event_key(body, json.dumps(body).encode("utf-8"))


@pytest_asyncio.fixture
async def app_role_maker(
    postgres_container: str,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """A session factory whose every connection runs as ``contact_ops_app``."""
    engine = create_async_engine(postgres_container, poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _as_app_role(dbapi_conn: Any, _record: Any) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("SET ROLE contact_ops_app")
        cur.close()

    try:
        yield async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def committed_tenant(db_engine: Any) -> AsyncGenerator[dict[str, Any], None]:
    """A really-committed free tenant plus a list of dedupe keys to clean up."""
    tid = uuid.uuid4()
    slug = f"lago-role-{tid.hex[:12]}"
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO tenants (id, slug, kind, display_name, owner_user_id, "
                "hipaa_mode, qdrant_namespace, garage_bucket_prefix, plan_tier) "
                "VALUES (:id, :slug, 'brand', 'Lago Role Tenant', :id, false, "
                ":slug, :slug, 'free')"
            ),
            {"id": tid, "slug": slug},
        )
    state: dict[str, Any] = {"tenant_id": tid, "keys": []}
    try:
        yield state
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM lago_webhook_events WHERE event_key = ANY(:k)"),
                {"k": state["keys"]},
            )
            await conn.execute(
                text("DELETE FROM action_event WHERE tenant_id = :t"), {"t": tid}
            )
            await conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tid})


async def _tier(db_engine: Any, tenant_id: uuid.UUID) -> str | None:
    async with db_engine.connect() as conn:
        return await conn.scalar(
            text("SELECT plan_tier FROM tenants WHERE id = :t"), {"t": tenant_id}
        )


async def _tier_events(db_engine: Any, tenant_id: uuid.UUID) -> int:
    async with db_engine.connect() as conn:
        return int(
            await conn.scalar(
                text(
                    "SELECT count(*) FROM action_event WHERE tenant_id = :t "
                    "AND event_type = 'tenant.plan_tier_change'"
                ),
                {"t": tenant_id},
            )
            or 0
        )


async def _claims(db_engine: Any, key: str) -> int:
    async with db_engine.connect() as conn:
        return int(
            await conn.scalar(
                text("SELECT count(*) FROM lago_webhook_events WHERE event_key = :k"),
                {"k": key},
            )
            or 0
        )


def _force_runtime_role(monkeypatch: pytest.MonkeyPatch, maker: Any) -> None:
    """Point every runtime session factory the handler could reach at the app role."""
    import contact_ops.api.webhooks as wh
    import contact_ops.core.database as db

    monkeypatch.setattr(db, "async_session_maker", maker)
    monkeypatch.setattr(wh, "async_session_maker", maker, raising=False)


@pytest.mark.asyncio
async def test_runtime_app_role_cannot_see_the_tenant_row(
    app_role_maker: Any, committed_tenant: dict[str, Any], db_engine: Any
) -> None:
    """Why the admin engine is required: under the app role the write cannot land."""
    from contact_ops.billing.plan_admin import PlanTierError, set_tenant_plan_tier

    tid = committed_tenant["tenant_id"]
    async with app_role_maker() as session:
        with pytest.raises(PlanTierError, match="not found"):
            await set_tenant_plan_tier(
                tenant_id=tid,
                new_tier="pro",
                settings=_settings(""),  # type: ignore[arg-type]
                actor="lago_webhook",
                reason="role probe",
                source="lago_webhook",
                session=session,
            )
        await session.rollback()
    assert await _tier(db_engine, tid) == "free"


@pytest.mark.asyncio
async def test_webhook_changes_tier_with_non_bypass_runtime_role(
    monkeypatch: pytest.MonkeyPatch,
    app_role_maker: Any,
    committed_tenant: dict[str, Any],
    db_engine: Any,
    postgres_container: str,
) -> None:
    """The tier really changes, is audited once, and a redelivery is a no-op."""
    import contact_ops.api.webhooks as wh

    _force_runtime_role(monkeypatch, app_role_maker)
    monkeypatch.setattr(wh, "get_settings", lambda: _settings(postgres_container))

    tid = committed_tenant["tenant_id"]
    body = _event(f"evt_role_{uuid.uuid4().hex}", tid)
    committed_tenant["keys"].append(_key(body))

    resp = await wh.lago_webhook(_Request(body))  # type: ignore[arg-type]
    assert resp["status"] == "applied"
    assert (resp["before"], resp["after"]) == ("free", "pro")
    assert await _tier(db_engine, tid) == "pro"
    assert await _tier_events(db_engine, tid) == 1
    assert await _claims(db_engine, _key(body)) == 1
    async with db_engine.connect() as conn:
        audited = await conn.scalar(
            text(
                "SELECT event_id::text FROM action_event WHERE tenant_id = :t "
                "AND event_type = 'tenant.plan_tier_change'"
            ),
            {"t": tid},
        )
    assert resp["event_id"] == audited

    again = await wh.lago_webhook(_Request(body))  # type: ignore[arg-type]
    assert again["status"] == "duplicate"
    assert await _tier(db_engine, tid) == "pro"
    assert await _tier_events(db_engine, tid) == 1

    # A distinct event for the tier the tenant already holds: a real "noop".
    same = _event(f"evt_role_{uuid.uuid4().hex}", tid)
    committed_tenant["keys"].append(_key(same))
    noop = await wh.lago_webhook(_Request(same))  # type: ignore[arg-type]
    assert noop["status"] == "noop"
    assert (noop["before"], noop["after"], noop["event_id"]) == ("pro", "pro", None)
    assert await _tier_events(db_engine, tid) == 1


@pytest.mark.asyncio
async def test_webhook_unknown_tenant_is_ignored_and_keeps_no_claim(
    monkeypatch: pytest.MonkeyPatch,
    app_role_maker: Any,
    committed_tenant: dict[str, Any],
    db_engine: Any,
    postgres_container: str,
) -> None:
    """Unknown tenant: "ignored", no tier event, and NO claim kept (intended).

    Like every other unactionable delivery, an unknown tenant writes no dedupe
    row: nothing was applied, so there is nothing to protect from a replay, and
    a resend after the tenant exists (for example after a restore) still lands.
    """
    import contact_ops.api.webhooks as wh

    _force_runtime_role(monkeypatch, app_role_maker)
    monkeypatch.setattr(wh, "get_settings", lambda: _settings(postgres_container))

    ghost = uuid.uuid4()
    body = _event(f"evt_ghost_{uuid.uuid4().hex}", ghost)
    committed_tenant["keys"].append(_key(body))

    resp = await wh.lago_webhook(_Request(body))  # type: ignore[arg-type]
    assert resp["status"] == "ignored"
    assert resp["reason"] == "unknown tenant"
    assert await _claims(db_engine, _key(body)) == 0
    assert await _tier_events(db_engine, ghost) == 0


@pytest.mark.asyncio
async def test_prune_failure_after_commit_keeps_the_tier_write(
    monkeypatch: pytest.MonkeyPatch,
    app_role_maker: Any,
    committed_tenant: dict[str, Any],
    db_engine: Any,
    postgres_container: str,
) -> None:
    """CNT58-R6-1: a raising prune cannot roll back or fail a committed write."""
    import contact_ops.api.webhooks as wh

    _force_runtime_role(monkeypatch, app_role_maker)
    monkeypatch.setattr(wh, "get_settings", lambda: _settings(postgres_container))
    pruned: list[bool] = []

    async def _raising_prune(session: Any) -> int:
        # Do real work in the prune's transaction first, then fail, so the test
        # also proves the prune transaction is the one that rolls back.
        await session.execute(text("SELECT 1"))
        pruned.append(True)
        raise RuntimeError("fixture: statement timeout")

    monkeypatch.setattr(wh, "_prune_lago_events", _raising_prune)

    tid = committed_tenant["tenant_id"]
    body = _event(f"evt_prune_{uuid.uuid4().hex}", tid)
    committed_tenant["keys"].append(_key(body))

    resp = await wh.lago_webhook(_Request(body))  # type: ignore[arg-type]
    assert pruned == [True]
    assert resp["status"] == "applied"
    assert (resp["before"], resp["after"]) == ("free", "pro")
    assert await _tier(db_engine, tid) == "pro"
    assert await _tier_events(db_engine, tid) == 1
    assert await _claims(db_engine, _key(body)) == 1


@pytest.mark.asyncio
async def test_tier_write_failure_after_claim_keeps_no_claim_and_retries(
    monkeypatch: pytest.MonkeyPatch,
    app_role_maker: Any,
    committed_tenant: dict[str, Any],
    db_engine: Any,
    postgres_container: str,
) -> None:
    """CNT58-R6-2: a failed tier write is a 500 that rolls the claim back.

    The failure is forced AFTER the claim and AFTER the real tenant UPDATE and
    audit insert ran, so the test proves all three roll back together. A
    second delivery of the same event is then processed, not "duplicate".
    """
    from fastapi import HTTPException

    import contact_ops.api.webhooks as wh
    from contact_ops.billing.plan_admin import PlanTierError

    _force_runtime_role(monkeypatch, app_role_maker)
    monkeypatch.setattr(wh, "get_settings", lambda: _settings(postgres_container))

    real_write = wh.set_tenant_plan_tier
    seen: dict[str, Any] = {}

    async def _write_then_fail(**kwargs: Any) -> Any:
        session = kwargs["session"]
        seen["claims_in_txn"] = int(
            await session.scalar(
                text("SELECT count(*) FROM lago_webhook_events WHERE event_key = :k"),
                {"k": key},
            )
            or 0
        )
        change = await real_write(**kwargs)
        seen["tier_in_txn"] = await session.scalar(
            text("SELECT plan_tier FROM tenants WHERE id = :t"), {"t": tid}
        )
        assert change.changed
        raise PlanTierError("fixture: tenant update refused")

    tid = committed_tenant["tenant_id"]
    body = _event(f"evt_fail_{uuid.uuid4().hex}", tid)
    key = _key(body)
    committed_tenant["keys"].append(key)

    monkeypatch.setattr(wh, "set_tenant_plan_tier", _write_then_fail)
    with pytest.raises(HTTPException) as ei:
        await wh.lago_webhook(_Request(body))  # type: ignore[arg-type]
    assert ei.value.status_code == 500
    # Inside the failed transaction the claim and the tier change were real.
    assert seen == {"claims_in_txn": 1, "tier_in_txn": "pro"}
    # After it: nothing kept.
    assert await _claims(db_engine, key) == 0
    assert await _tier(db_engine, tid) == "free"
    assert await _tier_events(db_engine, tid) == 0

    monkeypatch.setattr(wh, "set_tenant_plan_tier", real_write)
    again = await wh.lago_webhook(_Request(body))  # type: ignore[arg-type]
    assert again["status"] == "applied"
    assert (again["before"], again["after"]) == ("free", "pro")
    assert await _tier(db_engine, tid) == "pro"
    assert await _tier_events(db_engine, tid) == 1
    assert await _claims(db_engine, key) == 1


def _lago_keypair() -> tuple[str, str]:
    """A throwaway RS256 keypair standing in for Lago's webhook signing key."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


class _LagoJwtRequest(_Request):
    """A delivery signed EXACTLY as lago-api signs it: data + iss, RS256.

    lago-api ``app/models/webhook.rb``:
    ``JWT.encode({data: payload.to_json, iss: LAGO_API_URL}, key, "RS256")``,
    so the token holds no iat, exp, nbf or jti.
    """

    def __init__(
        self, body: dict[str, Any], private_pem: str, unique_key: str | None = None
    ) -> None:
        from jose import jwt as jose_jwt

        super().__init__(body)
        token = jose_jwt.encode(
            {"data": self._raw.decode("utf-8"), "iss": "http://lago.example.com"},
            private_pem,
            algorithm="RS256",
        )
        self.headers = {"X-Lago-Signature": token}
        if unique_key is not None:
            self.headers["X-Lago-Unique-Key"] = unique_key


@pytest.mark.asyncio
async def test_lago_shaped_jwt_applies_once_and_replay_is_duplicate(
    monkeypatch: pytest.MonkeyPatch,
    app_role_maker: Any,
    committed_tenant: dict[str, Any],
    db_engine: Any,
    postgres_container: str,
) -> None:
    """CNT58-R7-1, real PG: a Lago-shaped token (no time claims) on the default
    JWT path is applied once; its replay, even with a fresh unsigned
    X-Lago-Unique-Key, is a 200 "duplicate" with no second tier event."""
    import hashlib

    import contact_ops.api.webhooks as wh

    private_pem, public_pem = _lago_keypair()

    class _JwtSettings:
        LAGO_WEBHOOK_STATIC_SECRET = ""
        LAGO_WEBHOOK_PUBLIC_KEY = public_pem
        LAGO_API_URL = ""
        MIGRATION_DATABASE_URL = postgres_container

    _force_runtime_role(monkeypatch, app_role_maker)
    monkeypatch.setattr(wh, "get_settings", lambda: _JwtSettings())

    tid = committed_tenant["tenant_id"]
    # Lago bodies carry no top-level id: the key is the signed body's sha256.
    body = _event("", tid)
    del body["id"]
    body_key = _key(body)
    header_key = hashlib.sha256(b"x-lago-unique-key:wh-r7-0001").hexdigest()
    fresh_key = hashlib.sha256(b"x-lago-unique-key:wh-r7-fresh").hexdigest()
    committed_tenant["keys"].extend([body_key, header_key, fresh_key])

    resp = await wh.lago_webhook(
        _LagoJwtRequest(body, private_pem, "wh-r7-0001")  # type: ignore[arg-type]
    )
    assert resp["status"] == "applied"
    assert (resp["before"], resp["after"]) == ("free", "pro")
    assert resp["event_key"] == body_key
    assert await _tier(db_engine, tid) == "pro"
    assert await _tier_events(db_engine, tid) == 1
    assert await _claims(db_engine, body_key) == 1
    assert await _claims(db_engine, header_key) == 1

    for unique_key in ("wh-r7-0001", "wh-r7-fresh", None):
        again = await wh.lago_webhook(
            _LagoJwtRequest(body, private_pem, unique_key)  # type: ignore[arg-type]
        )
        assert again["status"] == "duplicate"
    assert await _tier_events(db_engine, tid) == 1
    # The duplicate rolled back: the attacker's fresh header left no claim.
    assert await _claims(db_engine, fresh_key) == 0
