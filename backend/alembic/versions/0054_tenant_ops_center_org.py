"""tenants.ops_center_org_id: an Ops-Center organization owns its tenant.

Revision ID: 0054
Revises: 0053
Create Date: 2026-11-18

A user who signs in from an Ops-Center organization must land in a tenant
OWNED BY THAT ORG, not in a personal workspace named after their email. This
migration records the owning org on the tenant and adds the two DEFINER
functions the app calls:

  * ``tenants.ops_center_org_id uuid NULL`` with a partial UNIQUE index: one org
    maps to at most one tenant and a tenant to at most one org, so two orgs can
    never share a tenant. NULL (every existing row) means "not org-owned".
  * CHECK ``ops_center_org_id IS NULL OR kind <> 'personal'``: a personal
    workspace can never carry an org id, so an org-id lookup can never return
    one.
  * ``tenant_kind`` gains ``organization`` (the kind org-owned tenants get).
  * ``provision_org_workspace(uc_uid, org_id, org_name)``: create-or-join the
    org's tenant under an advisory lock keyed on the org id. The org id is the
    ONLY key; the name is display text and is never used to find a tenant.
  * ``tenant_for_ops_center_org(org_id)``: the service lookup. Matches on the
    org id only, skips deprecated tenants, never returns a personal tenant.

Safety for the running old app (additive only):
  * ADD COLUMN of a nullable column with no default is a catalog-only change;
    no row is rewritten and the old ORM, which names its columns, ignores it.
  * The unique index and CHECK are built over 8 rows that are all NULL, so they
    hold trivially; nothing the old app writes (it never sets the column) can
    violate them.
  * The new enum label is only ever written by the new org-onboarding path,
    which is dormant until OPS_CENTER_ORG_ID_CLAIM is set. The old app never
    sees an ``organization`` row unless that switch is flipped while it runs.
  * The two functions are new names; nothing existing calls them. Both are
    SECURITY DEFINER, so EXECUTE is revoked from PUBLIC and granted to
    ``contact_ops_app`` only (GATE-228 b).
  * No UPDATE, no backfill, no data change. Downgrade drops exactly what this
    adds (the enum label stays: Postgres cannot drop an enum value, and an
    unused label is harmless).

The enum label is added in an autocommit block first: Postgres refuses to use a
label in the transaction that created it, and Alembic runs one transaction.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0054"
down_revision: Union[str, None] = "0053"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tenant_kind ADD VALUE IF NOT EXISTS 'organization'")

    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS ops_center_org_id uuid")
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS tenants_ops_center_org_id_key
        ON tenants (ops_center_org_id)
        WHERE ops_center_org_id IS NOT NULL
        """
    )
    op.execute(
        """
        ALTER TABLE tenants
        ADD CONSTRAINT tenants_ops_center_org_not_personal
        CHECK (ops_center_org_id IS NULL OR kind <> 'personal')
        """
    )

    op.execute(r"""
        CREATE OR REPLACE FUNCTION provision_org_workspace(
            p_uc_uid   text,
            p_org_id   uuid,
            p_org_name text
        ) RETURNS TABLE (tenant_id uuid, created boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_tenant      uuid;
            v_deprecated  timestamptz;
            v_status      text;
            v_owner_uuid  uuid;
            v_base        text;
            v_slug        text;
            v_display     text;
            v_has_default boolean;
            v_attempt     int := 0;
        BEGIN
            IF p_org_id IS NULL OR coalesce(p_uc_uid, '') = '' THEN
                RETURN;
            END IF;

            -- One org, one tenant: serialize every create-or-join for this org.
            PERFORM pg_advisory_xact_lock(
                hashtext('contactops:provision-org:' || p_org_id::text)
            );

            SELECT t.id, t.deprecated_at INTO v_tenant, v_deprecated
            FROM tenants t
            WHERE t.ops_center_org_id = p_org_id;

            IF v_tenant IS NOT NULL THEN
                -- A retired org tenant is not silently replaced or reopened.
                IF v_deprecated IS NOT NULL THEN
                    RETURN;
                END IF;

                SELECT m.status INTO v_status
                FROM user_tenant_membership m
                WHERE m.user_uc_uid = p_uc_uid AND m.tenant_id = v_tenant;

                IF v_status = 'active' THEN
                    RETURN QUERY SELECT v_tenant, false;
                    RETURN;
                END IF;
                IF v_status IS NOT NULL THEN
                    -- Suspended or revoked here: an org admin's decision stands.
                    RETURN;
                END IF;

                SELECT EXISTS (
                    SELECT 1 FROM user_tenant_membership m
                    WHERE m.user_uc_uid = p_uc_uid
                      AND m.status = 'active' AND m.is_default
                ) INTO v_has_default;

                INSERT INTO user_tenant_membership (
                    user_uc_uid, tenant_id, role, status, is_default,
                    consent_basis, added_by
                ) VALUES (
                    p_uc_uid, v_tenant, 'member', 'active', NOT v_has_default,
                    'self_provided', 'onboarding:ops-center-org'
                );
                RETURN QUERY SELECT v_tenant, false;
                RETURN;
            END IF;

            -- First member of this org: create the org-owned tenant.
            BEGIN
                v_owner_uuid := p_uc_uid::uuid;
            EXCEPTION WHEN others THEN
                RETURN;
            END;

            v_display := coalesce(nullif(btrim(p_org_name), ''), 'Organization');
            v_base := lower(v_display);
            v_base := regexp_replace(v_base, '[^a-z0-9-]+', '-', 'g');
            v_base := regexp_replace(v_base, '-+', '-', 'g');
            v_base := btrim(left(btrim(v_base, '-'), 50), '-');
            IF length(v_base) < 2 THEN
                v_base := 'organization';
            END IF;

            LOOP
                v_attempt := v_attempt + 1;
                v_slug := v_base || '-' || substr(md5(gen_random_uuid()::text), 1, 6);
                BEGIN
                    INSERT INTO tenants (
                        slug, kind, display_name, owner_user_id, isolation_mode,
                        hipaa_mode, qdrant_namespace, garage_bucket_prefix,
                        graph_name, ops_center_org_id
                    ) VALUES (
                        v_slug, 'organization', v_display, v_owner_uuid, 'standard',
                        false, 'contact_ops__' || v_slug, 'contact-ops-' || v_slug,
                        'contact_ops__' || replace(v_slug, '-', '_'), p_org_id
                    )
                    RETURNING id INTO v_tenant;
                    EXIT;
                EXCEPTION WHEN unique_violation THEN
                    IF v_attempt >= 5 THEN
                        RAISE;
                    END IF;
                END;
            END LOOP;

            SELECT EXISTS (
                SELECT 1 FROM user_tenant_membership m
                WHERE m.user_uc_uid = p_uc_uid
                  AND m.status = 'active' AND m.is_default
            ) INTO v_has_default;

            INSERT INTO user_tenant_membership (
                user_uc_uid, tenant_id, role, status, is_default,
                consent_basis, added_by
            ) VALUES (
                p_uc_uid, v_tenant, 'admin', 'active', NOT v_has_default,
                'self_provided', 'onboarding:ops-center-org'
            );
            RETURN QUERY SELECT v_tenant, true;
        END
        $$
    """)
    # A new function is EXECUTE-able by PUBLIC by default, and this one runs as
    # its owner past RLS: revoke that before granting the app role alone.
    op.execute("REVOKE ALL ON FUNCTION provision_org_workspace(text, uuid, text) FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION provision_org_workspace(text, uuid, text) "
        "TO contact_ops_app"
    )

    op.execute(r"""
        CREATE OR REPLACE FUNCTION tenant_for_ops_center_org(p_org_id uuid)
        RETURNS TABLE (tenant_id uuid, tenant_slug text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
            SELECT t.id, t.slug
            FROM tenants t
            WHERE p_org_id IS NOT NULL
              AND t.ops_center_org_id = p_org_id
              AND t.kind <> 'personal'
              AND t.deprecated_at IS NULL
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION tenant_for_ops_center_org(uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION tenant_for_ops_center_org(uuid) TO contact_ops_app")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS tenant_for_ops_center_org(uuid)")
    op.execute("DROP FUNCTION IF EXISTS provision_org_workspace(text, uuid, text)")
    op.execute(
        "ALTER TABLE tenants DROP CONSTRAINT IF EXISTS tenants_ops_center_org_not_personal"
    )
    op.execute("DROP INDEX IF EXISTS tenants_ops_center_org_id_key")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS ops_center_org_id")
