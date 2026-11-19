"""provisioning_admission + ops_center_org_tenants(): sign-in admission (contract D P5).

Revision ID: 0060
Revises: 0059
Create Date: 2026-11-19

While provisioning is on, the first request of each NEW person token reads
Ops-Center's membership answer for that person and admits them to the org
tenants it names (GATE-327 B: once per token, so a demotion arrives within one
token lifetime).

  * ``provisioning_admission (user_uc_uid text PRIMARY KEY, token_iat
    timestamptz NOT NULL, updated_at timestamptz NOT NULL)``: the ``iat`` of
    the newest token handled for that person. A conditional upsert claims a
    token (``token_iat < EXCLUDED.token_iat``), so concurrent requests with
    one token read Ops-Center once. FORCE RLS: the app role sees and writes
    only the row of the person bound in ``app.uc_uid``.
  * ``ops_center_org_tenants()`` (SECURITY DEFINER, EXECUTE for
    ``contact_ops_app`` only): the org tenants admission may ask about, i.e.
    every tenant with an ``ops_center_org_id`` that is not personal, not
    deprecated and not suspended or archived by Ops-Center. It returns ids
    only; the person's own rows are then written under RLS bound to each
    tenant.

Safety for the running old app (additive only): a new table and a new
function nothing existing calls. Downgrade drops both.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS provisioning_admission (
            user_uc_uid text PRIMARY KEY,
            token_iat   timestamptz NOT NULL,
            updated_at  timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("ALTER TABLE provisioning_admission ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE provisioning_admission FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY provisioning_admission_self ON provisioning_admission FOR ALL
            TO contact_ops_app
            USING (user_uc_uid = nullif(current_setting('app.uc_uid', true), ''))
            WITH CHECK (user_uc_uid = nullif(current_setting('app.uc_uid', true), ''))
        """
    )
    op.execute("REVOKE ALL ON provisioning_admission FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE ON provisioning_admission TO contact_ops_app")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION ops_center_org_tenants()
        RETURNS TABLE (tenant_id uuid, ops_center_org_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
            SELECT t.id, t.ops_center_org_id
            FROM tenants t
            WHERE t.ops_center_org_id IS NOT NULL
              AND t.kind <> 'personal'
              AND t.deprecated_at IS NULL
              AND coalesce(t.provisioning_state, 'active') = 'active'
            ORDER BY t.created_at, t.id
        $$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION ops_center_org_tenants() FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION ops_center_org_tenants() TO contact_ops_app")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS ops_center_org_tenants()")
    op.execute("DROP TABLE IF EXISTS provisioning_admission")
