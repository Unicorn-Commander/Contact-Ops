"""CNT59-R2-2: an empty-scope PAT refused a write logs ONE WARN.

Empty-scope PATs are read-only since CNT-SEC-3. The first refused write per
PAT logs ``empty_scope_pat_write_refused`` with the PAT id prefix and the
owner id (never the token) so an operator can ask for a re-mint.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from contact_ops.mcp import rbac
from contact_ops.mcp.errors import INSUFFICIENT_SCOPE, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

TENANT_ID = uuid.UUID("00000000-0000-4000-8000-00000000b002")
PAT_ID = "0a1b2c3d-0000-4000-8000-00000000a002"
OWNER = "fictional-owner-555-0102"


def _ctx(*, empty_scope: bool, pat_id: str = PAT_ID) -> MCPContext:
    claims: dict[str, Any] = {
        "sub": OWNER,
        "uc_uid": OWNER,
        "tenant_id": str(TENANT_ID),
        "realm_access": {"roles": ["STAFF"]},
        "scope": JWTValidationMiddleware._pat_inherited_scope(),
        "pat_id": pat_id,
    }
    if empty_scope:
        claims["pat_empty_scope"] = True
    return MCPContext(
        tenant_id=TENANT_ID,
        user_id=OWNER,
        actor_chain={"sub": OWNER},
        human_authority=OWNER,
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test",
        claims=claims,
    )


class _Log:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def warning(self, event: str, **kw: Any) -> None:
        self.calls.append((event, kw))


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> _Log:
    captured = _Log()
    monkeypatch.setattr(rbac, "logger", captured)
    monkeypatch.setattr(rbac, "_EMPTY_SCOPE_PAT_WARNED", set())
    return captured


def test_empty_scope_pat_write_cannot_call_write_tool_and_warns_once(log: _Log) -> None:
    ctx = _ctx(empty_scope=True)
    for _ in range(3):
        with pytest.raises(ToolError) as exc:
            rbac.require_scopes(ctx, ("person:write",))
        assert exc.value.code == INSUFFICIENT_SCOPE
    assert log.calls == [
        (
            "empty_scope_pat_write_refused",
            {"pat_id_prefix": PAT_ID[:8], "owner": OWNER},
        )
    ]
    # The log line never carries the token or the full PAT id.
    assert PAT_ID not in repr(log.calls)


def test_each_empty_scope_pat_warns_once(log: _Log) -> None:
    other = "ffffeeee-0000-4000-8000-00000000a003"
    for pat_id in (PAT_ID, other, PAT_ID, other):
        with pytest.raises(ToolError):
            rbac.require_scopes(_ctx(empty_scope=True, pat_id=pat_id), ("org:write",))
    assert [kw["pat_id_prefix"] for _e, kw in log.calls] == [PAT_ID[:8], other[:8]]


def test_refused_read_does_not_warn(log: _Log) -> None:
    with pytest.raises(ToolError):
        rbac.require_scopes(_ctx(empty_scope=True), ("voice:read",))
    assert log.calls == []


def test_explicit_scope_pat_does_not_warn(log: _Log) -> None:
    with pytest.raises(ToolError):
        rbac.require_scopes(_ctx(empty_scope=False), ("person:write",))
    assert log.calls == []


def test_granted_scope_does_not_warn(log: _Log) -> None:
    rbac.require_scopes(_ctx(empty_scope=True), ("dedup:read",))
    assert log.calls == []
