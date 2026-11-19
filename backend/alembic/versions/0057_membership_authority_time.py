"""user_tenant_membership.authority_at: an older token never reverses a newer change.

Revision ID: 0057
Revises: 0056
Create Date: 2026-11-19

GATE-198 R4 + R5 (codex 65cb48a1, 36690208). One rule: the membership row
carries ONE authority watermark, ``authority_at``, the ``iat`` of the newest
token that acted on it. Every authority write on the row (the org-claim end to
``ended_claim``, a re-join, a role change, and a same-role confirmation) runs
only when the token's ``iat`` is STRICTLY later than ``authority_at`` (NULL:
any dated token may act; a token with no ``iat`` writes nothing) and stamps
``authority_at = iat`` in the same conditional UPDATE. A token that loses the
comparison changes nothing and is answered from the row's current state. Both
sides of the comparison are Keycloak ``iat`` values, so the two hosts' clocks
never meet in it.

  * ``user_tenant_membership.authority_at timestamptz NULL``: the watermark.
    The JWT middleware writes it on an end and on a role set or confirmation.
  * ``provision_org_workspace(text, uuid, text, text, timestamptz)`` (new,
    DEFINER, EXECUTE for contact_ops_app only): the fifth argument is the
    caller token's ``iat``. An ``ended_claim`` row is re-activated only when
    ``p_iat > authority_at`` (R4-1); a row ended before this revision has no
    watermark and is compared with its ``claim_ended_at`` instead, so an
    unexpired token from before the end still cannot undo it. A new or
    re-joined membership records ``p_iat`` as ``authority_at``. Everything
    else is 0056's four-argument function.
  * ``provision_org_workspace(text, uuid, text, text)`` (CREATE OR REPLACE,
    same signature, owner and grants) now calls the five-argument form with a
    NULL ``iat``: it still creates and joins, but never re-activates an
    ``ended_claim`` row. The three-argument form calls it, so the same holds.

Safety for the running old app (additive only): the column is nullable with
no default (catalog-only; the old app names its columns). The 0054 and 0056
signatures keep their names, owners and grants, so old onboarding keeps
creating and joining during a rolling deploy; its one behaviour change is that
an ``ended_claim`` member re-joins only once the new app passes the token time.
No UPDATE, no backfill.

Downgrade restores 0056's four-argument function text exactly (taken from the
0056 revision file), drops the five-argument form, then drops the column.
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _revision_0056_function() -> str:
    """0056's four-argument provision_org_workspace, verbatim, for downgrade."""
    path = Path(__file__).with_name("0056_org_membership_claim_check.py")
    spec = importlib.util.spec_from_file_location("_contact_ops_alembic_0056", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module._PROVISION_WITH_ROLE)


# provision_org_workspace with the caller token's iat. 0056's function plus the
# iat rule on re-join and authority_at on every membership it writes.
_PROVISION_WITH_IAT = r"""
        CREATE OR REPLACE FUNCTION provision_org_workspace(
            p_uc_uid   text,
            p_org_id   uuid,
            p_org_name text,
            p_role     text,
            p_iat      timestamptz
        ) RETURNS TABLE (tenant_id uuid, created boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_role        text := CASE WHEN p_role = 'admin' THEN 'admin' ELSE 'member' END;
            v_tenant      uuid;
            v_deprecated  timestamptz;
            v_status      text;
            v_ended_at    timestamptz;
            v_authority   timestamptz;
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

                SELECT m.status, m.claim_ended_at, m.authority_at
                INTO v_status, v_ended_at, v_authority
                FROM user_tenant_membership m
                WHERE m.user_uc_uid = p_uc_uid AND m.tenant_id = v_tenant;

                IF v_status = 'active' THEN
                    RETURN QUERY SELECT v_tenant, false;
                    RETURN;
                END IF;
                IF v_status = 'ended_claim' THEN
                    -- Ended by the org-claim check (0056). Only a token issued
                    -- AFTER the row's last authority (the end) is fresh
                    -- Ops-Center authority (0057): an older one, or one with
                    -- no iat, could not have known the membership ended and
                    -- never re-activates it. A row ended before 0057 has no
                    -- watermark; its end time stands in.
                    v_authority := coalesce(v_authority, v_ended_at);
                    IF p_iat IS NULL OR v_authority IS NULL OR p_iat <= v_authority THEN
                        RETURN;
                    END IF;
                    -- The caller's verified claim names this org again:
                    -- re-activate, with the role Ops-Center gives now. The
                    -- predicate repeats the check, so a newer end that landed
                    -- since the read above wins.
                    UPDATE user_tenant_membership m
                    SET status = 'active', role = v_role, authority_at = p_iat,
                        updated_at = now()
                    WHERE m.user_uc_uid = p_uc_uid AND m.tenant_id = v_tenant
                      AND m.status = 'ended_claim'
                      AND coalesce(m.authority_at, m.claim_ended_at) < p_iat;
                    IF NOT FOUND THEN
                        RETURN;
                    END IF;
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
                    consent_basis, added_by, authority_at
                ) VALUES (
                    p_uc_uid, v_tenant, v_role, 'active', NOT v_has_default,
                    'self_provided', 'onboarding:ops-center-org', p_iat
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
                consent_basis, added_by, authority_at
            ) VALUES (
                p_uc_uid, v_tenant, v_role, 'active', NOT v_has_default,
                'self_provided', 'onboarding:ops-center-org', p_iat
            );
            RETURN QUERY SELECT v_tenant, true;
        END
        $$
"""

# The 0056 signature, kept for the old app during a rolling deploy: no token
# time, so it never re-activates an ended_claim row. Same name, signature,
# owner and grants as 0056.
_PROVISION_WITH_ROLE = r"""
        CREATE OR REPLACE FUNCTION provision_org_workspace(
            p_uc_uid   text,
            p_org_id   uuid,
            p_org_name text,
            p_role     text
        ) RETURNS TABLE (tenant_id uuid, created boolean)
        LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
            SELECT * FROM provision_org_workspace(
                p_uc_uid, p_org_id, p_org_name, p_role, CAST(NULL AS timestamptz)
            )
        $$
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE user_tenant_membership ADD COLUMN IF NOT EXISTS authority_at timestamptz"
    )
    op.execute(_PROVISION_WITH_IAT)
    # A new function is EXECUTE-able by PUBLIC by default, and this one runs as
    # its owner past RLS: revoke that before granting the app role alone.
    op.execute(
        "REVOKE ALL ON FUNCTION provision_org_workspace(text, uuid, text, text, timestamptz) "
        "FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION provision_org_workspace(text, uuid, text, text, timestamptz) "
        "TO contact_ops_app"
    )
    op.execute(_PROVISION_WITH_ROLE)


def downgrade() -> None:
    op.execute(_revision_0056_function())
    op.execute(
        "DROP FUNCTION IF EXISTS provision_org_workspace(text, uuid, text, text, timestamptz)"
    )
    op.execute("ALTER TABLE user_tenant_membership DROP COLUMN IF EXISTS authority_at")
