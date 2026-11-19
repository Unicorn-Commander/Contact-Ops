"""user_tenant_membership 'ended_claim': the org claim is checked on every request.

Revision ID: 0056
Revises: 0055
Create Date: 2026-11-19

GATE-198 (b). While OPS_CENTER_ORG_ID_CLAIM is set, every human request to an
org tenant must carry that tenant's Ops-Center org id. A token whose claim
names ANOTHER org ends the membership (the JWT middleware); the person can
come back through onboarding once their token names this org again. An
absent claim refuses the request only and changes nothing here.

  * ``user_tenant_membership.status`` gains ``ended_claim``: ended by the
    claim check, distinct from an admin's ``suspended`` / ``revoked``.
  * ``claim_ended_at timestamptz NULL`` / ``claim_ended_reason text NULL``:
    when and why the claim check last ended this membership. Only that check
    writes them; a later re-join keeps them as history.
  * ``provision_org_workspace(text, uuid, text)`` (CREATE OR REPLACE, same
    signature, same grants): an ``ended_claim`` member is re-activated;
    ``suspended`` and ``revoked`` still refuse.

Safety for the running old app (additive only):
  * The two columns are nullable with no default: catalog-only, and the old
    app names its columns. The widened CHECK only admits one more value, and
    every existing row already satisfies it. The old app reads memberships
    with ``status = 'active'``, so an ``ended_claim`` row is simply inactive
    to it, exactly like ``revoked``.
  * The function keeps its name, signature, owner and grants; for every
    status the old app can produce it behaves exactly as 0054's.
  * No UPDATE, no backfill.

Downgrade restores 0054's function text exactly and the 0035 CHECK. Rows the
claim check ended become ``revoked`` first (the old CHECK has no
``ended_claim``; both refuse under 0054, and revoked is what leaving the org
means), then the two columns are dropped.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0056"
down_revision: str | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_STATUS_CHECK_0035 = "CHECK (status IN ('active','suspended','revoked'))"
_STATUS_CHECK_0056 = "CHECK (status IN ('active','suspended','revoked','ended_claim'))"

# provision_org_workspace as 0056 defines it (3 arguments, same grants).
_PROVISION_0056 = r"""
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
                IF v_status = 'ended_claim' THEN
                    -- Ended by the org-claim check (0056), and the caller's
                    -- verified claim names this org again: re-activate.
                    UPDATE user_tenant_membership m
                    SET status = 'active', updated_at = now()
                    WHERE m.user_uc_uid = p_uc_uid AND m.tenant_id = v_tenant;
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
"""

# 0054's provision_org_workspace, verbatim: what downgrade restores.
_PROVISION_0054 = r"""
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
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "DROP CONSTRAINT IF EXISTS user_tenant_membership_status_check"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "ADD CONSTRAINT user_tenant_membership_status_check " + _STATUS_CHECK_0056
    )
    op.execute(
        "ALTER TABLE user_tenant_membership ADD COLUMN IF NOT EXISTS claim_ended_at timestamptz"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership ADD COLUMN IF NOT EXISTS claim_ended_reason text"
    )
    op.execute(_PROVISION_0056)


def downgrade() -> None:
    op.execute(_PROVISION_0054)
    op.execute(
        "UPDATE user_tenant_membership SET status = 'revoked', updated_at = now() "
        "WHERE status = 'ended_claim'"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "DROP CONSTRAINT IF EXISTS user_tenant_membership_status_check"
    )
    op.execute(
        "ALTER TABLE user_tenant_membership "
        "ADD CONSTRAINT user_tenant_membership_status_check " + _STATUS_CHECK_0035
    )
    op.execute("ALTER TABLE user_tenant_membership DROP COLUMN IF EXISTS claim_ended_reason")
    op.execute("ALTER TABLE user_tenant_membership DROP COLUMN IF EXISTS claim_ended_at")
