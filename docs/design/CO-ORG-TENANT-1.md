# CO-ORG-TENANT-1: one shared workspace per customer organization, plan read from Ops-Center

**Date**: 2026-12-08
**Status**: Proposed (DESIGN ONLY, no code, no migration in this PR)
**Task**: 433fc3de (PO 1e3418fd), filed by Kit (FINISHER-226) on Aaron's go in CLFB-1208F-5 item 2
**Author**: Claude Opus (agent), for Aaron to ratify
**Base measured**: `main` at `a6f8d59` (2026-12-08); round 2 re-checked at `412fb87`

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
| C1 | First sign-in makes a PERSONAL tenant on the free plan (`_provision_personal_workspace`) | **Holds** when no org claim is configured. | MEASURED: `contact_ops/api/auth.py:404` calls `_provision_personal_workspace` (defined `auth.py:947-965`, SQL `provision_personal_workspace`). The personal path registers its Lago customer with the literal `plan_tier="free"` at `auth.py:561-565` (`provision_lago_customer`, the call at `auth.py:561`); the org path does the same at `auth.py:863`. The org branch only runs when `_ops_center_org_id` returns a UUID (`auth.py:371-380`), and that returns None while `OPS_CENTER_ORG_ID_CLAIM` is empty (`auth.py:587-589`, default `""` at `core/config.py:143`). |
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
- Tenant id is `uuidv7_generate()` by default (`alembic/versions/0002_tenancy_tables.py:23`). The live `provision_org_workspace` is the five-argument `(text, uuid, text, text, timestamptz)` version from migration 0057 (MEASURED `0057:69-75`; 0054 and 0056 were earlier versions). Its INSERT names no id (MEASURED `0057:190-200`), so **an org tenant's id is NOT the org id today**.
- Setup stamps `org_storage_ready_at`, `org_billing_ready_at` (migration 0055; used at `api/auth.py:716`, `:877-888`).
- Membership status `ended_claim` with `claim_ended_at` (0056), `authority_at` (0057), and `removed` (0059). `tenants.provisioning_state` is `active|suspended|archived` and `user_is_active_member` treats a suspended or archived tenant as no membership (0059 docstring lines 10-25).
- `provisioning_jti` (0058), `provisioning_admission` (0060). `ops_center_org_tenants()` (`0060:62-76`).

