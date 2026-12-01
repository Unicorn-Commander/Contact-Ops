# REPORT task 9e809718 (CO-OWNER-REPLAY-1 + CO-PLAN-REPLAY-1)
Corporal Qwen. Branch agent/corporal-qwen/9e809718, base main (1281372).

## ITEM 1 CO-OWNER-REPLAY-1 (commit 990dff3)
Finding on main: provisioning.py:409-420 (existing-tenant branch of
create_workspace) called admit_member(role="admin", at=caller.issued_at) on every
repeat POST; org_membership.py:199-233 re-promotes active members and re-activates
removed/ended_claim rows when at > watermark; Ops-Center re-sends with a fresh
token per plan change (OC #832), so removed/demoted owners returned as active admins.
Change: that branch is now create-only (provisioning.py:414-452): SELECT 1 ... FOR
UPDATE for (owner, tenant); a row in ANY status writes nothing and logs
provisioning_owner_unchanged (tenant_id + ops_center_org_id only, no subject, no
token); only no-row calls admit_member as before. admit_member and the create
branch untouched; docstrings updated (provisioning.py:320-336, test module header).
Tests (backend/tests/test_provisioning_workspaces.py, same harness: real Postgres,
httpx ASGITransport): (a) test_a_removed_owner_stays_removed_on_a_repeat_post,
(b) test_a_demoted_owner_stays_a_member_on_a_repeat_post, (c)
test_a_repeat_post_for_an_untouched_owner_changes_nothing, (d)
test_an_adopted_tenant_admits_an_owner_with_no_row; the old
test_the_owner_named_by_ops_center_is_admin_even_if_member_here (it asserted the
bug) is now test_an_existing_member_owner_is_not_repromoted_by_a_resend.
pytest: 37 passed (that file); 226 passed (guard, members, admission, org_tenancy, p4, workspaces).
## ITEM 2 CO-PLAN-REPLAY-1: Left for Kit, no code change
A column exists but storing is blocked, so per "do not work around a guard":
tenants.plan_tier (models/__init__.py:50; 0041_tenant_plan_tier.py:31-38) is the
billing tier, CHECK-pinned to free/pro/enterprise; Ops-Center sends other names
(repo fixtures send "team", which the CHECK rejects). Sole sanctioned writer:
billing/plan_admin.set_tenant_plan_tier, BYPASSRLS admin DSN only
(plan_admin.py:15-24, 296-302); writing plan_tier from the provisioning app-role
session would bypass that self-upgrade guard and its audit event. No entitlements
column exists in any migration; storing it needs a forbidden migration. Live read
of Ops-Center entitlements: services/control_plane_admission.py:88 (_read,
GET <url>?org_id=), :238 admit_from_control_plane, parsed at :82-83.
Aaron/Kit to decide: map Ops-Center plan_tier onto free/pro/enterprise (via which writer), and whether entitlements need storage at all.
## Verification
uv venv py3.12 + repo requirements; scratch PostgreSQL 16.15 (pixeltable-pgserver, contrib
via PGXS), Unix socket only, UTC, DB contact_ops_test. Full backend pytest: 1936 passed;
8 failed + 19 errors, all environmental and identical on clean main (docker-based
test_migrations/test_current_graph_projection, torch-based test_voice_extractor,
2 role tests failing on main too). check_fixture_addresses: clean.
