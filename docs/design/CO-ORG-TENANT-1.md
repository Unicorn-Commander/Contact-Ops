# CO-ORG-TENANT-1: one shared workspace per customer organization, plan read from Ops-Center

**Date**: 2026-12-08
**Status**: Proposed (DESIGN ONLY, no code, no migration in this PR)
**Task**: 433fc3de (PO 1e3418fd), filed by Kit (FINISHER-226) on Aaron's go in CLFB-1208F-5 item 2
**Author**: Claude Opus (agent), for Aaron to ratify
**Base measured**: `main` at `a6f8d59` (2026-12-08)

Every claim below is tagged:

- **MEASURED (path:line)**: read in this checkout at `a6f8d59`. Paths are relative to `backend/` unless they start with `frontend/` or `docs/`.
- **ASSUMED**: not verifiable from this checkout (production state, Ops-Center or Customer-Ops code, Keycloak config). Each one names what would confirm it.

---

## 0. Summary

The 2026-11-14 gap statement is **partly stale**. Since then, main has grown most of the plumbing for org tenancy, all of it **dormant behind flags**:

- F5 claim onboarding: a sign-in whose token carries an Ops-Center org id claim creates or joins the tenant that org owns (`tenants.ops_center_org_id`, migration 0054). Dormant while `OPS_CENTER_ORG_ID_CLAIM` is empty.
- Contract D: Ops-Center can create an org tenant, set its state and remove members through `/api/v1/provisioning/workspaces`, and members are admitted at sign-in from Ops-Center's `GET /api/v1/entitlements`. Dormant while `PROVISIONING_ENABLED` is off.

What is still missing is the part this task names. (a) The tenant **plan never follows the org plan**: every org tenant is registered as `free` and nothing reads the plan Ops-Center sends. (b) A member's first sign-in **cannot create** the org tenant from the entitlements answer. Admission only joins tenants that already exist. (c) The org claim check **ends** a membership when a two-org person's token names the other org. (d) MCP connector tokens with no `tenant_id` claim land in the person's `is_default` workspace, which is their personal one if it came first. (e) Garage storage for new tenants stays off in production.

The design closes those five gaps with one new flag, `ORG_TENANT_FROM_ENTITLEMENTS` (default off). The tenant id is the Ops-Center org id. A sign-in path mirrors Customer-Ops `provisionEntitledOrgWorkspace`. The plan comes from the entitlements answer and from Ops-Center's provisioning re-send, written only through a DEFINER function dated by authority time. No RLS policy changes. Existing personal tenants move only by an opt-in, reversible merge.

---

## 1. Current state, with evidence

### 1.1 Re-check of the 2026-11-14 claims

| # | 2026-11-14 claim | Holds on `a6f8d59`? | Evidence |
|---|---|---|---|
| C1 | First sign-in makes a PERSONAL tenant on the free plan (`_provision_personal_workspace`) | **Holds** when no org claim is configured. | MEASURED: `contact_ops/api/auth.py:404` calls `_provision_personal_workspace` (defined `auth.py:947-965`, SQL `provision_personal_workspace`). The Lago customer is registered `plan_tier="free"` at `auth.py:561-565`. The org branch only runs when `_ops_center_org_id` returns a UUID (`auth.py:371-380`), and that returns None while `OPS_CENTER_ORG_ID_CLAIM` is empty (`auth.py:587-589`, default `""` at `core/config.py:143`). |
| C2 | Nothing reads Ops-Center (no Ops-Center / `UC_ENTITLEMENTS` reference) | **No longer holds in code; ASSUMED still true in production.** | MEASURED: `services/control_plane_admission.py:238-290` reads `GET <OPS_CENTER_ENTITLEMENTS_URL>?org_id=` with the person's bearer, called from `middleware/jwt_validation.py:670-675`. The receiver for Ops-Center pushes is `api/provisioning.py:318-783`. Both are off by default: `PROVISIONING_ENABLED=False`, `OPS_CENTER_ENTITLEMENTS_URL=""` (`core/config.py:176,184`). `UC_ENTITLEMENTS` appears nowhere (MEASURED by grep). ASSUMED: production `.env` leaves both off (no production access from this task). |
| C3 | A paying org stays on the free rung until an operator sets the plan by hand (`billing/plan_admin.py`) | **Holds.** | MEASURED: the only runtime writers of `tenants.plan_tier` are the operator CLI and the Lago webhook (`billing/plan_admin.py:1-13`). The org setup step registers billing as `free` (`api/auth.py:863`). The provisioning POST accepts `plan_tier` and `entitlements` (`api/provisioning.py:242-243`) and never uses them. PATCH says "Plan fields are accepted and not applied here" (`api/provisioning.py:549`). |
| C3a | ...so bulk import, connector sync, duplicate finding and enrichment are denied | **Partly stale.** | MEASURED: CSV/vCard import is deliberately FREE (`mcp/entitlement.py:62-66`). Connector routes have no entitlement check (grep of `api/connectors.py` for `check_entitlement` / `tier` finds none). Deterministic dedup is free and ML dedup `propose_merge` is pro (`mcp/entitlement.py:51-61`). Enrichment `infer_orgs_from_email_domains` is pro (`mcp/entitlement.py:54`). Denial happens only with `ENTITLEMENT_ENFORCED=True` (default False, `core/config.py:229`; shadow branch `mcp/entitlement.py:147-156`). ASSUMED: production value of `ENTITLEMENT_ENFORCED` unknown. |
| C4 | A five-person team gets five personal books; sharing needs a manual `grant_workspace_access` | **Holds** while the org claim and provisioning are off (the defaults). | MEASURED: `mcp/tools/tenancy.py:604` (`grant_workspace_access`). Personal path as C1. |
| C5 | Both paid plans carry `contact_ops_access` in Ops-Center `tier_features` | **ASSUMED** (Ops-Center data). | Contact-Ops admits on exactly that key: `FEATURE_KEY = "contact_ops_access"` (`services/control_plane_admission.py:58`). |
| C6 | `GARAGE_AUTO_PROVISION` is off on production | **Holds in code default; ASSUMED in production.** | MEASURED: default False (`core/config.py:395`). The org setup step skips storage when it is off and says so (`api/auth.py:830-838`). |
| C7 | Production totals: 6 tenants, 7 memberships | **ASSUMED, not re-measured.** | No production access in this task. Migration 0054's docstring mentions "8 rows that are all NULL" at its own build time (`alembic/versions/0054_tenant_ops_center_org.py:28`). That is a later count, so C7 is already out of date. |

