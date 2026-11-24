"""CNT-SEC-3: Empty-scope PATs must inherit read-only scopes only.

Before this fix, ``_pat_inherited_scope()`` in the JWT middleware granted 20
scopes to any PAT with an empty ``scopes`` array, including ``pat:write``,
``dedup:apply``, ``proposal:auto-apply``, ``carddav:admin``, and various
``*:write`` scopes. A PAT minted before CNT-SEC-2 with no explicit scopes
therefore inherited broad mutation and admin privileges.

These tests verify:
  * ``_pat_inherited_scope`` returns only read-only scopes;
  * no write, apply, propose, archive, or admin scopes are present;
  * the returned scope set is a subset of known read-only PAT scopes.
"""

from __future__ import annotations

import pytest

from contact_ops.middleware.jwt_validation import JWTValidationMiddleware

# _pat_inherited_scope is a staticmethod on JWTValidationMiddleware.
_pat_inherited_scope = JWTValidationMiddleware._pat_inherited_scope


# Scopes that must NOT appear in the inherited set (mutation/admin).
FORBIDDEN_SCOPES = frozenset(
    {
        "people:write",
        "orgs:write",
        "relationships:write",
        "inbox:write",
        "connectors:write",
        "carddav:write",
        "carddav:admin",
        "dedup:propose",
        "pat:write",
        "dedup:apply",
        "proposal:auto-apply",
        "proposal:archive",
    }
)

# Scopes that SHOULD be present (read-only).
EXPECTED_READ_SCOPES = frozenset(
    {
        "people:read",
        "orgs:read",
        "relationships:read",
        "inbox:read",
        "connectors:read",
        "carddav:read",
        "contactops:inbox.review",
        "dedup:read",
        "pat:read",
    }
)


def test_inherited_scope_is_read_only() -> None:
    """No write/apply/admin scopes may appear in the inherited set."""
    inherited = set(_pat_inherited_scope().split())
    overlap = inherited & FORBIDDEN_SCOPES
    assert not overlap, f"forbidden scopes in inherited set: {overlap}"


def test_inherited_scope_contains_expected_read_scopes() -> None:
    """All expected read-only scopes must be present."""
    inherited = set(_pat_inherited_scope().split())
    missing = EXPECTED_READ_SCOPES - inherited
    assert not missing, f"missing expected read scopes: {missing}"


def test_inherited_scope_has_no_write_suffix() -> None:
    """No scope ending in :write, :apply, :propose, :archive, or :admin."""
    inherited = set(_pat_inherited_scope().split())
    for scope in inherited:
        assert not scope.endswith(":write"), f"write scope present: {scope}"
        assert not scope.endswith(":apply"), f"apply scope present: {scope}"
        assert not scope.endswith(":propose"), f"propose scope present: {scope}"
        assert not scope.endswith(":archive"), f"archive scope present: {scope}"
        assert not scope.endswith(":admin"), f"admin scope present: {scope}"
        assert not scope.endswith(":auto-apply"), f"auto-apply scope present: {scope}"


def test_inherited_scope_count_is_reasonable() -> None:
    """The inherited set should be small (9 read scopes, not 20 broad ones)."""
    inherited = _pat_inherited_scope().split()
    assert len(inherited) == 9, f"expected 9 read scopes, got {len(inherited)}"


def test_inherited_scope_is_stable() -> None:
    """The function is deterministic and returns the same string each call."""
    assert _pat_inherited_scope() == _pat_inherited_scope()
