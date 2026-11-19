"""Ops-Center org role -> Contact-Ops membership role (GATE-198 c).

One mapping, shared by onboarding (the role of a new or re-joined membership)
and the JWT middleware (the active row follows the claim on every org-tenant
request). Ops-Center owns the role; join order never makes anyone admin.
"""

from __future__ import annotations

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
