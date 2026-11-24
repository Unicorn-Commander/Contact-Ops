"""CNT-SEC-2: PAT issuance must enforce scope subset + pat:write ADMIN gate.

Before this fix, ``issue_personal_access_token`` stored ``req.scopes`` verbatim.
A STAFF caller with ``pat:write`` could mint a PAT carrying arbitrary scopes they
did not hold (e.g. ``tenant:write``, ``admin:debug``), effectively escalating
privileges via the PAT. The middleware replays PAT scopes on every request, so
the minted token inherits the inflated scope set.

These tests verify:
  * a caller cannot request scopes they do not hold (403 INSUFFICIENT_SCOPE);
  * a STAFF caller cannot request ``pat:write`` on the new PAT (only ADMIN can);
  * an ADMIN caller can request ``pat:write`` on the new PAT;
  * a caller requesting only scopes they hold passes validation (the handler
    then reaches the DB, which is None here, and raises -- proving the
    validation gate did not fire).

CNT56-R3-3: the validator now lives in mcp/scope_subset.py (shared with the
CardDAV app-password tool) and the PAT tool delegates to it.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest

from contact_ops.mcp.errors import INSUFFICIENT_SCOPE, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.scope_subset import (
    _validate_pat_scopes,
    validate_credential_scope_subset,
)
from contact_ops.mcp.tools.personal_access_tokens import (
    IssuePersonalAccessTokenInput,
    issue_personal_access_token,
)

TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _ctx(role: str = "STAFF", scopes: str = "pat:write") -> MCPContext:
    return MCPContext(
        tenant_id=TENANT_ID,
        user_id="u1",
        actor_chain={"sub": "u1"},
        human_authority="u1",
        db=cast(Any, None),
        audit_db=cast(Any, None),
        request_id="test",
        claims={
            "sub": "u1",
            "uc_uid": "u1",
            "tenant_id": str(TENANT_ID),
            "realm_access": {"roles": [role]},
            "scope": scopes,
        },
    )


def test_pat_scope_subset_rejects_extraneous_scope() -> None:
    """A caller with only person:read cannot mint a PAT with tenant:write."""
    ctx = _ctx(role="STAFF", scopes="pat:write person:read")
    with pytest.raises(ToolError) as exc:
        # Call the validator directly; no DB needed.

        _validate_pat_scopes(ctx, ["tenant:write"])
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "tenant:write" in exc.value.message


def test_pat_scope_subset_rejects_all_unheld_scopes() -> None:
    ctx = _ctx(role="STAFF", scopes="pat:write")

    with pytest.raises(ToolError) as exc:
        _validate_pat_scopes(ctx, ["person:write", "org:write", "admin:debug"])
    assert exc.value.code == INSUFFICIENT_SCOPE


def test_pat_scope_subset_allows_scopes_caller_holds() -> None:
    ctx = _ctx(role="STAFF", scopes="pat:write person:write person:read")

    # Should not raise.
    _validate_pat_scopes(ctx, ["person:write", "person:read"])


def test_pat_scope_subset_empty_scopes_always_ok() -> None:
    ctx = _ctx(role="STAFF", scopes="pat:write")

    _validate_pat_scopes(ctx, [])


def test_pat_write_scope_requires_admin_role() -> None:
    """A STAFF caller with pat:write cannot mint a PAT that also has pat:write."""
    ctx = _ctx(role="STAFF", scopes="pat:write")

    with pytest.raises(ToolError) as exc:
        _validate_pat_scopes(ctx, ["pat:write"])
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "ADMIN" in exc.value.message


def test_pat_write_scope_allowed_for_admin() -> None:
    """An ADMIN caller with pat:write can mint a PAT that also has pat:write."""
    ctx = _ctx(role="ADMIN", scopes="pat:write")

    # Should not raise.
    _validate_pat_scopes(ctx, ["pat:write"])


def test_pat_write_scope_allowed_for_admin_with_other_scopes() -> None:
    ctx = _ctx(role="ADMIN", scopes="pat:write person:write org:read")

    # ADMIN can grant pat:write and other scopes they hold.
    _validate_pat_scopes(ctx, ["pat:write", "person:write"])


@pytest.mark.asyncio
async def test_issue_pat_rejects_extraneous_scope_before_db() -> None:
    """The full handler must reject before touching the DB."""
    ctx = _ctx(role="STAFF", scopes="pat:write person:read")
    # db is None; if validation passes, the handler will hit None.db and crash.
    # The security boundary is the validation gate, which must fire first.
    with pytest.raises(ToolError) as exc:
        await issue_personal_access_token(
            ctx,
            IssuePersonalAccessTokenInput(
                display_name="Test",
                scopes=["tenant:write"],
            ),
        )
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "tenant:write" in exc.value.message


@pytest.mark.asyncio
async def test_issue_pat_rejects_pat_write_for_staff_before_db() -> None:
    """A STAFF caller requesting pat:write on the new PAT is rejected."""
    ctx = _ctx(role="STAFF", scopes="pat:write")
    with pytest.raises(ToolError) as exc:
        await issue_personal_access_token(
            ctx,
            IssuePersonalAccessTokenInput(
                display_name="Test",
                scopes=["pat:write"],
            ),
        )
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "ADMIN" in exc.value.message


@pytest.mark.asyncio
async def test_issue_pat_allows_matching_scopes_reaches_db() -> None:
    """A STAFF caller requesting only scopes they hold passes validation.

    The handler then reaches ``ctx.db.add`` (db is None) and raises
    AttributeError -- proving the scope-subset validation gate did NOT fire.
    A ToolError would mean validation wrongly rejected a valid scope set.
    """
    ctx = _ctx(role="STAFF", scopes="pat:write person:write")
    with pytest.raises(AttributeError):
        await issue_personal_access_token(
            ctx,
            IssuePersonalAccessTokenInput(
                display_name="Test",
                scopes=["person:write"],
            ),
        )


# ---------------------------------------------------------------------------
# CNT56-R3-3: CardDAV app-password scope subset (shared validator)
#
# generate_carddav_app_password replays the app password's scopes on every
# CardDAV request, so they must be a subset of the caller's scopes -- the
# same escalation class as the PAT mint. The gate is the shared
# validate_credential_scope_subset in mcp/scope_subset.py.
# ---------------------------------------------------------------------------


def test_carddav_app_password_rejects_extraneous_scope() -> None:
    """A caller holding only carddav:admin cannot mint an app password with
    a scope they do not hold (e.g. person:write)."""
    ctx = _ctx(role="STAFF", scopes="carddav:admin")
    with pytest.raises(ToolError) as exc:
        validate_credential_scope_subset(
            ctx.claims,
            ["carddav:read", "carddav:write", "person:write"],
            credential="CardDAV app password",
        )
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "person:write" in exc.value.message


def test_carddav_app_password_rejects_all_unheld_scopes() -> None:
    ctx = _ctx(role="STAFF", scopes="carddav:admin")
    with pytest.raises(ToolError) as exc:
        validate_credential_scope_subset(
            ctx.claims,
            ["person:write", "org:write"],
            credential="CardDAV app password",
        )
    assert exc.value.code == INSUFFICIENT_SCOPE


def test_carddav_app_password_allows_scopes_caller_holds() -> None:
    """A caller holding carddav:admin + read/write may mint a default app
    password carrying carddav:read + carddav:write (both held)."""
    ctx = _ctx(role="STAFF", scopes="carddav:admin carddav:read carddav:write")
    # Should not raise.
    validate_credential_scope_subset(
        ctx.claims,
        ["carddav:read", "carddav:write"],
        credential="CardDAV app password",
    )


def test_carddav_app_password_allows_carddav_admin_to_self() -> None:
    """carddav:admin is NOT in PRIVILEGED_CREDENTIAL_SCOPES, so a caller that
    already holds it may mint an app password that also carries it (the
    CardDAV gate requires the caller to hold carddav:admin anyway)."""
    ctx = _ctx(role="STAFF", scopes="carddav:admin carddav:read carddav:write")
    # Should not raise even though carddav:admin is requested.
    validate_credential_scope_subset(
        ctx.claims,
        ["carddav:admin", "carddav:read"],
        credential="CardDAV app password",
    )


def test_carddav_pat_write_is_privileged_and_requires_admin() -> None:
    """A caller cannot mint a credential carrying pat:write unless they are
    ADMIN (privilege-escalation guard shared with the PAT path). Both callers
    hold pat:write so the subset check passes; only the role gate differs."""
    staff = _ctx(role="STAFF", scopes="carddav:admin pat:write")
    with pytest.raises(ToolError) as exc:
        validate_credential_scope_subset(
            staff.claims,
            ["pat:write"],
            credential="CardDAV app password",
        )
    assert exc.value.code == INSUFFICIENT_SCOPE
    assert "ADMIN" in exc.value.message

    admin = _ctx(role="ADMIN", scopes="carddav:admin pat:write")
    # Should not raise for an ADMIN caller holding pat:write.
    validate_credential_scope_subset(
        admin.claims,
        ["pat:write"],
        credential="CardDAV app password",
    )
