"""Ops-Center org role -> Contact-Ops membership role (GATE-198 c).

One mapping, shared by onboarding (the role of a new or re-joined membership)
and the JWT middleware (the active row follows the claim on every org-tenant
request). Ops-Center owns the role; join order never makes anyone admin.

Both callers also date the authority they apply by the token's ``iat``
(:func:`token_issued_at`, migration 0057): a token issued before the row's
last authority change never reverses it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from contact_ops.core.config import Settings

# Ops-Center roles that make a Contact-Ops admin. Everything else is member.
_ADMIN_ROLES = frozenset({"owner", "admin"})


def ops_center_membership_role(claims: dict[str, Any], settings: Settings) -> str | None:
    """Return ``"admin"`` / ``"member"`` from the role claim, or None for no answer.

    None while ``OPS_CENTER_ROLE_CLAIM`` is unset or the token carries no
    usable value (missing, empty string, empty list): a caller must then keep
    an existing role and give a NEW membership ``member``. A list claim maps
    to admin when any entry is owner or admin.
    """
    claim_name = settings.OPS_CENTER_ROLE_CLAIM
    if not claim_name:
        return None
    raw = claims.get(claim_name)
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, list | tuple):
        values = [str(v) for v in raw if v is not None]
    else:
        return None
    values = [v.strip().lower() for v in values if v.strip()]
    if not values:
        return None
    return "admin" if any(v in _ADMIN_ROLES for v in values) else "member"


def map_ops_center_role(raw: Any) -> str | None:
    """Map one Ops-Center org role to ``"admin"`` / ``"member"``; None when empty.

    The same rule as the role claim: owner or admin is admin, any other
    non-empty role (member, manager, billing_admin, ...) is member.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    return "admin" if raw.strip().lower() in _ADMIN_ROLES else "member"


def token_issued_at(claims: dict[str, Any]) -> datetime | None:
    """The token's ``iat`` as an aware UTC time, or None when absent or not a number.

    None is no proof of when the token was issued: a caller must then change
    no membership authority (no re-join, no role change).
    """
    raw = claims.get("iat")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    try:
        return datetime.fromtimestamp(raw, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