### 1.2 What exists now (dormant), by layer

**Schema**
- `tenants.ops_center_org_id uuid NULL`, with a partial UNIQUE index (one org, one tenant). CHECK `ops_center_org_id IS NULL OR kind <> 'personal'`. `tenant_kind` gains `organization`. MEASURED `alembic/versions/0054_tenant_ops_center_org.py:56-73`. Python enum: `models/enums.py:87-93`.
- Tenant id is `uuidv7_generate()` by default (`alembic/versions/0002_tenancy_tables.py:23`). `provision_org_workspace` inserts without an id, so **an org tenant's id is NOT the org id today** (MEASURED `0054:163-172`).
- Setup stamps `org_storage_ready_at`, `org_billing_ready_at` (migration 0055; used at `api/auth.py:716`, `:877-888`).
- Membership status `ended_claim` with `claim_ended_at` (0056), `authority_at` (0057), and `removed` (0059). `tenants.provisioning_state` is `active|suspended|archived` and `user_is_active_member` treats a suspended or archived tenant as no membership (0059 docstring lines 10-25).
- `provisioning_jti` (0058), `provisioning_admission` (0060). `ops_center_org_tenants()` (`0060:62-76`).

**Sign-in**
- `POST /api/auth/onboard` (`api/auth.py:299-572`): personal path, or org path `_onboard_into_org` (`auth.py:603-815`) when the org claim is configured and present. The org path is resumable: storage and billing steps are stamped, it answers `503 SETUP_PENDING` until they are done (`auth.py:749-776`), then writes the Keycloak `tenant_id`/`tenant_slug` attributes (`auth.py:789-806`).
- Admission at sign-in (`services/control_plane_admission.py`): once per new person token (`_claim_token`, `:111-135`), it lists every org tenant here (capped at `PROVISIONING_ADMISSION_MAX_ORGS=25`, `:138-159`; `core/config.py:193`). It asks Ops-Center once per org (`:88-108`, `:257-265`) and admits where the answer names that org, has a role and lists `contact_ops_access` (`:73-85`). It **never creates a tenant**: MEASURED by test name `tests/test_provisioning_admission.py:227` `test_an_org_with_no_tenant_here_creates_nothing`.
- Org claim check GATE-198 b (`middleware/jwt_validation.py:1000-1160`). A person token to an org tenant must carry that org's id. A token naming **another** org **ends** the membership as `ended_claim` (`:1012-1016`).

**Control plane (contract D)**
- `POST /api/v1/provisioning/workspaces` creates or adopts the org tenant, and the owner becomes admin (`api/provisioning.py:318-504`). Ops-Center "re-sends it on every plan change with a fresh token" (`api/provisioning.py:414-417`), but `plan_tier` is ignored.
- `PATCH .../{id}` sets `provisioning_state` (`:555-631`). `DELETE .../{id}/members/{subject}` removes a member, with a last-admin guard (`:645-783`).
- Service lookup `GET /api/service/ops-center-orgs/{org_id}/tenant` (`api/org_tenancy.py:159-182`).

**Plan and billing**
- Ladder: `free=0, pro=1, enterprise=2` (`mcp/entitlement.py:43`). The tier is read per call from `tenants.plan_tier` and falls back to free when unreadable (`mcp/entitlement.py:105-119`).
- Writers: `set_tenant_plan_tier` on the BYPASSRLS admin DSN, with an audit event `tenant.plan_tier_change` (`billing/plan_admin.py:239-323`). The Lago webhook maps `external_customer_id` to a tenant id (`api/webhooks.py:682-685`).
- Known gap the plan_admin docstring records: the `tenants_modify` policy lets an app-role session UPDATE its own `plan_tier` (`billing/plan_admin.py:15-20`).

**Workspace choice**
- `POST /api/auth/switch-workspace` (`api/auth.py:135-296`) writes the Keycloak `tenant_id` attribute after a membership check. UI: `frontend/src/components/domain/TenantSwitcher.tsx`.
- A tenant-less person token is resolved by `_select_human_tenant`: one active membership, else the single `is_default` one, else `tenant_ambiguous` (`middleware/jwt_validation.py:2037-2062`).
- `provision_org_workspace` sets `is_default = NOT v_has_default` (`0054:126-138`, `:181-193`). An org joined **after** a personal tenant is therefore not default.

### 1.3 Customer-Ops reference: not read (blocker)

The task names Customer-Ops `provisionEntitledOrgWorkspace` in `backend/src/common/workspace/workspace-provisioning.service.ts` as the reference. **I could not read it.** The Forgejo raw URL redirects to `/user/login` (HTTP 303), `git ls-remote` asks for credentials, and this jail has none. I did not work around that.

The entitlements response shape below therefore comes from what **Contact-Ops already consumes** and from its own test fixture, not from Customer-Ops:

- MEASURED consumer (`services/control_plane_admission.py:73-85`): it reads `answer.org_id` (UUID string), `answer.role` (string; `owner|admin` maps to admin, any other non-empty value to member, `core/ops_center.py:47-55`) and `answer.entitlements` (list of strings, must contain `contact_ops_access`).
- MEASURED fixture (`tests/test_provisioning_admission.py:74-81`, `:93`): `{"org_id", "org_name", "tier", "role", "entitlements"}`, with `"tier": "team"` in the fixture. A non-member gets `{"org_id": null, "role": null, "entitlements": []}`.
- ASSUMED: `tier` is the Ops-Center plan code and the field the plan sync reads. ASSUMED: calling without `?org_id=` returns the person's current org (the Customer-Ops pattern per the task text). **Both must be confirmed against `provisionEntitledOrgWorkspace` before implementation (step R0 in section 10).** The design invents no other field.

---

## 2. Tenancy model

### 2.1 Two kinds, one table

| | Personal tenant | Organization tenant |
|---|---|---|
| `tenants.kind` | `personal` | `organization` (MEASURED `models/enums.py:93`) |
| Owner of the data | the person | the Ops-Center organization |
| `ops_center_org_id` | NULL, enforced by CHECK (MEASURED `0054:67-72`) | the org id, UNIQUE (MEASURED `0054:60-66`) |
| `id` | uuidv7 (unchanged) | **the Ops-Center org id** for tenants created after this ships (new; section 2.3) |
| Created by | `provision_personal_workspace` at first sign-in, when the person is not entitled through an org | Ops-Center POST (contract D), or the first entitled member's sign-in (new path, section 3) |
| Plan | `free` until Lago or an operator moves it (unchanged) | follows the org plan from Ops-Center (section 4) |
| Membership | the person (admin), plus manual grants | everyone Ops-Center lists with `contact_ops_access`, with the role Ops-Center gives |
| Lifetime | the person's | the org's: Ops-Center `suspended`/`archived` state applies (MEASURED `api/provisioning.py:555-631`) |

