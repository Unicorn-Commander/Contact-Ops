"""Shared scope-subset enforcement for credential minting.

Both ``issue_personal_access_token`` (PAT) and
``generate_carddav_app_password`` mint a sibling credential whose scopes are
replayed by the middleware on every request. Neither may carry scopes the
caller does not hold: a caller with the minting scope could otherwise
escalate a credential into an inflated scope set.
"""

from __future__ import annotations

from contact_ops.mcp.errors import INSUFFICIENT_SCOPE, ToolError
from contact_ops.mcp.rbac import get_role, get_scopes
from contact_ops.mcp.registry import MCPContext

# Scopes that may only be minted onto a credential by an ADMIN caller, so a
# STAFF user cannot escalate a credential into a token that can itself mint
# further credentials. (carddav:admin is not included: the CardDAV app
# password gate requires the caller to already hold carddav:admin, so a
# STAFF caller with it may issue app passwords carrying it.)
PRIVILEGED_CREDENTIAL_SCOPES = ("pat:write",)


def validate_credential_scope_subset(
    claims: dict,
    requested: list[str],
    *,
    credential: str,
    privileged_scopes: tuple[str, ...] = PRIVILEGED_CREDENTIAL_SCOPES,
) -> None:
    """Refuse any requested scope the caller does not hold.

    Exact-string comparison: case variants, wildcards and blank strings are
    rejected unless the caller literally holds them. Privileged scopes are
    additionally restricted to the ADMIN role.
    """
    caller_scopes = get_scopes(claims)
    missing = sorted(set(requested) - caller_scopes)
    if missing:
        raise ToolError(
            INSUFFICIENT_SCOPE,
            f"cannot grant {credential} scope(s) the caller does not hold: "
            f"{', '.join(missing)}",
            retryable=False,
        )
    privileged = sorted(set(requested) & set(privileged_scopes))
    if privileged and get_role(claims) != "ADMIN":
        raise ToolError(
            INSUFFICIENT_SCOPE,
            f"granting {credential} scope(s) {', '.join(privileged)} requires "
            "the ADMIN role",
            retryable=False,
        )


def _validate_pat_scopes(ctx: MCPContext, requested: list[str]) -> None:
    """Enforce that requested PAT scopes are a subset of the caller's scopes.

    A caller may only mint a PAT that carries scopes they already hold.
    The ``pat:write`` scope is additionally restricted to ADMIN callers so a
    STAFF user cannot escalate a PAT into a token that can itself issue
    further tokens.
    """
    validate_credential_scope_subset(
        ctx.claims, requested, credential="PAT", privileged_scopes=("pat:write",)
    )


__all__ = [
    "PRIVILEGED_CREDENTIAL_SCOPES",
    "_validate_pat_scopes",
    "validate_credential_scope_subset",
]
