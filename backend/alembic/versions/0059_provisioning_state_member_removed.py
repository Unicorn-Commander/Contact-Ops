"""Ops-Center workspace state on the org tenant, and the provisioning member removal.

Revision ID: 0059
Revises: 0058
Create Date: 2026-11-19

Contract D P4. Ops-Center tells Contact-Ops an org's state (PATCH) and removes
a member (DELETE) through /api/v1/provisioning/workspaces.

  * ``tenants.provisioning_state text NULL`` CHECK in (active, suspended,
    archived); NULL (every existing row) reads as active.
    ``tenants.provisioning_state_at timestamptz NULL``: the ``iat`` of the
    service token that set it; an older PATCH never reverses a newer one.
  * ``user_tenant_membership.status`` gains ``removed``: ended by Ops-Center's
    member removal, distinct from an admin's ``suspended`` / ``revoked``
    (never lifted by provisioning) and from the claim check's
    ``ended_claim``. Sign-in admission may re-activate a ``removed`` row only
    from an Ops-Center answer read after the removal (``authority_at``,
    GATE-327 A).
  * ``user_is_active_member(text, uuid)`` (CREATE OR REPLACE, same signature,
    owner and grants): an active row of a ``suspended`` or ``archived``
    tenant is not active membership. Every credential gated on it (page
    tokens, PATs, CardDAV app passwords, workspace switch, the MCP membership
    gate) then refuses that tenant.

Safety for the running old app (additive only): the two columns are nullable
with no default (catalog-only; the old app names its columns). The widened
CHECK only admits one more value, and every row already satisfies it. The old
app reads memberships with ``status = 'active'``, so a ``removed`` row is
inactive to it. The predicate keeps its result for every tenant whose state
is NULL, which is every tenant until the dormant provisioning routes write
one. No UPDATE, no backfill.

Downgrade restores 0037's predicate verbatim and 0056's CHECK (rows Ops-Center
removed become ``revoked`` first: the old CHECK has no ``removed`` and both
refuse), then drops the two columns.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0059"
down_revision: str | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_STATUS_CHECK_0056 = "CHECK (status IN ('active','suspended','revoked','ended_claim'))"
_STATUS_CHECK_0059 = (
    "CHECK (status IN ('active','suspended','revoked','ended_claim','removed'))"
)

# 0037's predicate, verbatim: what downgrade restores.
_PREDICATE_0037 = """
        CREATE OR REPLACE FUNCTION user_is_active_member(p_uc_uid text, p_tenant_id uuid)
        RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
            SELECT EXISTS (
                SELECT 1 FROM user_tenant_membership
                WHERE user_uc_uid = p_uc_uid
                  AND tenant_id = p_tenant_id
                  AND status = 'active'
            )
        $$
    """

_PREDICATE_0059 = """
        CREATE OR REPLACE FUNCTION user_is_active_member(p_uc_uid text, p_tenant_id uuid)
        RETURNS boolean
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
            SELECT EXISTS (
                SELECT 1 FROM user_tenant_membership m
                JOIN tenants t ON t.id = m.tenant_id
                WHERE m.user_uc_uid = p_uc_uid
                  AND m.tenant_id = p_tenant_id
                  AND m.status = 'active'
                  AND coalesce(t.provisioning_state, 'active') = 'active'
            )
        $$
    """


def upgrade() -> None:
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS provisioning_state text")
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS provisioning_state_at timestamptz")
    op.execute(
        "ALTER TABLE tenants ADD CONSTRAINT tenants_provisioning_state_check "
        "CHECK (provisioning_state IS NULL "
        "OR provisioning_state IN ('active','suspended','archived'))"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "DROP CONSTRAINT IF EXISTS user_tenant_membership_status_check"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "ADD CONSTRAINT user_tenant_membership_status_check " + _STATUS_CHECK_0059
    )
    op.execute(_PREDICATE_0059)


def downgrade() -> None:
    op.execute(_PREDICATE_0037)
    op.execute(
        "UPDATE user_tenant_membership SET status = 'revoked', updated_at = now() "
        "WHERE status = 'removed'"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "DROP CONSTRAINT IF EXISTS user_tenant_membership_status_check"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "ADD CONSTRAINT user_tenant_membership_status_check " + _STATUS_CHECK_0056
    )
    op.execute("ALTER TABLE tenants DROP CONSTRAINT IF EXISTS tenants_provisioning_state_check")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS provisioning_state_at")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS provisioning_state")
