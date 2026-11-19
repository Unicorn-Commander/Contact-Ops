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
  * ``provision_org_workspace(text, uuid, text, text)`` (new, DEFINER, EXECUTE
    for contact_ops_app only): the fourth argument is the role Ops-Center
    gives (GATE-198 c; ``admin`` or else ``member``). It is the role of a NEW
    membership and of a re-activated ``ended_claim`` one. The 0054 rule
    "first member becomes admin" is gone: creating the tenant confers no role.
    An ``ended_claim`` member is re-activated; ``suspended`` and ``revoked``
    still refuse; an active member's role is never changed here.
  * ``provision_org_workspace(text, uuid, text)`` (CREATE OR REPLACE, same
    signature, owner and grants) now calls the four-argument form with
    ``member``.

GATE-198 (c) also lets the JWT middleware move an ACTIVE row's role to follow
the Ops-Center role claim; nothing else writes a membership on this path.

Safety for the running old app (additive only):
  * The two columns are nullable with no default: catalog-only, and the old
    app names its columns. The widened CHECK only admits one more value, and
    every existing row already satisfies it. The old app reads memberships
    with ``status = 'active'``, so an ``ended_claim`` row is simply inactive
    to it, exactly like ``revoked``.
  * The three-argument function keeps its name, signature, owner and grants,
    so the old app's onboarding keeps working during a rolling deploy. Its one
    behaviour change is the GATE-198 (c) intent: a tenant's first member is
    ``member``, not ``admin``.
  * No UPDATE, no backfill.

Downgrade restores 0054's function text exactly, drops the four-argument
form and restores the 0035 CHECK. Rows the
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

# provision_org_workspace with the Ops-Center role (GATE-198 c). The role is
# the membership role of a NEW or re-joined member, coerced to admin/member.
_PROVISION_WITH_ROLE = r"""
        CREATE OR REPLACE FUNCTION provision_org_workspace(
            p_uc_uid   text,
            p_org_id   uuid,
            p_org_name text,
            p_role     text
        ) RETURNS TABLE (tenant_id uuid, created boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_role        text := CASE WHEN p_role = 'admin' THEN 'admin' ELSE 'member' END;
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
                    -- verified claim names this org again: re-activate, with
                    -- the role Ops-Center gives now.
                    UPDATE user_tenant_membership m
                    SET status = 'active', role = v_role, updated_at = now()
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
                    p_uc_uid, v_tenant, v_role, 'active', NOT v_has_default,
                    'self_provided', 'onboarding:ops-center-org'
                );
                RETURN QUERY SELECT v_tenant, false;
                RETURN;
            END IF;

            -- First member of this org: create the org-owned tenant. Creating
            -- it confers no role: the membership gets the Ops-Center role.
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
                p_uc_uid, v_tenant, v_role, 'active', NOT v_has_default,
                'self_provided', 'onboarding:ops-center-org'
            );
            RETURN QUERY SELECT v_tenant, true;
        END
        $$
"""

# The 0054 signature, kept for the old app during a rolling deploy: no role
# answer, so member. Same name, signature, owner and grants as 0054.
_PROVISION_WITHOUT_ROLE = r"""
        CREATE OR REPLACE FUNCTION provision_org_workspace(
            p_uc_uid   text,
            p_org_id   uuid,
            p_org_name text
        ) RETURNS TABLE (tenant_id uuid, created boolean)
        LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
            SELECT * FROM provision_org_workspace(p_uc_uid, p_org_id, p_org_name, 'member')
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
    op.execute(_PROVISION_WITH_ROLE)
    # A new function is EXECUTE-able by PUBLIC by default, and this one runs as
    # its owner past RLS: revoke that before granting the app role alone.
    op.execute(
        "REVOKE ALL ON FUNCTION provision_org_workspace(text, uuid, text, text) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION provision_org_workspace(text, uuid, text, text) "
        "TO contact_ops_app"
    )
    op.execute(_PROVISION_WITHOUT_ROLE)


def downgrade() -> None:
    op.execute(_PROVISION_0054)
    op.execute("DROP FUNCTION IF EXISTS provision_org_workspace(text, uuid, text, text)")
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
