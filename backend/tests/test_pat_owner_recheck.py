"""CNT59-R2-1: a PAT is re-checked against its owner's CURRENT membership.

``_validate_pat`` used to replay the mint-time scopes with a hard-coded STAFF
role, so a PAT minted by an admin kept admin scopes after the owner was
demoted, and kept working after the owner left the tenant (unless the
membership gate flag happened to be on). These tests drive ``_validate_pat``
with a fake session (no DB, no network) and a stubbed owner-role read.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from contact_ops.core.config import get_settings
from contact_ops.mcp.rbac import get_role, get_scopes
from contact_ops.middleware import jwt_validation
from contact_ops.middleware.jwt_validation import (
    JWTValidationMiddleware,
    _pat_effective_role,
    _pat_owner_scope_ceiling,
)

PAT_ID = uuid.UUID("00000000-0000-4000-8000-00000000a001")
TENANT_ID = uuid.UUID("00000000-0000-4000-8000-00000000b001")
OWNER = "fictional-owner-555-0101"

ADMIN_MINTED_SCOPES = ["person:read", "person:write", "pat:write", "carddav:admin"]


class _FakeResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _FakeResult:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row


class _FakeSession:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, *_args: object, **_kwargs: object) -> _FakeResult:
        return _FakeResult(self._row)


def _pat_row(scopes: list[str]) -> dict[str, Any]:
    return {
        "id": PAT_ID,
        "tenant_id": TENANT_ID,
        "user_uc_uid": OWNER,
        "display_name": "fixture pat",
        "scopes": scopes,
        "expires_at": None,
        "revoked_at": None,
    }


def _middleware() -> JWTValidationMiddleware:
    mw = JWTValidationMiddleware.__new__(JWTValidationMiddleware)
    mw.settings = get_settings()
    return mw


def _install(
    monkeypatch: pytest.MonkeyPatch, scopes: list[str], owner_role: str | None
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def fake_owner_role(_db: Any, uc_uid: str, tenant_id: str, _s: Any) -> str | None:
        calls.append((uc_uid, tenant_id))
        return owner_role

    monkeypatch.setattr(
        jwt_validation, "async_session_maker", lambda: _FakeSession(_pat_row(scopes))
    )
    monkeypatch.setattr(jwt_validation, "_pat_owner_membership_role", fake_owner_role)
    return calls


async def test_admin_owner_pat_keeps_its_scopes_but_acts_as_staff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _install(monkeypatch, ADMIN_MINTED_SCOPES, "admin")
    claims, err, pat_id = await _middleware()._validate_pat("co_pat_fixture")
    assert err is None and claims is not None
    assert pat_id == str(PAT_ID)
    assert calls == [(OWNER, str(TENANT_ID))]
    assert get_scopes(claims) == set(ADMIN_MINTED_SCOPES)
    # Never above STAFF for a PAT, even for an admin owner.
    assert get_role(claims) == "STAFF"


async def test_normal_member_pat_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, ["person:read", "person:write"], "member")
    claims, err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert err is None and claims is not None
    assert get_scopes(claims) == {"person:read", "person:write"}
    assert get_role(claims) == "STAFF"


async def test_demote_admin_to_member_loses_admin_only_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, ADMIN_MINTED_SCOPES, "member")
    claims, err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert err is None and claims is not None
    scopes = get_scopes(claims)
    assert "pat:write" not in scopes
    assert "carddav:admin" not in scopes
    assert scopes == {"person:read", "person:write"}


async def test_demote_to_viewer_loses_write_scopes_and_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, ADMIN_MINTED_SCOPES, "viewer")
    claims, err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert err is None and claims is not None
    assert get_scopes(claims) == {"person:read"}
    assert get_role(claims) == "CLIENT"


async def test_owner_removed_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, ADMIN_MINTED_SCOPES, None)
    claims, err, pat_id = await _middleware()._validate_pat("co_pat_fixture")
    assert claims is None and pat_id is None
    assert err == "personal access token membership revoked"


async def test_owner_unknown_role_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, ["person:read"], "superuser")
    claims, err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert claims is None
    assert err == "personal access token owner role unknown"


async def test_owner_check_runs_with_membership_gate_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "MEMBERSHIP_GATE_ENFORCED", False)
    _install(monkeypatch, ["person:read"], None)
    claims, _err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert claims is None


async def test_owner_removed_pat_gets_401_on_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from contact_ops.main import app

    monkeypatch.setattr(get_settings(), "STANDALONE_MODE", False)
    _install(monkeypatch, ["person:read"], None)
    response = TestClient(app).post(
        "/mcp",
        headers={"Authorization": "Bearer co_pat_fictional-fixture"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert response.status_code == 401


def test_empty_scope_inherited_set_stays_read_only_for_viewer() -> None:
    inherited = JWTValidationMiddleware._pat_inherited_scope().split()
    assert all(s.endswith(":read") for s in _pat_owner_scope_ceiling(inherited, "viewer"))


@pytest.mark.parametrize(
    ("membership_role", "expected"),
    [
        ("admin", "STAFF"),
        ("manager", "STAFF"),
        ("member", "STAFF"),
        ("viewer", "CLIENT"),
        ("", None),
        (None, None),
        ("owner", None),
    ],
)
def test_pat_effective_role(membership_role: str | None, expected: str | None) -> None:
    assert _pat_effective_role(membership_role) == expected


def test_scope_ceiling_unknown_role_grants_nothing() -> None:
    assert _pat_owner_scope_ceiling(["person:read"], "nobody") == []


async def test_empty_scope_pat_is_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """CNT59-R2-2: an empty-scope PAT carries pat_empty_scope; explicit ones do not."""
    _install(monkeypatch, [], "member")
    claims, _err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert claims is not None and claims.get("pat_empty_scope") is True
    _install(monkeypatch, ["person:read"], "member")
    claims, _err, _ = await _middleware()._validate_pat("co_pat_fixture")
    assert claims is not None and "pat_empty_scope" not in claims
