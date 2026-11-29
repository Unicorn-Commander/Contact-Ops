"""CNT-UP-1: the CardDAV PUT body cap must be enforced while streaming, not after.

The handler used to call ``await request.body()`` (which buffers the ENTIRE
payload) and only then compare against the 256 KiB cap, so a client could force
unbounded memory by streaming a huge PUT. It now reads ``request.stream()`` with
a running total and raises 413 the instant the cap is passed, reading at most
cap + one chunk.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import HTTPException

import contact_ops.main  # noqa: F401  (import-order + structlog parity)
from contact_ops.carddav import router as rd

_CHUNK = 64 * 1024  # 64 KiB
_ONE_MIB = 1024 * 1024


class _FakePrincipal:
    user_id = "u"
    tenant_id = uuid.uuid4()
    tenant_slug = "acme"


class _FakeRequest:
    def __init__(self, total_bytes: int, chunk: int) -> None:
        self.headers: dict[str, str] = {}
        self.bytes_read = 0
        self._total = total_bytes
        self._chunk = chunk

    async def stream(self) -> AsyncIterator[bytes]:
        remaining = self._total
        while remaining > 0:
            n = min(self._chunk, remaining)
            remaining -= n
            self.bytes_read += n
            yield b"x" * n


@pytest.mark.asyncio
async def test_put_vcard_caps_while_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_resolve(_request: Any) -> _FakePrincipal:
        return _FakePrincipal()

    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve)
    monkeypatch.setattr(rd, "_assert_principal_owns", lambda *a, **k: None)

    request = _FakeRequest(_ONE_MIB, _CHUNK)

    with pytest.raises(HTTPException) as exc:
        await rd.put_vcard("u", "acme", "uid.vcf", request)  # type: ignore[arg-type]

    assert exc.value.status_code == 413
    assert str(rd._MAX_VCARD_BYTES) in str(exc.value.detail)
    # At most cap + one chunk is ever read off the wire.
    assert request.bytes_read <= rd._MAX_VCARD_BYTES + _CHUNK


@pytest.mark.asyncio
async def test_put_vcard_under_cap_is_not_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A small body must NOT trip the cap (guards against an off-by-one that
    # rejects everything). We stop before the DB by raising a sentinel after the
    # cap check passes.
    async def _fake_resolve(_request: Any) -> _FakePrincipal:
        return _FakePrincipal()

    monkeypatch.setattr(rd, "resolve_principal", _fake_resolve)
    monkeypatch.setattr(rd, "_assert_principal_owns", lambda *a, **k: None)

    class _BoomError(Exception):
        pass

    @asynccontextmanager
    async def _boom_auth_session() -> AsyncIterator[Any]:
        raise _BoomError
        yield  # pragma: no cover

    monkeypatch.setattr(rd, "auth_session", _boom_auth_session)

    request = _FakeRequest(1024, _CHUNK)
    with pytest.raises(_BoomError):
        await rd.put_vcard("u", "acme", "uid.vcf", request)  # type: ignore[arg-type]