### 2.2 One person in both: default and switcher

Rules:

1. **Free person, no entitled org**: exactly today's personal workspace. Nothing new runs for them, apart from one entitlements read per new token while the flag is on (section 3).
2. **Entitled person with no workspace yet** (org-first): the org tenant is created or joined and is their `is_default`. **No personal tenant is created.** That is the five-books bug.
3. **Person who already has a personal tenant and then becomes entitled**: they join the org tenant. `is_default` stays on the personal tenant (today's rule, MEASURED `0054:126-136`), and the page offers the switcher. Nobody's default silently moves.
4. **Person in two entitled orgs**: two org memberships. The default is whichever was first. Switching is explicit.
5. **Switching**: the existing `TenantSwitcher` calls `POST /api/auth/switch-workspace` (MEASURED `api/auth.py:135-296`). New: a "Make this my default" action that moves `is_default` (one DEFINER function, `set_default_workspace(uc_uid, tenant_id)`, that checks active membership). This matters for MCP connectors (section 6), which have no switcher.

### 2.3 Id scheme

**Proposal: new org tenants get `tenants.id = ops_center_org_id = <Ops-Center org UUID>`.** Both columns stay. `ops_center_org_id` remains the only lookup key (every existing function matches on it, MEASURED `0054:103-105`, `:211-216`, `0060:68-74`). The id equality is a convenience that matches Project-Ops, Email-Ops and Customer-Ops ("workspace id = org id", per the task text, ASSUMED for those apps).

- Collisions: the PK rejects a duplicate. Personal ids are uuidv7 (`0002:23`). Ops-Center ids are ASSUMED v4, so a collision is practically impossible, and on a collision the function falls back to a generated id and logs `org_tenant_id_fallback`.
- Existing org tenants (created under 0054 with uuidv7 ids, if any exist in production; ASSUMED zero because the claim is off) **keep their id**. Re-keying a tenant id touches every FK and the Qdrant/FalkorDB/Garage names, and nothing needs it, since lookups use `ops_center_org_id`.
- Slug, `qdrant_namespace`, `garage_bucket_prefix` and `graph_name` still derive from the slug (MEASURED `0054:161-171`), not the id. Nothing else changes.
- Implementation: a new `provision_org_workspace` overload passes `id => p_org_id` in the INSERT. That is the only migration change in this design apart from section 4.4. It is listed here, not shipped.

---

## 3. Sign-in flow

### 3.1 Flags involved

| Flag | Default | Role in this design |
|---|---|---|
| `ORG_TENANT_FROM_ENTITLEMENTS` (new) | `False` | Turns on the entitled-org path below. Requires `PROVISIONING_ENABLED`, `OPS_CENTER_ENTITLEMENTS_URL` and a non-empty `OPS_CENTER_ALLOWED_HOSTS`. Refuses to start the path otherwise (one boot log line, as `main.py:316-318` does today). |
| `PROVISIONING_ENABLED` | `False` (MEASURED `core/config.py:176`) | Contract D routes and admission. Must be on. |
| `OPS_CENTER_ENTITLEMENTS_URL`, `OPS_CENTER_ALLOWED_HOSTS` | empty (MEASURED `:184`, `:191`) | Where the person's bearer may go. The allow-list check is reused as is (MEASURED `services/control_plane_admission.py:195-235`). |
| `MEMBERSHIP_GATE_ENFORCED` | `False` (MEASURED `:218`) | See 3.4: org tenants are gated by membership **regardless** of this flag once the new flag is on. |
| `ENTITLEMENT_ENFORCED` | `False` (MEASURED `:229`) | Decides whether a free plan actually blocks pro tools. Plan sync is useful in shadow too (it removes false `entitlement_would_deny` lines for paying orgs). |
| `OPS_CENTER_ORG_ID_CLAIM` | empty (MEASURED `:143`) | **Stays empty under this design** (see 3.5 and open question Q3). |

### 3.2 Browser first sign-in, step by step

1. The SPA signs in with Keycloak and gets a person token. A new user's token has no `tenant_id` and may reach only `POST /api/auth/onboard` (MEASURED `middleware/jwt_validation.py:274-281`, `:503-507`).
2. The middleware verifies the token in full. Admission runs once per new token (MEASURED `:670-675`). Unchanged: it refreshes memberships of org tenants that already exist.
3. `onboard` (Keycloak issuer only, MEASURED `api/auth.py:350-354`) resolves `uc_uid` and, **new with the flag on**, calls `entitled_org(token)`:
   - `GET <OPS_CENTER_ENTITLEMENTS_URL>` with the person's own bearer, **no `org_id` parameter** (ASSUMED Customer-Ops semantics: "the caller's current org"). Same client settings as admission: allow-listed host, `follow_redirects=False`, `OPS_CENTER_ENTITLEMENTS_TIMEOUT_SECONDS` (default 3.0, MEASURED `core/config.py:185`).
   - Outcome **ENTITLED**: 200, a UUID `org_id`, a non-empty `role`, and `contact_ops_access` in `entitlements`.
   - Outcome **NOT_ENTITLED**: 200 with a null `org_id`, or an org without `contact_ops_access`.
   - Outcome **UNAVAILABLE**: transport error, timeout, non-200, or bad JSON.
4. ENTITLED: `provision_org_workspace(uc_uid, org_id, org_name, mapped_role, token_iat)` (the existing DEFINER function, MEASURED `api/auth.py:684-698`; new id rule per 2.3). It creates the tenant if missing, and the creator's role is Ops-Center's role, never "first signer is admin" (MEASURED `auth.py:614-621`). Then **plan sync** from `answer.tier` (section 4), then the existing resumable storage and billing setup (`auth.py:749-776`, billing registered with the **synced** tier instead of the literal `"free"` at `auth.py:863`). Then the Keycloak attribute write (`auth.py:789-806`). Audit: `tenant.onboard` with `mechanism="ops-center-entitlements-create"|"...-join"` (extends `auth.py:738-747`).
5. NOT_ENTITLED: today's personal path, unchanged (`auth.py:382-572`).
6. UNAVAILABLE:
   - Person **already has an active membership**: return it, unchanged (today's idempotent replay, `auth.py:439-488`). Their personal data is never behind Ops-Center.
   - Person **has no membership at all**: answer `503 {code: "ENTITLEMENTS_UNAVAILABLE", retryable: true, retry_after_ms}`, and create nothing. The page retries three times with backoff, then offers "Continue with a personal workspace", which calls `onboard?personal=1`, the existing personal path. This keeps two promises: no org-first user gets a stray personal book because Ops-Center blinked, and nobody is locked out.
7. The SPA silently re-authenticates and the token now names the tenant.

### 3.3 Returning sign-in

- New token: admission (step 2) re-reads each existing org tenant the person could belong to and refreshes role and active status (MEASURED behaviour, unchanged). **New**: when the flag is on, the same pass also runs `entitled_org(token)` once. If it names an org that has **no tenant here yet**, it does not create the tenant inside middleware (no writes beyond membership in the request path). It sets a response header `X-Contact-Ops-Org-Available: 1`, and the page calls `onboard?setup_check=1` (MEASURED existing flag, `auth.py:331-336`), which runs step 4 without switching the person.
- **Plan refresh**: admission already has each org answer. When an answer's `tier` maps to a different plan, it calls the plan writer (section 4.4). Cost: zero extra reads.
- Fix in the same change: the admission scan asks about **every** org tenant in the deployment (`ops_center_org_tenants()`, MEASURED `0060:62-76`), capped at 25 (`control_plane_admission.py:154-158`). At 26 org tenants, a member of the 26th is never admitted. Under the new flag, the scan uses only (a) org tenants where the person already has a row, plus (b) the org named by the no-`org_id` read. That is one or two reads per token instead of up to 25.

### 3.4 Membership gate

- Today, a person token whose `tenant_id` claim names a tenant is served even without an active membership while `MEMBERSHIP_GATE_ENFORCED` is off (MEASURED `core/database.py:190-199`). The only exceptions are org tenants under the claim check (MEASURED `jwt_validation.py:695-711`) and PATs (`:1585-1599`).
- **New rule with the flag on**: for any tenant with `kind = 'organization'`, the middleware requires `user_is_active_member` (which already refuses suspended and archived tenants, 0059), whatever `MEMBERSHIP_GATE_ENFORCED` says. That makes Ops-Center's member removal (`DELETE`, MEASURED `api/provisioning.py:645-783`) effective on the next request even before the global gate is flipped. Personal tenants keep today's behaviour until `MEMBERSHIP_GATE_ENFORCED` is flipped on its own schedule.
- A failed membership read is `503`, never a pass (existing posture, `jwt_validation.py:695-697`).

### 3.5 Org claim check (GATE-198 b) and two orgs

With `OPS_CENTER_ORG_ID_CLAIM` set, a token naming org B that is used on org A's tenant **ends** the person's membership of A (MEASURED `jwt_validation.py:1012-1016`). A Keycloak token carries one active org. So a person in two orgs who switches to A while Keycloak still says B loses A. That conflicts with "a user in two orgs".

The design therefore keeps the claim **unset** and makes the **membership row**, maintained from Ops-Center answers (admission) and pushes (DELETE, PATCH), the authority. That is the contract D model already built. If Aaron wants the claim kept (Q3), the minimum change is: claim names another org means **refuse only, never end**, when the person holds an active row in both tenants.

### 3.6 Ops-Center unreachable: behaviour table

| Situation | Result | Why |
|---|---|---|
| New person, no membership, Ops-Center down | 503 retryable, then an explicit personal fallback | never silently create the wrong kind; never lock out |
| Existing member of an org tenant, new token, Ops-Center down | Served on the existing active row and the **cached** plan | admission "changes nothing" on failure (MEASURED `control_plane_admission.py:30-33`, test `test_ops_center_down_changes_nothing` at `tests/test_provisioning_admission.py:248`) |
| Cached plan older than `ORG_PLAN_GRACE_SECONDS` (new, default 259200 = 72 h) with every read failing since | **Effective tier for gating drops to `free`**; the stored `plan_tier` is not rewritten; log `org_plan_stale_fail_closed` | fail closed for paid features, never free-for-all |
| Personal tenant, Ops-Center down | Unaffected | personal path never calls Ops-Center |
| Any Ops-Center failure | Never raises a tier, never removes a member, never ends a membership | removal only through DELETE (MEASURED `control_plane_admission.py:30-31`) |

---

## 4. Plan sync

### 4.1 Sources and when they are read

| Source | When | Exists today? |
|---|---|---|
| Sign-in entitlements answer `tier` | first request of every new person token, through admission (MEASURED `jwt_validation.py:670-675`), plus onboard step 4 | the read exists; **the plan is not used** |
| Ops-Center `POST /api/v1/provisioning/workspaces` with `plan_tier` | "re-sent on every plan change" (MEASURED comment `api/provisioning.py:414-417`) | the route exists; **`plan_tier` is ignored** (MEASURED `:242`) |
| Ops-Center `PATCH .../{id}` with `state` | suspend, archive, restore | exists, applied (MEASURED `:555-631`) |
| Lago webhook | subscription events (MEASURED `api/webhooks.py`) | exists; **keyed by tenant id = Lago external customer** (`:682-685`) |
| An Ops-Center webhook to Contact-Ops other than contract D | none | MEASURED: no such route (routers in `main.py` include only `org_tenancy_router`, `provisioning_router` and the Lago webhook for this purpose) |

**Cache**: `tenants.plan_tier` is the cache (read per gated call, MEASURED `mcp/entitlement.py:105-119`). A new `tenants.plan_synced_at timestamptz` records the last successful Ops-Center confirmation. No in-process cache, so every worker sees the same value.

**TTL**: no timer-driven re-read. The plan refreshes whenever any member's new token is seen (Keycloak access tokens are short-lived, so this is at least hourly for an active org; ASSUMED token lifetime) and immediately on Ops-Center's POST re-send. The **grace** in 3.6 bounds staleness for an org nobody signs in to while Ops-Center is unreachable.

### 4.2 Tier mapping

Ops-Center tier codes (fixture: `team`, MEASURED `tests/test_provisioning_admission.py:78`; the real list is ASSUMED) map to the Contact-Ops ladder `free|pro|enterprise` (MEASURED `mcp/entitlement.py:43`) through a literal table in `billing/catalog.py`, next to `tier_for_lago_plan_code` (MEASURED `billing/catalog.py:130-142`). Its posture is copied: **an unknown code changes nothing and logs `org_plan_code_unknown`**. Proposed table (Q2):

| Ops-Center tier | `contact_ops_access` | Contact-Ops `plan_tier` |
|---|---|---|
| any | absent | not admitted; the plan is not touched |
| free / trial | present | `free` |
| starter, team, professional | present | `pro` |
| enterprise | present | `enterprise` |

### 4.3 Who wins: Ops-Center or Lago

For `kind='organization'`, **Ops-Center is the only plan authority**. The Lago webhook, when it maps to an org tenant, logs `lago_plan_ignored_org_tenant` and makes no change. Personal tenants keep Lago and CLI exactly as today. The operator CLI can still override an org tenant (incident lever), and the next Ops-Center confirmation reasserts the Ops-Center plan, which is logged.

### 4.4 Writing the plan safely

`set_tenant_plan_tier` needs the BYPASSRLS admin DSN (MEASURED `billing/plan_admin.py:296-302`). The request path must not hold that. New DEFINER function (implementation PR, not here):

```
set_org_plan_from_ops_center(p_org_id uuid, p_tier text, p_authority_at timestamptz)
  -> TABLE (tenant_id uuid, before text, after text, changed boolean)
```

- Matches on `ops_center_org_id` only and `kind <> 'personal'`. A personal tenant can never be moved by it.
- `p_tier IN ('free','pro','enterprise')`, else no change.
- Dated: a new `tenants.plan_authority_at`. It changes only when `p_authority_at > plan_authority_at`. The authority time is the token `iat` (POST) or the read's send time (admission, the same rule as `authority_at` in `control_plane_admission.py:19-22`), so a late, older answer never reverts a newer plan.
- Writes `action_event` `tenant.plan_tier_change` with `actor={"sub":"ops-center"}`, `source` `ops-center-entitlements` or `ops-center-provisioning`, before/after, and evidence `{ops_center_org_id, ops_center_tier, authority_at}`, in the same transaction (the same audit shape as `plan_admin.py:26-30`).
- `EXECUTE` revoked from PUBLIC and granted to `contact_ops_app` only (the 0054 pattern, `0054:200-204`).
- Same change: `REVOKE UPDATE (plan_tier, plan_authority_at, plan_synced_at) ON tenants FROM contact_ops_app`, which closes the self-upgrade path `plan_admin.py:15-20` documents. The DEFINER function and the admin DSN remain the only writers.

### 4.5 Upgrade, downgrade, cancel

| Event | Contact-Ops effect | Data |
|---|---|---|
| Upgrade (e.g. team to enterprise) | `plan_tier` rises on the next confirmation. Pro and enterprise tools open on the next call (no cache to flush). | unchanged |
| Downgrade to a lower paid tier or free | `plan_tier` falls. Pro tools return `ENTITLEMENT_REQUIRED` when enforced (MEASURED `mcp/entitlement.py:165-171`; REST 402 at `api/people.py:111`). Over the free `max_contacts` cap (1000 placeholder, MEASURED `billing/catalog.py:81`), existing rows stay readable and editable; only the quota check on pro tools blocks (MEASURED `billing/quota.py:46-48`). | **kept**: nothing deleted, archived or hidden |
| `contact_ops_access` removed from the org's plan | Admission stops refreshing. Members are **not** removed by a negative answer (MEASURED `control_plane_admission.py:30-31`). Ops-Center is expected to PATCH `suspended`, which refuses member requests (MEASURED `api/provisioning.py:561-562`). | kept |
| Cancel | Ops-Center PATCH `archived`, which refuses every request (MEASURED `:561-562`). An export window, retention class and then an `offboard_tenant` job are a separate decision (Q5). | kept until offboard |
| Re-subscribe | PATCH `active` restores (MEASURED `:565`). Plan re-syncs. | intact |

Personal tenants are never touched by any of the above.

---

## 5. RLS

### 5.1 Every tenant-keyed policy family

All policies key on one of three things: the `app.tenant_id` GUC through `current_tenant_id()` (MEASURED definition `alembic/versions/0015_rls_policies_hipaa_triggers_etag.py:116-118`), a parent row that is itself tenant-scoped, or the `app.uc_uid` GUC. RLS is enabled and forced per table (MEASURED e.g. `0015:127-128`).

| Family | Tables | Predicate (shape) | Where |
|---|---|---|---|
| Tenant row | `tenants` | `id = current_tenant_id() OR parent_tenant_id = current_tenant_id()`, plus a SELECT branch for the caller's own memberships by `app.uc_uid` | MEASURED `0015:131-138`, `0035:78-99` |
| Identity owner | `persons`, `organizations` | owner `canonical_owner_tenant_id = current_tenant_id()`, OR a membership/ACL branch gated by `current_tenant_isolation() <> 'strict'`, with two RESTRICTIVE strict fences | MEASURED `0015:142-189`, `0036:7-31`, `0036:121-133` |
| Parent-scoped children | `emails`, `phones`, `postal_addresses`, `identifiers`, `im_handles`, `urls`, `person_org_role`, `photos`, `voice_samples`, `voice_fingerprints`, `person_alias`, `organization_alias`, `person_names` | parent-visibility EXISTS plus a RESTRICTIVE parent fence | MEASURED `0015:195-215`, `0033:54-57`, `0036:143-170`; `person_names` in `0050` |
| Plain tenant equality | `media_assets`, `facts`, `interactions`, `consent_records`, `action_event` (plus `ae_audit_insert`), `merge_history`, `data_intel_link`, `graph_sync_outbox`, `sources`, `tags`, `topics`, `tenant_keys`, `import_jobs`, `merge_candidates`, `connector_configs`, `connector_runs`, `crisis_ops_entity_link`, `notes`, `graph_sync_dlq`, `agent_suppression_rules`, `agent_registry`, `agent_calibration`, `circuit_breaker_ack`, `acl_grant`, `voice_consent`, `carddav_app_passwords`, `personal_access_tokens`, the six federation link tables | `tenant_id = current_tenant_id()` | MEASURED `0015:217-241`, `0033:51,66-75`, `0020:67-84`, `0030:66-80`, `0028:34-44`, `0027:17-24,55-64`, `0029`, `0026`, `0046:38-75`, `0021`, `0018`, `0023:166-181`, `0019`, `0031` |
| Tenant-visibility relations | `person_person_relation`, `org_org_relation` | tenant equality on `tenant_visibility` (design rule) | MEASURED table list `0015:32-34`; policy files `0015`, `0036` docstring `:33-36` |
| Membership-in-tenant | `person_tenant_membership`, `organization_tenant_membership`, `field_provenance` | tenant equality | MEASURED `0015:41-42`, `0015:36` |
| Person-keyed | `user_tenant_membership` | `tenant_id = current_tenant_id()`, OR the caller's own rows by `app.uc_uid` | MEASURED `0035:58-71` |
| Person-keyed | `provisioning_admission` | `user_uc_uid = app.uc_uid` | MEASURED `0060:49-58` |

The table names come from `CREATE POLICY` and `ENABLE/FORCE ROW LEVEL SECURITY` across the 21 migration files that create policies (MEASURED by grep at `a6f8d59`). I could **not** dump `pg_policies` from a migrated database: the scratch Postgres 16 from `pgserver` (and the PG 18 `pixeltable-pgserver`) ships without the contrib extensions migration 0001 creates (`pgcrypto`, `pg_trgm`, `btree_gin`, `btree_gist`, `unaccent`, `citext`, `fuzzystrmatch`), so `alembic upgrade head` stopped at `CREATE EXTENSION pgcrypto`. The live list is therefore an implementation-PR check (T-RLS-0, section 9).

### 5.2 Proof that an org tenant needs no policy change

1. **No policy reads tenant kind, org id, plan or provisioning state.** MEASURED: a scan of every `CREATE POLICY` body in `alembic/versions/*.py` (f-string loops included, since the scan reads the source text) for `kind`, `ops_center`, `provisioning_state` or `plan_tier` returns **0 matches**. The only `'personal'` references in migrations are inside DEFINER functions (`0040:150`, `0054:215`, `0060:71`), not policies.
2. **Every predicate compares a row's tenant column with the session's bound tenant id.** An org tenant is a `tenants` row with a UUID id like any other. Binding happens through the same `bind_session_context` (MEASURED `core/database.py:184`). Whether that UUID equals an Ops-Center org id (2.3) is invisible to RLS.
3. **Isolation mode**: org tenants are created `isolation_mode='standard'`, `hipaa_mode=false` (MEASURED `0054:168-169`). That is the same as personal tenants, so the 0036 gates and fences evaluate identically.
4. **Cross-org isolation is already covered by test** `test_org_a_member_cannot_read_or_write_org_b_tenant` (MEASURED `tests/test_ops_center_org_tenancy.py:433`) and `test_two_orgs_never_share_a_tenant` (`:370`).
5. **What does change is outside RLS**: the gate that decides **which** tenant a session binds (sections 3.4 and 6) and the column-level `REVOKE UPDATE` on plan columns (4.4). Neither is a policy.

Conclusion: **no RLS policy change.** One grant change (4.4) and new DEFINER functions (2.3, 2.2, 4.4), each with `REVOKE ALL FROM PUBLIC` and `GRANT EXECUTE TO contact_ops_app`, and each listed in the `test_org_functions_*` grant tests (pattern MEASURED `tests/test_ops_center_org_tenancy.py:490-548`).

---

## 6. MCP, PAT and service callers

| Credential | Which tenant it lands in today | Under this design |
|---|---|---|
| Browser token (`contact-ops-app`) | the `tenant_id` claim from the Keycloak user attribute (mapper per `docs/KEYCLOAK_CLIENTS.md:137`), last written by onboard or switch | unchanged. The org is reached by onboard step 4 or the switcher. |
| MCP OAuth token (`contact-ops-mcp`) with a `tenant_id` claim | the same Keycloak attribute (mappers "same as contact-ops-mcp", `docs/KEYCLOAK_CLIENTS.md:185`), so **whatever workspace the person last chose in the browser** | unchanged. Documented for users: "your AI works in the workspace you last picked". |
| MCP connector token **without** a `tenant_id` claim | resolver `_select_human_tenant`: one active membership, else the single `is_default`, else 403 `tenant_ambiguous` (MEASURED `jwt_validation.py:2037-2062`) | an org-first user's default **is** the org (2.2 rule 2). A personal-first user who joined an org gets the personal tenant until they press "Make this my default" (2.2 rule 5). Never a silent pick. |
| PAT (`co_pat_...`) | fixed at mint to the minting session's tenant (MEASURED `mcp/tools/personal_access_tokens.py:85`). Every use re-checks the owner's active membership there (MEASURED `jwt_validation.py:1585-1599`). | unchanged. A PAT minted in the org tenant dies when Ops-Center removes the member or suspends or archives the org (0059 predicate). A PAT never follows a switch. |
| Brigade token | `workspace_id` claim only (MEASURED `jwt_validation.py:1441-1443`) | unchanged. Brigade sends the Contact-Ops tenant id, which for new org tenants equals the org id (2.3), so Brigade no longer needs the service lookup for those. |
| Ops-Center control plane | HS256 service token on `/api/v1/provisioning/*` only (MEASURED `api/provisioning.py:1-29`) | unchanged; the POST now also applies `plan_tier` (4.4). |
| Suite service lookup | `GET /api/service/ops-center-orgs/{org_id}/tenant` (MEASURED `api/org_tenancy.py:159`) | unchanged. Still the correct way for org tenants created before 2.3, whose id is not the org id. |
| CardDAV app password | resolves only through an active membership (MEASURED comment `core/config.py:141-142`) | unchanged |

---

## 7. Migration plan for existing personal tenants

**Nothing moves automatically.** An entitled person who already has a personal tenant simply gains the org tenant (2.2 rule 3). Their personal data stays where it is, readable and theirs.

### 7.1 Opt-in merge ("Bring my contacts into <Org>")

Who: the person who owns the personal tenant (`tenants.owner_user_id`), and only with an active **admin** or **member** row in the target org tenant. The target org's admin must approve (a proposal in the org's approval inbox; this is a bulk mutation by a human into a shared book, so it goes through the existing propose-vs-apply path).

What it does (a `bulk_copy_into_workspace` tool, one `batch_event` plus one `action_event` per item, per CLAUDE.md bulk rules):

1. Dry run: counts per entity type, duplicate candidates found by the existing deterministic matcher against the org book, and any HIPAA or legal-class rows. A HIPAA source tenant is **refused outright**; the org tenant is `hipaa_mode=false` (MEASURED `0054:169`).
2. **Copy, not move**: new rows in the org tenant with new ids. `field_provenance` gets `source='workspace_copy'` pointing at the source event ids. The personal tenant is **untouched**.
3. Duplicates surface as merge proposals in the org tenant (never auto-merged: legal-class and `is_deceased` stay propose-only).
4. Garage objects (photos, voice samples) are copied between the tenants' buckets. Voice samples are copied **only** where `voice_consent` explicitly permits the new tenant. Otherwise they are skipped and listed.
5. Graph and vector projections rebuild from the org tenant's outbox as for any write.

### 7.2 Rollback

- Within 90 days: `revert_action(batch_event_id)` tombstones every copied row in the org tenant (the standard 90-day reversible delete). The personal tenant was never changed, so nothing needs restoring there.
- After 90 days: the copy is ordinary org data. The personal tenant is still intact unless the person archived it themselves.
- Archiving the personal tenant afterwards is a separate, explicit action by the person (`archive` with the 90-day tombstone), never part of the merge.

### 7.3 Operator-side

- No bulk script converts personal tenants to org tenants. The CHECK `ops_center_org_id IS NULL OR kind <> 'personal'` (MEASURED `0054:67-72`) makes stamping a personal tenant with an org id impossible, and that stays.
- A personal tenant that is "really" a company book (as in the C4 case) follows 7.1 like anyone else, initiated by its owner.

---

## 8. Garage storage for org tenants

- Buckets are named `contact-ops-<kind>-<tenant_slug>` for five kinds (MEASURED `services/garage_lifecycle.py:9-16`, `:84-90`). Org tenants get theirs from their slug (MEASURED `0054:161,169`), so there is no naming change and the id scheme in 2.3 has no effect here.
- Provisioning is already wired into org setup as a **stamped, resumable step** (MEASURED `api/auth.py:822-854`, `:877-888`), and into the provisioning POST (`api/provisioning.py:474-477`). With `GARAGE_AUTO_PROVISION` off, the step is skipped and **not** stamped, so it runs for real once storage is switched on (MEASURED `auth.py:830-838`).
- Gap: with storage off, org tenants (like personal ones) have no photo or voice storage. Proposal: turn `GARAGE_AUTO_PROVISION` on for production **before** `ORG_TENANT_FROM_ENTITLEMENTS` (rollout step R3). Backfill with the existing CLI and `--force` (MEASURED `services/_bootstrap_cli.py:94,121`) for tenants created while it was off. ASSUMED: production Garage admin token and shared key are configured; that is Aaron-side.
- Retention follows `retention_for_bucket` (MEASURED `garage_lifecycle.py:64`). Org cancel (4.5) does not delete buckets. Offboarding does, under Q5.
- Quota: none per bucket today. Org storage is billed through the org plan, so no per-member split.

---

## 9. Test plan

All tests run against real Postgres (CI service `pgvector/pgvector:pg16`, MEASURED `.forgejo/workflows/ci.yml:23-24`) with Ops-Center replaced by an in-process `httpx.MockTransport` (the existing pattern, MEASURED `tests/test_provisioning_admission.py:100-112`). No network. Fixture orgs and people are fictional (`example.com`).

### 9.1 Tenant isolation across two orgs (`tests/test_org_tenant_entitlements_isolation.py`)

- `test_org_a_member_reads_nothing_of_org_b_over_rest_mcp_carddav`
- `test_org_a_admin_cannot_grant_access_into_org_b`
- `test_entitlements_answer_naming_org_b_never_creates_or_joins_org_a`
- `test_new_org_tenant_id_equals_ops_center_org_id`
- `test_org_id_collision_falls_back_to_generated_id_and_logs`
- `test_personal_tenant_cannot_be_matched_by_org_functions`
- `test_rls_policy_set_unchanged_by_org_migration` (T-RLS-0: snapshot of `pg_policies` before and after the implementation migration, which must be equal)

### 9.2 One person in two orgs and a personal tenant (`tests/test_org_tenant_multi_membership.py`)

- `test_org_first_user_gets_org_as_default_and_no_personal_tenant`
- `test_personal_first_user_keeps_personal_default_after_joining_org`
- `test_user_in_two_orgs_switches_without_ending_either_membership`
- `test_connector_token_without_tenant_claim_uses_default_never_earliest`
- `test_set_default_workspace_requires_active_membership`
- `test_pat_minted_in_org_tenant_stays_there_after_switch`
- `test_admission_scan_reads_only_orgs_with_a_row_plus_the_current_org`

### 9.3 Ops-Center down (`tests/test_org_tenant_ops_center_down.py`)

- `test_new_user_gets_retryable_503_and_nothing_is_created`
- `test_new_user_personal_fallback_after_retries_creates_personal_tenant`
- `test_existing_member_is_served_on_cached_plan_when_read_fails`
- `test_stale_plan_beyond_grace_gates_as_free_without_rewriting_plan_tier`
- `test_read_failure_never_raises_a_tier_nor_removes_a_member`
- `test_personal_tenant_requests_never_call_ops_center`
- `test_entitlements_url_off_allow_list_sends_no_bearer` (extends the existing `test_a_url_off_the_allow_list_sends_nothing`, MEASURED `tests/test_provisioning_admission.py:428`)

### 9.4 Plan sync, upgrade, downgrade, cancel (`tests/test_org_plan_sync.py`)

- `test_entitlements_tier_maps_to_plan_tier_on_first_sign_in`
- `test_provisioning_post_plan_tier_is_applied`
- `test_unknown_ops_center_tier_changes_nothing`
- `test_older_authority_never_reverts_newer_plan`
- `test_upgrade_opens_pro_tool_on_next_call`
- `test_downgrade_keeps_every_row_and_denies_pro_tool_when_enforced`
- `test_downgrade_in_shadow_mode_logs_would_deny_only`
- `test_lago_webhook_ignores_org_tenant`
- `test_lago_webhook_still_moves_personal_tenant`
- `test_app_role_cannot_update_plan_columns`
- `test_plan_change_writes_one_action_event_with_ops_center_actor`
- `test_cancel_archived_refuses_requests_and_keeps_data`
- `test_billing_customer_registered_with_synced_tier_not_free`

### 9.5 Membership gate (`tests/test_org_tenant_membership_gate.py`)

- `test_org_tenant_requires_active_membership_with_global_gate_off`
- `test_personal_tenant_behaviour_unchanged_with_global_gate_off`
- `test_ops_center_member_removal_refuses_next_request`
- `test_membership_read_failure_is_503_not_pass`

### 9.6 Merge (`tests/test_workspace_copy.py`)

- `test_copy_into_org_requires_owner_and_org_admin_approval`
- `test_copy_leaves_personal_tenant_byte_identical`
- `test_copy_refuses_hipaa_source`
- `test_copy_skips_voice_without_consent_for_target`
- `test_revert_batch_tombstones_every_copied_row`

### 9.7 Flag off

- `test_flag_off_onboard_is_byte_identical_to_today` (regression: the existing `test_onboard_without_org_claim_keeps_the_personal_path`, MEASURED `tests/test_ops_center_org_tenancy.py:787`, must still pass unchanged)
- `test_flag_on_without_provisioning_enabled_refuses_at_boot`

---

## 10. Rollout

**Flag**: `ORG_TENANT_FROM_ENTITLEMENTS`, default `False`, plus `ORG_PLAN_GRACE_SECONDS` (default 259200). With the flag off, every new code path returns early, and 9.7 proves it.

Order:

| Step | What | Gate to the next step |
|---|---|---|
| R0 | Read Customer-Ops `provisionEntitledOrgWorkspace` and confirm the entitlements shape, the no-`org_id` semantics and the tier codes (1.3). Amend this doc if they differ. | written confirmation in the implementation PR |
| R1 | Implementation PR(s): migration (2.3 id rule, 4.4 function and REVOKE, `plan_synced_at`, `plan_authority_at`, `set_default_workspace`), code, the tests in section 9. Flag off. | CI green; `alembic upgrade head` plus downgrade on real Postgres |
| R2 | Deploy to **dogfood** with the flag off. | 24 h with no new error lines |
| R3 | Dogfood: `GARAGE_AUTO_PROVISION=true`, backfill existing tenants with the CLI. | every tenant `org_storage_ready_at` or bucket check OK |
| R4 | Dogfood: `PROVISIONING_ENABLED=true`, `OPS_CENTER_ENTITLEMENTS_URL` set to the internal Ops-Center, `OPS_CENTER_ALLOWED_HOSTS` set. Admission only. | `control_plane_admission_read` lines with `orgs_admitting` as expected, zero `control_plane_admission_url_refused` |
| R5 | Dogfood: `ORG_TENANT_FROM_ENTITLEMENTS=true`. Magic Unicorn's own org signs in: browser, Claude over MCP, a PAT. | measures below for 7 days |
| R6 | Production: R3, R4, R5 in the same order, each a separate `.env` change with force-recreate (per `feedback_media_cutover_smoke_test.md`). | the same measures |
| R7 | Only after R6 is clean: `ENTITLEMENT_ENFORCED=true` (a separate decision; it affects personal tenants too). | `entitlement_would_deny` for org tenants on paid plans equals 0 for 7 days |

**Measure on dogfood first** (structlog event names, existing or new):

- `onboard_org_member` / `tenant.onboard` with `mechanism=ops-center-entitlements-*`: one tenant per org, never two (unique index; also count `tenants WHERE kind='organization'` against distinct `ops_center_org_id`).
- Personal tenants created for people who are entitled: must be **0** (new log `onboard_personal_for_entitled_user` as a tripwire).
- `ENTITLEMENTS_UNAVAILABLE` rate and the personal-fallback count.
- `tenant.plan_tier_change` with `source=ops-center-*`: matches Ops-Center's plan for each org.
- `org_plan_code_unknown`: 0.
- `org_plan_stale_fail_closed`: 0 in normal operation.
- `entitlement_would_deny` filtered to org tenants: falls to 0 for paying orgs.
- `tenant_ambiguous` refusals for MCP connectors: watch for personal-first users. The fix is the "default" action, not a code change.
- Admission latency p95 (one or two reads per new token), under the 3.0 s timeout.

**Rollback**: set `ORG_TENANT_FROM_ENTITLEMENTS=false` and force-recreate. Org tenants and memberships stay (they are valid contract D state). Plan values stay as last synced. Operators can move them with the CLI. Nothing deletes data.

---

## 11. Open questions for Aaron

**Q1. Should new org tenants use id = Ops-Center org id?**
Why it matters: it lines Contact-Ops up with Project-Ops, Email-Ops and Customer-Ops (ASSUMED) and lets Brigade and suite apps skip the lookup. Existing org tenants would keep uuidv7 ids, so two id styles would coexist.
Options: (a) id = org id for new tenants only; (b) keep uuidv7 and use `ops_center_org_id` only; (c) re-key existing ones as well.
**Recommendation: (a).** Lookups stay on `ops_center_org_id`, so the mixed ids are harmless, and (c) is risk without benefit.

**Q2. How should Ops-Center tiers map to Contact-Ops plans?**
Why it matters: this decides who pays for pro features. The fixture shows `team`; the real code list lives in Ops-Center `tier_features` (ASSUMED).
**Recommendation: the table in 4.2.** Any paid Ops-Center tier with `contact_ops_access` gets `pro`, `enterprise` gets `enterprise`, and an unknown code makes no change. Confirm the code list at R0.

**Q3. Should the org id claim check (`OPS_CENTER_ORG_ID_CLAIM`, GATE-198 b) stay off for good?**
Why it matters: with it on, a two-org person's membership is ended whenever their token names the other org (MEASURED `jwt_validation.py:1012-1016`), which breaks "a user in two orgs".
Options: (a) leave it unset and rely on membership rows from contract D; (b) keep it, but change "ends" to "refuses only" when the person holds both memberships.
**Recommendation: (a)**, and record it in an ADR. The contract D removal path already gives Ops-Center the authority that the claim was meant to provide.

**Q4. On first sign-in, if Ops-Center is unreachable and the person has no workspace, should we answer 503 and offer an explicit personal fallback (3.2 step 6)?**
The alternative is to create a personal workspace immediately.
**Recommendation: 503, then the explicit fallback.** Creating a personal workspace silently recreates the five-books problem for exactly the users this task is for.

**Q5. What happens on org cancel?**
Options: archive (refuse access) immediately, or downgrade to free first with an export window. The question also covers how long before `offboard_tenant` deletes the data and buckets.
**Recommendation:** Ops-Center PATCHes `suspended` at cancel. Members can still export through a narrow read-only allowance for 30 days (a separate small design), then `archived`. `offboard_tenant` runs after the tenant's retention class, never automatically before 90 days.