**Sign-in**
- `POST /api/auth/onboard` (`api/auth.py:299-572`): personal path, or org path `_onboard_into_org` (`auth.py:603-815`) when the org claim is configured and present. The org path is resumable: storage and billing steps are stamped, it answers `503 SETUP_PENDING` until they are done (`auth.py:749-776`), then writes the Keycloak `tenant_id`/`tenant_slug` attributes (`auth.py:789-806`).
- Admission at sign-in (`services/control_plane_admission.py`): once per new person token (`_claim_token`, `:111-135`), it lists every org tenant here (capped at `PROVISIONING_ADMISSION_MAX_ORGS=25`, `:138-159`; `core/config.py:193`). It asks Ops-Center once per org (`:88-108`, `:257-265`) and admits where the answer names that org, has a role and lists `contact_ops_access` (`:73-85`). It **never creates a tenant**: MEASURED by test name `tests/test_provisioning_admission.py:227` `test_an_org_with_no_tenant_here_creates_nothing`.
- Org claim check GATE-198 b (`middleware/jwt_validation.py:1000-1160`). A person token to an org tenant must carry that org's id. A token naming **another** org is refused (403), and the active membership is **ended** as `ended_claim` only when the token's `iat` is later than the row's `authority_at`; an older or undated token is refused without ending it (MEASURED docstring `:1012-1016`, migrations 0056, 0057).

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
- `provision_org_workspace` sets `is_default = NOT v_has_default` (MEASURED `0057:152-164`, `:208-220`). An org joined **after** a personal tenant is therefore not default.
- Sign-in re-activation rules already in code: `provision_org_workspace` re-activates an `ended_claim` row only from a token `iat` strictly later than `coalesce(authority_at, claim_ended_at)` and leaves any other non-active row alone (MEASURED `0057:120-150`); admission re-activates `ended_claim` or `removed` only from a read sent after the row's watermark and never lifts `suspended`/`revoked` (MEASURED `services/org_membership.py:218-234`, docstring `:13-14`). The provisioning function also neither reads `provisioning_state` nor refuses a suspended tenant: it only skips a deprecated one (MEASURED `0057:107-109`).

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
3. **Person who already has a personal tenant and then becomes entitled**: they join the org tenant. `is_default` stays on the personal tenant (today's rule, MEASURED `0057:208-220`), and the page offers the switcher. Nobody's default silently moves.
4. **Person in two entitled orgs**: two org memberships. The default is whichever was first. Switching is explicit.
5. **Switching**: the existing `TenantSwitcher` calls `POST /api/auth/switch-workspace` (MEASURED `api/auth.py:135-296`). New: a "Make this my default" action that moves `is_default` (one DEFINER function, `set_default_workspace(uc_uid, tenant_id)`, that checks active membership). This matters for MCP connectors (section 6), which have no switcher.

### 2.3 Id scheme

**Proposal: new org tenants get `tenants.id = ops_center_org_id = <Ops-Center org UUID>`.** Both columns stay. `ops_center_org_id` remains the only lookup key (every existing function matches on it, MEASURED `0057:101-103`, `0060:68-74`). The id equality is a convenience that matches Project-Ops, Email-Ops and Customer-Ops ("workspace id = org id", per the task text, ASSUMED for those apps).

- Collisions: personal ids are uuidv7 (`0002:23`); Ops-Center ids are ASSUMED v4, so a collision is practically impossible, but the function must handle it explicitly. Today's INSERT sits in a five-try loop that catches **every** `unique_violation` and retries with a new slug (MEASURED `0057:186-206`); with `id => p_org_id` a PK conflict would repeat five times and then raise. The new function therefore splits the branches:
  1. Before the INSERT (inside the existing per-org advisory lock), `SELECT kind, ops_center_org_id FROM tenants WHERE id = p_org_id`.
  2. No row: INSERT with `id => p_org_id`; the slug loop is kept for slug conflicts only.
  3. A row exists with `ops_center_org_id = p_org_id`: impossible here, because the lookup by `ops_center_org_id` above already returned it; treat as join.
  4. A row exists that belongs to **another** tenant (a personal tenant, or an org tenant of a different org): never touch it, never adopt it. INSERT with a generated uuidv7 id instead, log `org_tenant_id_fallback` (org id, existing tenant kind, no names), and write the fallback into the `tenant.onboard` evidence. Lookups use `ops_center_org_id`, so the tenant works normally.
  5. The INSERT catches `unique_violation` and re-reads the constraint name (`GET STACKED DIAGNOSTICS ... CONSTRAINT_NAME`): `tenants_pkey` goes to branch 4 once, a slug index retries, the partial unique on `ops_center_org_id` re-reads and joins.
- Existing org tenants (created under 0054 with uuidv7 ids, if any exist in production; ASSUMED zero because the claim is off) **keep their id**. Re-keying a tenant id touches every FK and the Qdrant/FalkorDB/Garage names, and nothing needs it, since lookups use `ops_center_org_id`.
- Slug, `qdrant_namespace`, `garage_bucket_prefix` and `graph_name` still derive from the slug (MEASURED `0057:190-198`), not the id. Nothing else changes.
- Implementation: `CREATE OR REPLACE` of the 0057 five-argument `provision_org_workspace` (same signature, owner and grants) with the id rule above, the `removed` and suspended rules of 3.2a, and `p_iat` renamed in meaning to "authority time" (token `iat` or entitlements read time). Listed here, not shipped.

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
4. ENTITLED: `provision_org_workspace(uc_uid, org_id, org_name, mapped_role, authority_at)` (the existing 0057 five-argument DEFINER function, MEASURED call `api/auth.py:684-698`, definition `0057:69-75`; new id rule per 2.3; status rules per 3.2a; suspended or archived org per 3.2b). `authority_at` is the time the entitlements read was **sent**, the same dating admission uses (MEASURED `control_plane_admission.py:19-22`, `:256`). It creates the tenant if missing, and the creator's role is Ops-Center's role, never "first signer is admin" (MEASURED `auth.py:614-621`). Then **plan sync** from `answer.tier` (section 4), then the existing resumable storage and billing setup (`auth.py:749-776`, billing registered with the **synced** tier instead of the literal `"free"` at `auth.py:863`). Then the Keycloak attribute write (`auth.py:789-806`). Audit: `tenant.onboard` with `mechanism="ops-center-entitlements-create"|"...-join"` (extends `auth.py:738-747`).
5. NOT_ENTITLED: today's personal path, unchanged (`auth.py:382-572`).
6. UNAVAILABLE:
   - Person **already has an active membership**: return it, unchanged (today's idempotent replay, `auth.py:439-488`). Their personal data is never behind Ops-Center.
   - Person **has no membership at all**: answer `503 {code: "ENTITLEMENTS_UNAVAILABLE", retryable: true, retry_after_ms}`, and create nothing. The page retries three times with backoff, then offers "Continue with a personal workspace", which calls `onboard?personal=1`. This keeps two promises: no org-first user gets a stray personal book because Ops-Center blinked, and nobody is locked out.
   - **`personal=1` is a request, not an override.** The server ignores what the page believes and **re-reads Ops-Center itself** on every `personal=1` call. It honours `personal=1` (runs today's personal path) **only when that fresh read is UNAVAILABLE**. A fresh ENTITLED answer runs step 4 as if `personal=1` were absent (log `onboard_personal_refused_entitled`). A fresh NOT_ENTITLED answer runs step 5, which is the personal path anyway. So a client cannot use the flag to skip its org and open a private book beside it, and a page that retried just as Ops-Center came back lands in the org, not in a stray personal tenant.
7. The SPA silently re-authenticates and the token now names the tenant.

### 3.2a What sign-in may and may not change on an existing membership row

One rule for onboard (step 4) and admission (3.3), written into the 3.2 function and kept in `admit_member`:

| Row status before | ENTITLED answer for that org | Why |
|---|---|---|
| none | insert `active` with Ops-Center's role, `authority_at` = read time | normal join |
| `active` | role follows the answer only when the read time is later than `authority_at` (last-admin guard kept) | MEASURED `services/org_membership.py:199-216` |
| `suspended`, `revoked` | **never changed by sign-in**, from any answer of any date | a Contact-Ops admin's decision (MEASURED `0057:147-150`, `org_membership.py:234`) |
| `ended_claim`, `removed` | re-activated **only** when the answer's authority time is strictly later than `coalesce(authority_at, claim_ended_at)`; with no known end time, never | an answer read before the end cannot know about it (0057 docstring `:8-13`, 0059 docstring `:14-19`, `org_membership.py:218-221`) |

The 3.2 change: today's `provision_org_workspace` returns early for a `removed` row (it only handles `ended_claim`, MEASURED `0057:120-150`). The new version applies the `ended_claim` rule to `removed` too, so onboard and admission agree. A NOT_ENTITLED or UNAVAILABLE answer changes no row.

### 3.2b Suspended or archived organization at sign-in

Today: `user_is_active_member` treats an active row of a `suspended` or `archived` tenant as no membership (MEASURED `0059:69-83`), so every credential refuses that tenant, and admission skips such tenants (MEASURED `0060:73`). `provision_org_workspace` does not read `provisioning_state` (MEASURED `0057:101-109`), so an org-first person whose org is suspended would get a membership row, have the Keycloak `tenant_id` written to it, and then receive 403 on every request.

The Customer-Ops reference lets members of a write-locked org still sign in, read only (`allowWhenWriteLocked`, as quoted by the round-1 review; ASSUMED, I could not read the file, 1.3).

**Proposed behaviour (Q6):**

| Org state here | Onboard with an ENTITLED answer | Requests afterwards |
|---|---|---|
| `active` / NULL | 3.2 step 4 | normal |
| `suspended` | join or re-activate the row per 3.2a; **do not create** a personal tenant; write the Keycloak attribute; answer 200 with `workspace_state: "suspended"` | **read only**: REST GET, MCP tools with `readOnlyHint: true`, exports and CardDAV reads pass; every mutation (REST non-GET, MCP non-read-only tools, CardDAV PUT/DELETE, PAT mint) gets 403 `WORKSPACE_SUSPENDED`, `retryable: false` |
| `archived` (or `deprecated_at` set) | join nothing, create nothing, write nothing to Keycloak; answer 403 `WORKSPACE_ARCHIVED` | refused, as today |

Mechanics: a second predicate `user_can_read_tenant(uc_uid, tenant_id)` (active row, state `active` or `suspended`) is used by the middleware for read-only requests; `user_is_active_member` keeps its 0059 meaning and gates every write. No RLS policy reads either (5.2 still holds).

**Difference from the reference**: the reference lets members in read-only; today's Contact-Ops refuses outright. The proposal follows the reference for `suspended` and keeps the refusal for `archived`, because Contact-Ops already uses `suspended` as the "paid features stopped, data kept" state (4.5, Q5) and `archived` as the end state.

An archived-org person with no other membership has no data here to be locked out of; the page says "Your organization's Contact-Ops workspace is closed. Ask your org admin." `personal=1` stays refused for them (the read is not UNAVAILABLE, 3.2 step 6). A person with a personal tenant keeps it.

### 3.3 Returning sign-in

- New token: admission (step 2) re-reads each existing org tenant the person could belong to and refreshes role and active status (MEASURED behaviour, unchanged). **New**: when the flag is on, the same pass also runs `entitled_org(token)` once. If it names an org that has **no tenant here yet**, it does not create the tenant inside middleware (no writes beyond membership in the request path). It sets a response header `X-Contact-Ops-Org-Available: 1`, and the page calls `onboard?setup_check=1` (MEASURED existing flag, `auth.py:331-336`), which runs step 4 without switching the person.
- **Plan refresh**: admission already has each org answer. When an answer's `tier` maps to a different plan, it calls the plan writer (section 4.4). Cost: zero extra reads.
- Fix in the same change: the admission scan asks about **every** org tenant in the deployment (`ops_center_org_tenants()`, MEASURED `0060:62-76`), capped at 25 (`control_plane_admission.py:154-158`). At 26 org tenants, a member of the 26th is never admitted. Under the new flag, the scan uses only (a) org tenants where the person already has a row, plus (b) the org named by the no-`org_id` read. That is one or two reads per token instead of up to 25.
- **Tradeoff of that narrower scan**: a person who belongs to a second org that is **not** their current Ops-Center org, and has no row here yet, is not admitted to it by a plain sign-in. They join it when they switch org in Ops-Center (the no-`org_id` read then names it) or when Ops-Center's POST lists them. Accepted because the old full scan already fails past 25 orgs and sends the person's bearer to Ops-Center once per org in the deployment on every token, which grows with the customer count, not with the person. If R0 shows that Ops-Center can return every org of a person in one call, the scan reads that instead (R0).
- **Removed member whose Keycloak `tenant_id` still names the org** (Ops-Center's DELETE does not touch Keycloak): the gate answers 403 `MEMBERSHIP_INACTIVE` with `hint: "reselect_workspace"`. The page then calls `onboard`, which sees that the claimed tenant has no active row and re-points the Keycloak attribute to the person's `is_default` active membership (or, with none, follows steps 3 to 6). The page shows "You are no longer a member of <Org>." No data of the person's other workspaces is touched.

### 3.4 Membership gate

- Today, a person token whose `tenant_id` claim names a tenant is served even without an active membership while `MEMBERSHIP_GATE_ENFORCED` is off (MEASURED `core/database.py:190-199`). The only exceptions are org tenants under the claim check (MEASURED `jwt_validation.py:695-711`) and PATs (`:1585-1599`).
- **New rule with the flag on**: for any tenant with `kind = 'organization'`, the middleware requires `user_is_active_member` (which already refuses suspended and archived tenants, 0059) for writes and `user_can_read_tenant` for read-only requests (3.2b), whatever `MEMBERSHIP_GATE_ENFORCED` says. That makes Ops-Center's member removal (`DELETE`, MEASURED `api/provisioning.py:645-783`) effective on the next request even before the global gate is flipped. Personal tenants keep today's behaviour until `MEMBERSHIP_GATE_ENFORCED` is flipped on its own schedule.
- A failed membership read is `503`, never a pass (existing posture, `jwt_validation.py:695-697`).

### 3.5 Org claim check (GATE-198 b) and two orgs

With `OPS_CENTER_ORG_ID_CLAIM` set, a token naming org B that is used on org A's tenant is refused, and it **ends** the person's active membership of A whenever the token's `iat` is later than the row's `authority_at` (MEASURED `jwt_validation.py:1012-1016`). Any fresh token qualifies, so in practice the switch ends the row. A Keycloak token carries one active org. So a person in two orgs who switches to A while Keycloak still says B loses A. That conflicts with "a user in two orgs".

The design therefore keeps the claim **unset** and makes the **membership row**, maintained from Ops-Center answers (admission) and pushes (DELETE, PATCH), the authority. That is the contract D model already built. If Aaron wants the claim kept (Q3), the minimum change is: claim names another org means **refuse only, never end**, when the person holds an active row in both tenants.

### 3.6 Ops-Center unreachable: behaviour table

| Situation | Result | Why |
|---|---|---|
| New person, no membership, Ops-Center down | 503 retryable, then an explicit personal fallback | never silently create the wrong kind; never lock out |
| Existing member of an org tenant, new token, Ops-Center down | Served on the existing active row and the **cached** plan | admission "changes nothing" on failure (MEASURED `control_plane_admission.py:30-33`, test `test_ops_center_down_changes_nothing` at `tests/test_provisioning_admission.py:248`) |
| Cached plan older than `ORG_PLAN_GRACE_SECONDS` (new, default 259200 = 72 h) with every read failing since | **Effective tier for gating drops to `free`**; the stored `plan_tier` is not rewritten; log `org_plan_stale_fail_closed` | fail closed for paid features, never free-for-all |
| Personal tenant, Ops-Center down | Unaffected | personal path never calls Ops-Center |
| `onboard?personal=1` while Ops-Center is up and says ENTITLED | org path, not personal (3.2 step 6) | the fallback exists only for an outage |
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

For `kind='organization'`, **Ops-Center is the only plan authority**. The Lago webhook, when it maps to an org tenant, logs `lago_plan_ignored_org_tenant` and makes no change. Personal tenants keep Lago and CLI as today, and since 2026-12-10 Ops-Center may also set a one-person plan's tier on them (see the CO-PERSONAL-PRO-1 section at the end). The operator CLI can still override an org tenant (incident lever), and the next Ops-Center confirmation reasserts the Ops-Center plan, which is logged.

### 4.4 Writing the plan safely

`set_tenant_plan_tier` needs the BYPASSRLS admin DSN (MEASURED `billing/plan_admin.py:296-302`). The request path must not hold that. New DEFINER function (implementation PR, not here):

```
set_org_plan_from_ops_center(p_org_id uuid, p_tier text, p_authority_at timestamptz)
  -> TABLE (tenant_id uuid, before text, after text, changed boolean)
```

- Matches on `ops_center_org_id` only and `kind <> 'personal'`. A personal tenant is never moved by THIS function; the one-person-plan route is separate (CO-PERSONAL-PRO-1 section at the end).
- `p_tier IN ('free','pro','enterprise')`, else no change.
- Dated: a new `tenants.plan_authority_at`. It changes only when `p_authority_at > plan_authority_at`. The authority time is the token `iat` (POST) or the read's send time (admission, the same rule as `authority_at` in `control_plane_admission.py:19-22`), so a late, older answer never reverts a newer plan.
- Writes `action_event` `tenant.plan_tier_change` with `actor={"sub":"ops-center"}`, `source` `ops-center-entitlements` or `ops-center-provisioning`, before/after, and evidence `{ops_center_org_id, ops_center_tier, authority_at}`, in the same transaction (the same audit shape as `plan_admin.py:26-30`).
- `EXECUTE` revoked from PUBLIC and granted to `contact_ops_app` only (the 0054 pattern, `0054:200-204`).
- Same change: close the self-upgrade path `plan_admin.py:15-20` documents, so the DEFINER function and the admin DSN are the only writers of the plan columns.

**How the plan columns are closed (round-2 correction).** A column-level `REVOKE UPDATE (plan_tier, ...) ON tenants FROM contact_ops_app` does **nothing**: 0017 grants table-level `UPDATE` on every table to `contact_ops_app` (MEASURED `0017_grant_app_role.py:20`), and in Postgres a table-level privilege covers every column, so revoking a column privilege that was never granted separately leaves the table grant in force. Three working options:

| Option | Effect | Cost |
|---|---|---|
| A. `REVOKE UPDATE ON tenants FROM contact_ops_app` + `GRANT UPDATE (<every other column>)` | precise grant | every later `tenants` column must be granted by hand; forgetting breaks app writes to it (fails safe, but at runtime). Needs a CI test that every non-plan column is granted. |
| B. A `BEFORE UPDATE` trigger on `tenants` guarding the plan columns | refuses any change to `plan_tier`, `plan_authority_at`, `plan_synced_at` when `current_user = 'contact_ops_app'` | one trigger; new columns need nothing |
| C. Both | belt and braces | A's maintenance cost |

**Choice: B**, a trigger `tenants_guard_plan_columns()` (`SECURITY INVOKER`, so `current_user` is the real role):

```
IF current_user = 'contact_ops_app' AND (
     NEW.plan_tier         IS DISTINCT FROM OLD.plan_tier
  OR NEW.plan_authority_at IS DISTINCT FROM OLD.plan_authority_at
  OR NEW.plan_synced_at    IS DISTINCT FROM OLD.plan_synced_at)
THEN RAISE EXCEPTION 'plan columns are not writable by the app role'
     USING ERRCODE = '42501';
END IF;
```

Why B: it guards exactly the three columns whatever columns `tenants` gains later, which is the failure mode A invites (`tenants` has already grown in 0041, 0054, 0055 and 0059). The DEFINER function runs as its owner, and the operator CLI and Lago webhook use the admin DSN (MEASURED `plan_admin.py:296-302`), so neither is `contact_ops_app` and both pass. Tests: `test_app_role_cannot_update_plan_columns` (a bound app-role session gets SQLSTATE 42501 for each of the three columns) and `test_app_role_can_still_update_other_tenant_columns` (regression for whatever the app writes today). ASSUMED: production runs the app as `contact_ops_app` (the documented DSN, MEASURED `core/config.py:55-59`); the first test runs as that role, so CI proves the trigger and R1 confirms the production DSN role name.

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
3. **Isolation mode**: org tenants are created `isolation_mode='standard'`, `hipaa_mode=false` (MEASURED `0057:195-196`, the live 0057 INSERT). That is the same as personal tenants, so the 0036 gates and fences evaluate identically.
4. **Cross-org isolation is already covered by test** `test_org_a_member_cannot_read_or_write_org_b_tenant` (MEASURED `tests/test_ops_center_org_tenancy.py:433`) and `test_two_orgs_never_share_a_tenant` (`:370`).
5. **What does change is outside RLS**: the gate that decides **which** tenant a session binds and whether a request may write (sections 3.2b, 3.4 and 6) and the plan-column trigger (4.4). None is a policy.

Conclusion: **no RLS policy change.** One trigger (4.4), one read predicate `user_can_read_tenant` (3.2b) and new or replaced DEFINER functions (2.3, 2.2, 4.4), each with `REVOKE ALL FROM PUBLIC` and `GRANT EXECUTE TO contact_ops_app`, and each listed in the `test_org_functions_*` grant tests (pattern MEASURED `tests/test_ops_center_org_tenancy.py:490-548`).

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

1. Dry run: counts per entity type, duplicate candidates found by the existing deterministic matcher against the org book, and any HIPAA or legal-class rows. A HIPAA source tenant is **refused outright**; the org tenant is `hipaa_mode=false` (MEASURED `0057:196`).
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

- Buckets are named `contact-ops-<kind>-<tenant_slug>` for five kinds (MEASURED `services/garage_lifecycle.py:9-16`, `:84-90`). Org tenants get theirs from their slug (MEASURED `0057:188`, `:196`), so there is no naming change and the id scheme in 2.3 has no effect here.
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
- `test_org_id_equal_to_another_tenants_id_never_adopts_that_tenant` (a personal tenant and another org's tenant pre-seeded with the id; both rows byte-identical after; new tenant has a uuidv7 id)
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
- `test_personal_flag_with_entitled_answer_runs_org_path_and_creates_no_personal_tenant` (M4: `onboard?personal=1`, mock answers ENTITLED; result is the org tenant, zero `kind='personal'` rows for the person, log `onboard_personal_refused_entitled`)
- `test_personal_flag_with_not_entitled_answer_runs_personal_path`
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
- `test_app_role_cannot_update_plan_columns` (SQLSTATE 42501 for each of the three columns, 4.4 option B)
- `test_app_role_can_still_update_other_tenant_columns`
- `test_plan_change_writes_one_action_event_with_ops_center_actor`
- `test_cancel_archived_refuses_requests_and_keeps_data`
- `test_billing_customer_registered_with_synced_tier_not_free`

### 9.5 Membership gate (`tests/test_org_tenant_membership_gate.py`)

- `test_org_tenant_requires_active_membership_with_global_gate_off`
- `test_personal_tenant_behaviour_unchanged_with_global_gate_off`
- `test_ops_center_member_removal_refuses_next_request`
- `test_membership_read_failure_is_503_not_pass`
- `test_signin_never_changes_suspended_or_revoked_row` (M3: rows pre-set `suspended` and `revoked`; ENTITLED answers dated before and after; through onboard and admission; status, role and `authority_at` unchanged)
- `test_removed_or_ended_claim_row_reactivates_only_from_answer_dated_after_the_end` (M3: one answer older than, one equal to and one newer than `authority_at`; only the newer re-activates; a row with no watermark never does)
- `test_removed_member_with_stale_tenant_claim_gets_403_then_onboard_repoints_to_default` (L4)
- `test_suspended_org_member_signs_in_read_only` (M2: onboard 200 with `workspace_state: "suspended"`; GET and a `readOnlyHint` MCP tool pass; a create tool and a CardDAV PUT get 403 `WORKSPACE_SUSPENDED`)
- `test_archived_org_onboard_creates_and_writes_nothing` (M2: 403 `WORKSPACE_ARCHIVED`, no membership row, no Keycloak write, no personal tenant)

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
| R1 | Implementation PR(s): migration (2.3 id rule, 4.4 function and plan-column trigger, the 3.2a and 3.2b rules, `user_can_read_tenant`, `plan_synced_at`, `plan_authority_at`, `set_default_workspace`), code, the tests in section 9. Flag off. | CI green; `alembic upgrade head` plus downgrade on real Postgres |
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
**Recommendation:** Ops-Center PATCHes `suspended` at cancel. Members keep read-only access and export for 30 days (the `suspended` behaviour of 3.2b, Q6), then `archived`. `offboard_tenant` runs after the tenant's retention class, never automatically before 90 days.

**Q6. Suspended or archived org at sign-in (3.2b).**
Why it matters: today an org-first member of a suspended org is joined and then gets 403 on everything; the Customer-Ops reference lets them sign in read-only (`allowWhenWriteLocked`, ASSUMED from the review).
Options: (a) keep 0059 (refuse all); (b) `suspended` = read only (reads, exports, CardDAV reads), `archived` = refused, onboard creates nothing for an archived org; (c) read only for both.
**Recommendation: (b).** It matches the reference for the reversible state, gives members their data during a billing lapse, and keeps archived as a hard stop. It also carries Q5's export window without a separate design.

**Q7. Should `onboard?personal=1` be honoured only when Ops-Center is unavailable (3.2 step 6)?**
Why it matters: if the client flag were trusted, any member could open a private book beside the org one, recreating the five-books problem by one click.
Options: (a) the server re-reads Ops-Center and honours the flag only on UNAVAILABLE; (b) honour it always; (c) honour it always but log.
**Recommendation: (a).** An ENTITLED answer always wins; a person who truly wants a private book beside the org can still get one later through an explicit "create personal workspace" action, which is a separate decision.

**Q8. Is 72 hours right for `ORG_PLAN_GRACE_SECONDS` (3.6)?**
Why it matters: it is how long a paying org keeps paid features while every Ops-Center read fails. Too short punishes customers for our outage; too long lets a cancelled org keep pro tools if the cancel PATCH is also lost.
Options: 24 h, 72 h, 7 days.
**Recommendation: 72 h.** It covers a weekend outage, the cancel path does not depend on it (PATCH `suspended` acts at once, 4.5), and downgrade to free keeps all data, so the cost of expiry is low. Revisit after the R5 dogfood measures (`org_plan_stale_fail_closed`).

## CO-PERSONAL-PRO-1 (2026-12-10): one-person plans set the tier on the personal tenant

Amends the two rules above (Lago/CLI-only personal tenants; "never moved by Ops-Center").
An Ops-Center Individual (byok) buyer is a personal org-of-one. His paid tier lives on
HIS personal tenant; no org workspace is made. Team orgs keep the org path unchanged.

**Rule.** `POST /api/v1/provisioning/workspaces` with `"personal": true` finds the tenant
only through `owner.subject`: the `kind='personal'` tenant that subject owns and is an
active admin of. A payload naming Y can never reach X's tenant. The tier is `pro` exactly
when `entitlements` holds `contact_ops_access`, else `free`. The same `enterprise` guard,
token-`iat` ordering and `tenant.plan_tier_change` audit event as the org path apply.
Guards that exist only for personal writes:

- Org binding: the latest tier change with an `ops_center_org_id` names the org that holds
  the tier. A write from a different org answers 409 `PERSONAL_TIER_BOUND_TO_OTHER_ORG` and
  changes nothing. The first set is open.
- Ops-Center lowers only what it set: a write that would lower the tier is skipped
  (`"skipped": "not_ops_center_set"`) unless the last tier change came from Ops-Center. A
  Lago- or CLI-set `pro` is never lowered by it.
- A PATCH `suspended` or `archived` on the personal workspace drops the tier to `free` and
  never changes the tenant's `provisioning_state`, membership or data.

**What Ops-Center must send** (service token as for every provisioning call; `org_id` is
the personal org's id, the same value on every call for that buyer):

| Event | Call | Payload | Expected answer |
|---|---|---|---|
| Buy | `POST /workspaces` | `personal: true`, `org_id`, `owner.subject` = the buyer's sign-in subject, `entitlements` incl. `contact_ops_access` | 200 `{workspace_id, plan_tier: "pro"}`. 404 `PERSONAL_TENANT_NOT_FOUND` (retryable) when the buyer has not signed in yet: retry with backoff until it is 200. |
| Renew / replay | same POST | same payload, fresh token | 200, no new event (idempotent). |
| Cancel / downgrade | same POST | `entitlements` WITHOUT `contact_ops_access` | 200 `{plan_tier: "free"}`; next tool call is refused. |
| Suspend (lapse) | `PATCH /workspaces/{workspace_id}` | `{"state": "suspended"}` (or `archived`); `workspace_id` from the buy answer | 200; tier is `free`, book untouched. |
| Reactivate | same POST as Buy | paid `entitlements` | 200, tier `pro` again. |

A 409 means a different org holds the tier: Ops-Center must not retry; support decides.
A 200 with `skipped` means nothing changed (`stale`, `enterprise`, `not_ops_center_set`).

**Existing Individual buyers (F5).** Nothing is refused for them: with no prior
Ops-Center-set tier the first POST binds their org. One Ops-Center step is still needed:
re-send the Buy POST (`personal: true`) once for every active Individual buyer after this
ships, because today none holds the paid tier on a personal tenant.

## CO-PERSONAL-RETIRE-1 (2026-12-10): the personal tier path is retired

Supersedes the CO-PERSONAL-PRO-1 section above. Every Contact-Ops tenant is an
Ops-Center org's tenant; an Individual is a one-person org whose ORG tenant is at pro.

- `POST /api/auth/onboard` with no Ops-Center org claim and no membership creates nothing
  and answers 200 `{"provisioned": false, "reason": "no_workspace", "tenant_id": null,
  "tenant_slug": null}`. A user with an existing membership still lands there; the org
  claim path is unchanged.
- The provisioning body no longer has `personal`. A payload that still sends it is
  IGNORED (the body model ignores unknown fields) and runs as an ordinary org upsert for
  `org_id`; PATCH on a personal tenant id is 404. The org-binding, "lower only what
  Ops-Center set" and personal-PATCH guards are gone.
- Kept: the `tenant_kind` value `personal`, every existing personal row, the
  `provision_personal_workspace` DB function (migration 0038), the RLS self-test probes
  and the readers of existing tenants. Folding the old rows is a separate step.
