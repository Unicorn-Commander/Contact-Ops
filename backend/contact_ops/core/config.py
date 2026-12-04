"""Configuration settings for Contact-Ops.

Pydantic-settings driven. All settings come from environment variables. No
production-grade defaults that contain real secrets; required vars fail loudly
at startup if unset.

See Contact-Ops-MCP-Design.md §3 (System Topology) for what each setting maps to.
"""

from __future__ import annotations

import base64
import binascii
import json
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Contact-Ops settings loaded from environment.

    Every required setting must be provided via env var (or `.env` file) at
    process start; otherwise the app refuses to start.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    # Application
    APP_NAME: str = "Contact-Ops"
    APP_VERSION: str = "2.7.4"
    ENV: Literal["dev", "test", "staging", "prod"] = "dev"
    DEBUG: bool = False
    # CO-LOG-LEVEL-1: plain str (not Literal) so an unknown word cannot crash
    # settings load; main.configure_logging falls back to INFO with one WARN.
    # Case-insensitive: normalized to upper case here.
    LOG_LEVEL: str = "INFO"

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> str:
        if value is None or not str(value).strip():
            return "INFO"
        return str(value).strip().upper()

    # Database — required. No default password. Connects as `contact_ops_app` role.
    DATABASE_URL: str = Field(
        ...,
        description="Async DSN for the contact_ops_app role, e.g. "
        "postgresql+asyncpg://contact_ops_app:PASS@host:5432/contact_ops_db",
    )

    # Audit database — same instance, separate role (`contact_ops_audit`) per
    # design doc §4.1.9. Defaults to DATABASE_URL if unset (acceptable for dev;
    # in prod operators should set this to a DSN that authenticates as the
    # audit role).
    AUDIT_DATABASE_URL: str | None = None

    # Migration database — synchronous DSN used by Alembic. Connects as a
    # migration superuser so it can ALTER TABLE, CREATE EXTENSION, etc.
    MIGRATION_DATABASE_URL: str | None = None

    @field_validator("MIGRATION_DATABASE_URL")
    @classmethod
    def _validate_migration_database_url(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        parsed = urlsplit(value)
        if (
            not parsed.scheme.startswith("postgresql")
            or not parsed.netloc
            or not parsed.path.strip("/")
        ):
            raise ValueError(
                "MIGRATION_DATABASE_URL must be a PostgreSQL connection URL "
                "with a database name"
            )
        return value

    # Redis
    REDIS_URL: str = "redis://unicorn-redis:6379/5"

    # Contact import connectors. CONNECTOR_ENCRYPTION_KEY is the backwards-
    # compatible single-key setting. CONNECTOR_ENCRYPTION_KEYS is an ordered
    # JSON array: index 0 is the primary write key and later entries are
    # decrypt-only fallbacks. When the ring is set it takes precedence over the
    # legacy setting. Generate each Fernet key with:
    # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    CONNECTOR_ENCRYPTION_KEY: str = Field(default="", repr=False)
    CONNECTOR_ENCRYPTION_KEYS: str = Field(default="", repr=False)
    M365_CLIENT_ID: str = ""
    M365_CLIENT_SECRET: str = ""
    M365_REDIRECT_URI: str = ""
    # Single-tenant apps (sign-in-audience AzureADMyOrg) must use the tenant
    # GUID in the OAuth URLs; /common is multi-tenant-only after 2018-10-15
    # (AADSTS50194). Defaults to "common" so multi-tenant apps still work.
    M365_TENANT_ID: str = "common"
    GMAIL_CLIENT_ID: str = ""
    GMAIL_CLIENT_SECRET: str = ""
    GMAIL_REDIRECT_URI: str = ""
    FRONTEND_URL: str = "https://contacts.example.com"
    # Where a verified human with no Contact-Ops account is sent to start
    # onboarding. Empty keeps the public app URL as the safe default.
    CONTACT_OPS_ONBOARDING_URL: str = ""
    # Public self-serve signup (P-00075). DORMANT by default + BACKEND-driven (the
    # SPA fetches /api/auth/signup-config at the login screen, so flipping signup
    # on is a backend env change, NOT a frontend rebuild). SIGNUP_MODE: "suite" =
    # accounts + subscriptions are owned by the Unicorn Commander suite, so CO
    # only surfaces "sign in" + a link to SUITE_SIGNUP_URL (the product cell on
    # unicorncommander.ai); "standalone" = CO's own Keycloak self-registration
    # (self-host / direct-CO). First-login auto-provision (POST /api/auth/onboard)
    # already creates a free-tier personal workspace, so signup is just the
    # surface + (Aaron-side) enabling registration on the realm.
    SIGNUP_ENABLED: bool = False
    SIGNUP_MODE: Literal["suite", "standalone"] = "suite"
    SUITE_SIGNUP_URL: str = ""
    # Org-scoped tenancy (F5). A user who signs in from an Ops-Center
    # organization creates or joins the tenant that org owns, keyed ONLY on the
    # org id (tenants.ops_center_org_id, migration 0054). DORMANT while the
    # claim name is empty: onboarding then keeps the personal-workspace path.
    # The claim must carry the Ops-Center org UUID; the name claim is display
    # text for a newly created tenant and never selects one. The claim MUST be
    # mapped from an attribute only admins (Ops-Center) can write: a user who
    # could edit it could name another org's id and join that org's tenant.
    # Same trust model as the tenant_id attribute switch-workspace writes.
    #
    # While OPS_CENTER_ORG_ID_CLAIM is set, every human request to an org tenant
    # must also carry that tenant's org id in the claim (GATE-198 b, JWT
    # middleware): another org ends the membership ('ended_claim', migration
    # 0056), an absent claim refuses the request only. Credentials that carry
    # no claim follow the membership row: a PAT for an org tenant then needs an
    # active membership whatever MEMBERSHIP_GATE_ENFORCED says, and CardDAV app
    # passwords already resolve only through an active one.
    OPS_CENTER_ORG_ID_CLAIM: str = ""
    OPS_CENTER_ORG_NAME_CLAIM: str = ""
    # GATE-198 (c): the claim carrying the person's Ops-Center org role. owner
    # or admin -> Contact-Ops admin, anything else -> member. Read at onboarding
    # (the new or re-joined membership's role) and on every org-tenant request
    # (the active row follows it). An absent claim is no answer: it never
    # demotes. While EMPTY every new org membership is member, so set it
    # TOGETHER with OPS_CENTER_ORG_ID_CLAIM or an org has no admin. Like the
    # org id, it MUST map from an attribute only Ops-Center admins can write.
    OPS_CENTER_ROLE_CLAIM: str = ""
    # GATE-299 / R3-2: a service account is exempt from the org-claim check
    # only by facts a person cannot choose (client_id claim, no sign-in
    # session, azp == client_id, Keycloak's "service-account-<client>"
    # username), never by a username prefix or by azp alone. Empty: every such
    # client-credentials token is exempt. Set: ONLY these clients' are; the
    # list narrows, it never exempts a token without those facts.
    OPS_CENTER_SERVICE_CLIENT_IDS: list[str] = []
    # Service read GET /api/service/ops-center-orgs/{org_id}/tenant (GATE-201).
    # The caller presents a Keycloak access token whose aud contains
    # ORG_LOOKUP_AUDIENCE and whose azp is ORG_LOOKUP_CLIENT_ID; signature, iss
    # and exp are verified in full. The general JWT middleware REFUSES this
    # audience and this client on every other path. DORMANT (503) while the
    # client id is empty, i.e. until that Keycloak client exists.
    ORG_LOOKUP_AUDIENCE: str = "contact-ops-org-lookup"
    ORG_LOOKUP_CLIENT_ID: str = ""
    # Ops-Center app provisioning (contract D): Ops-Center creates org tenants
    # and removes members through /api/v1/provisioning/workspaces, and members
    # are admitted at sign-in from Ops-Center's entitlements answer. DORMANT
    # while PROVISIONING_ENABLED is off: every provisioning path answers 404
    # and nothing reads Ops-Center. With the flag on and the secret unset or
    # under 32 bytes, the routes answer 503. PROVISIONING_JWT_SECRET is the
    # value Ops-Center holds as PROVISIONING_CONTACT_OPS_JWT_SECRET (HS256,
    # iss "ops-center", aud "contact-ops").
    PROVISIONING_ENABLED: bool = False
    PROVISIONING_JWT_SECRET: str = ""
    # Member admission at sign-in (contract D P5): with PROVISIONING_ENABLED on
    # and this URL set (Ops-Center's GET /api/v1/entitlements, internal
    # address), the first request of each new person token reads that
    # person's answer with their own token, once per org tenant here, and
    # admits them to every org whose answer lists contact_ops_access. Empty:
    # no read, no admission (removal still works through the DELETE route).
    OPS_CENTER_ENTITLEMENTS_URL: str = ""
    OPS_CENTER_ENTITLEMENTS_TIMEOUT_SECONDS: float = 3.0
    # The person's own bearer goes ONLY to these internal Ops-Center hosts
    # (comma-separated, exact host names, case-insensitive). The URL above must
    # be https to one of them, or plain http to a single-label internal service
    # name (e.g. ops-center-backend) on the list. Anything else, or an empty
    # list, fails closed: no read, no admission, one log line.
    OPS_CENTER_ALLOWED_HOSTS: Annotated[list[str], NoDecode] = []
    # Upper bound on org tenants asked about per token (one read each).
    PROVISIONING_ADMISSION_MAX_ORGS: int = 25

    # Tenant resolution
    TENANT_GUC_NAME: str = "app.tenant_id"
    # Actor identity GUC. Set alongside TENANT_GUC_NAME on every RLS-subject
    # session so the DB layer can attribute writes to a uc_uid (and so future
    # uc_uid-aware RLS policies have the value available). Phase 4.0a only sets
    # it; no policy references it yet.
    UC_UID_GUC_NAME: str = "app.uc_uid"

    # --- Phase 4.3 workspace-access controls ---
    # azp/client_id allow-list (design §5): only these Keycloak clients may
    # present a tenant_id claim, so a rogue uchub client cannot forge a
    # workspace binding. Warn-only until TENANT_CLAIM_AZP_ENFORCE is flipped on
    # (so real azp values are observed in logs before any hard rejection).
    TENANT_CLAIM_ALLOWED_AZP: list[str] = [
        "contact-ops-app",
        "contact-ops-switch",
        "contact-ops-mcp",
    ]
    TENANT_CLAIM_AZP_ENFORCE: bool = False
    # Membership gate (design §4.4): when True, a human Keycloak session must
    # have an active user_tenant_membership for its tenant or the request is
    # refused. MUST stay False until memberships are seeded, else it locks
    # everyone out; flipped on at activation alongside the seed.
    MEMBERSHIP_GATE_ENFORCED: bool = False
    # Entitlement gate (P-00075 §4 monetization): per-tool plan-tier enforcement
    # at MCP dispatch. The free/paid line is "gate on compute" — cheap work
    # (reads, MCP/UI CRUD, deterministic dedup) is free; our-GPU autonomous
    # agents (ML dedup, enrichment, voice-match, bulk import, connectors) are
    # pro; compliance/SSO/federation are enterprise. The policy lives in
    # contact_ops.mcp.entitlement (single source of truth, also feeds the
    # Brigade manifest). Shadow-first: with this False the gate only LOGS what
    # it WOULD deny (entitlement_would_deny) and allows the call — flip True to
    # enforce. Mirrors the MEMBERSHIP_GATE_ENFORCED rollout caution: a mis-tagged
    # free tool would otherwise hard-lock a paying tenant out of work they expect.
    ENTITLEMENT_ENFORCED: bool = False
    # Deployment mode. "self_host" = an open-source operator running their own
    # cell on their own hardware; entitlement gating is BYPASSED entirely (their
    # server, their data — gating it is pointless and user-hostile). "hosted" =
    # our multi-tenant SaaS where tiers are enforced. Self-host sovereignty is
    # the suite's offline-license story, not a per-tool paywall.
    DEPLOYMENT_MODE: Literal["hosted", "self_host"] = "hosted"
    # Observability (P-00075 ops). Sentry is DORMANT until SENTRY_DSN is set —
    # the entire error-tracking path no-ops with an empty DSN (mirrors the OTLP
    # gating in agents/observability/otel.py). send_default_pii is hardcoded
    # False in init_sentry (NOT a flag): this is multi-tenant contact PII under
    # RLS, so it must never leave the box. APM/profiling default OFF (0.0 sample)
    # until deliberately raised. HTTP request metrics are cheap + safe so they're
    # ON by default; they label by route TEMPLATE (never raw path) to bound
    # cardinality and never carry tenant ids.
    SENTRY_DSN: str = ""
    SENTRY_TRACES_SAMPLE_RATE: float = 0.0
    SENTRY_PROFILES_SAMPLE_RATE: float = 0.0
    METRICS_HTTP_ENABLED: bool = True
    # Boot RLS self-test probe tenants. Configure exactly two distinct UUIDs as
    # a comma-separated env value (for example, ``id-a,id-b``). The runtime
    # role cannot enumerate tenants without a tenant GUC, so boot must not fall
    # back to an unasserted "fewer than two" path.
    RLS_SELFTEST_TENANT_IDS: Annotated[list[str], NoDecode] = []

    @field_validator("RLS_SELFTEST_TENANT_IDS", mode="before")
    @classmethod
    def _parse_rls_selftest_tenant_ids(cls, value: object) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            # Accept the legacy JSON-list spelling (RLS_SELFTEST_TENANT_IDS=["a","b"]) as well as
            # the documented comma-separated form: dogfood's .env used the
            # JSON form until 2026-09-27
            # and the strict parser refused boot on '["a"' (measured, restart loop, 2 min outage).
            cleaned = value.strip().strip("[]")
            return [
                item.strip().strip("\"'")
                for item in cleaned.split(",")
                if item.strip().strip("\"'")
            ]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        raise TypeError("RLS_SELFTEST_TENANT_IDS must be a comma-separated UUID list")

    @field_validator("OPS_CENTER_ALLOWED_HOSTS", mode="before")
    @classmethod
    def _parse_ops_center_allowed_hosts(cls, value: object) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, list):
            return [str(item).strip().lower() for item in value if str(item).strip()]
        raise TypeError("OPS_CENTER_ALLOWED_HOSTS must be a comma-separated host list")

    @field_validator("MCP_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _parse_mcp_allowed_origins(cls, value: object) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [item.strip().rstrip("/") for item in value.split(",") if item.strip()]
        if isinstance(value, list):
            return [str(item).strip().rstrip("/") for item in value if str(item).strip()]
        raise TypeError("MCP_ALLOWED_ORIGINS must be a comma-separated origin list")

    # Keycloak — uchub realm
    KEYCLOAK_ISSUER: str = Field(
        default="",
        description="The exact `iss` claim Keycloak puts on tokens, e.g. "
        "https://auth.unicorncommander.ai/realms/uchub. Used verbatim for "
        "issuer verification; do NOT append /openid-connect.",
    )
    KEYCLOAK_JWKS_URL: str = Field(
        default="",
        description="JWKS endpoint. Typically "
        "{KEYCLOAK_ISSUER}/protocol/openid-connect/certs. If left blank, "
        "derived from KEYCLOAK_ISSUER at startup.",
    )
    KEYCLOAK_CLIENT_ID: str = "contact-ops-mcp"
    KEYCLOAK_AUDIENCE: str | None = None
    # Page clients (F15, ADR 0004): the SPA signs in as contact-ops-app and
    # sends that access token straight to the API; it never does the RFC 8693
    # exchange. A token is accepted on the page path only when typ == "Bearer"
    # and azp is one of these clients (aud is not required: a standard realm
    # does not name the client in its own access token's aud), and then only
    # for a tenant the user is an ACTIVE member of (always, gate or no gate).
    # Empty list = only KEYCLOAK_AUDIENCE is accepted, as before.
    KEYCLOAK_PAGE_CLIENT_IDS: list[str] = ["contact-ops-app"]
    JWKS_CACHE_TTL_SECONDS: int = 300
    JWT_ALLOWED_ALGORITHMS: list[str] = ["RS256"]

    # RFC 9728 resource identifier for the separately-routed MCP host. The
    # default is the dogfood ring; production must set this to its production
    # MCP origin in the deployment environment.
    MCP_CANONICAL_URL: str = "https://mcp.contacts.example.com/mcp"

    # --- Phase 4.3 workspace-switch (silent re-auth) confidential client ---
    # The backend uses this confidential client's client-credentials grant to set
    # a user's tenant_id/tenant_slug attributes via the Keycloak Admin REST API
    # on a workspace switch; the SPA then does a prompt=none signinSilent so the
    # existing contact-ops-app User Attribute mappers stamp the new claims. The
    # token URL and Admin REST base are derived from KEYCLOAK_ISSUER at call time
    # (see api/auth.py: _kc_token_url / _kc_admin_user_url) — no separate base URL
    # setting is needed. Created by scripts/keycloak/setup_contact_ops_switch.sh.
    # When KEYCLOAK_SWITCH_CLIENT_SECRET is empty the switch endpoint is INERT
    # (returns 503), so deploying this code before the KC client exists is safe.
    KEYCLOAK_SWITCH_CLIENT_ID: str = "contact-ops-switch"
    KEYCLOAK_SWITCH_CLIENT_SECRET: str = ""

    # OBO trust — which upstream client IDs are allowed to act on behalf of
    # users via RFC 8693 token exchange. Empty by default; ops sets this.
    TRUSTED_MCP_CLIENTS: list[str] = []

    # Service mode — TRUE means JWT validation is bypassed and a fake
    # standalone user is used. Refuses to enable in `prod`.
    STANDALONE_MODE: bool = False
    # Mount the operator debug router (api/test/*) only when explicitly on.
    # Default off in every environment; CI/dev opt in per env var. Refused
    # in `prod` by the validator below (defense in depth, the mount is
    # additionally gated by this flag).
    ENABLE_TEST_ROUTES: bool = False
    STANDALONE_TENANT_ID: str = "00000000-0000-0000-0000-000000000001"
    STANDALONE_USER_ID: str = "standalone-user"

    # CORS — empty by default. Set to a list of origins in dev/prod via env.
    CORS_ORIGINS: list[str] = []
    CORS_ALLOW_CREDENTIALS: bool = False
    # Additional browser origins allowed to use the hosted MCP transport.
    # Accepts a comma-separated env value; the app's own web and MCP origins
    # are allowed automatically.
    MCP_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = []

    # Qdrant
    QDRANT_URL: str = "http://unicorn-qdrant:6333"
    QDRANT_API_KEY: str = ""

    # Voice consent token signing secret (Phase 3.2, CNT-VC-1). HS256 key for
    # the short-lived JWT that proves a person went through the consent UI
    # before ``enroll_voice``. DORMANT by default: while empty, no consent
    # token can be issued or verified (enroll_voice answers
    # CONSENT_TOKEN_INVALID); a missing secret never stops the app from
    # starting, and a prod build logs a startup warning (see
    # get_voice_consent_service). Must be at least 32 bytes. Never put a
    # real secret in this repo; tests use a generated value.
    VOICE_CONSENT_JWT_SECRET: str = ""

    # FalkorDB — on gpu-server (per Brigade pattern). Tenancy mode + per-org
    # graph naming match Meeting-Ops convention.
    FALKORDB_URL: str = "redis://unicorn-falkordb:6379"
    FALKORDB_GRAPH_MODE: Literal["shared", "per_org_graph", "per_org_instance"] = (
        "per_org_graph"
    )
    FALKORDB_GRAPH_PREFIX: str = "contact_ops__"

    # Garage object storage
    GARAGE_ENDPOINT: str = "http://unicorn-garage:3900"
    GARAGE_ADMIN_ENDPOINT: str = "http://unicorn-garage:3903"
    GARAGE_ACCESS_KEY: str = ""
    GARAGE_SECRET_KEY: str = ""
    # Garage admin-API bearer token (v1). Promoted from a getattr in
    # garage_lifecycle.py to a real field. Empty = the control plane cannot call
    # the admin API, so auto-provision no-ops.
    GARAGE_ADMIN_TOKEN: str = ""
    # Per-tenant storage auto-provisioning (P-00075). DORMANT by default: with
    # this False, tenant signup never touches Garage (a self-served tenant's
    # photo/voice buckets simply aren't created until the flag is flipped + the
    # backfill CLI is run). It also no-ops when DEPLOYMENT_MODE=self_host (the
    # operator owns Garage), in STANDALONE/local-fs mode, when the admin token is
    # absent, or when GARAGE_ACCESS_KEY is still the placeholder sentinel.
    GARAGE_AUTO_PROVISION: bool = False
    # shared_key (default, NO schema change): grant the existing shared
    # GARAGE_ACCESS_KEY on each per-tenant bucket. per_tenant_key (dormant/future)
    # mints a dedicated key per tenant (needs a secret store + the 0042
    # garage_access_key_id column — not wired in v1).
    GARAGE_PROVISION_MODE: Literal["shared_key", "per_tenant_key"] = "shared_key"
    # Transactional email (P-00075). DORMANT by default: with POSTMARK_SERVER_TOKEN
    # unset OR EMAIL_SENDING_ENABLED false, the provider is a Noop that logs
    # `email_would_send` and never calls out (mirrors keycloak_admin.is_configured
    # + the entitlement shadow-first posture). Scope is APP-generated mail (member
    # invites, GDPR/DSR notices) — account verify/reset are Keycloak's job. EMAIL_FROM
    # MUST be a confirmed Postmark Sender Signature before flipping sending on, or
    # every send 422s. Reuse the suite's ONE shared Postmark server token.
    POSTMARK_SERVER_TOKEN: str = ""
    EMAIL_FROM: str = "REMOVED"
    EMAIL_SENDING_ENABLED: bool = False
    EMAIL_MESSAGE_STREAM: str = "outbound"
    # When false (default) invite_workspace_member keeps the USER_NOT_REGISTERED
    # hard-reject for brand-new emails; true enables pending-invite emails (the
    # pending-invitations table lands with the Signup milestone).
    EMAIL_INVITES_ALLOW_PENDING: bool = False
    # Internet-exposure hardening (P-00075). Four independent middlewares/guards,
    # ALL dormant by default (each *_ENABLED=False; main.py only mounts the ones
    # that are on) + shadow-first where they can block, so flipping them on is a
    # config exercise. See contact_ops/middleware/{security_headers,body_size,
    # rate_limit}.py + contact_ops/security/ssrf.py.
    # -- security response headers --
    SECURITY_HEADERS_ENABLED: bool = False
    SECURITY_HEADERS_SHADOW_MODE: bool = True  # log would-set, attach nothing
    SECURITY_HSTS_ENABLED: bool = False  # never pin HTTPS in dev/self-host over http
    CONTENT_SECURITY_POLICY: str = "default-src 'none'; frame-ancestors 'none'"
    # -- request body size cap --
    BODY_SIZE_LIMIT_ENABLED: bool = False
    BODY_SIZE_SHADOW_MODE: bool = True  # log would-413, allow through
    MAX_REQUEST_BODY_BYTES: int = 10485760  # 10 MiB global default
    BODY_SIZE_PATH_OVERRIDES: dict[str, int] = {}  # path-prefix -> larger cap (bulk import)
    # -- rate limiting (Redis-backed) --
    RATE_LIMIT_ENABLED: bool = False
    RATE_LIMIT_SHADOW: bool = True  # log would-block, allow
    RATE_LIMIT_DEFAULT: str = "120/minute"
    TRUSTED_PROXY_IPS: list[str] = []  # Traefik IP/CIDR; only then trust X-Forwarded-For
    # -- SSRF egress guard --
    SSRF_GUARD_ENABLED: bool = False
    SSRF_SHADOW: bool = True  # log ssrf_would_block, allow — observe internal targets first
    SSRF_HTTPS_ONLY: bool = False  # suite uses http:// internal URLs
    SSRF_ALLOW_PRIVATE_NETWORKS: bool = False  # block private once enabled; allowlist re-permits
    # Suite-internal egress hosts that bypass the IP check (so federation/CardDAV
    # to private targets keeps working when the guard is enforced).
    SSRF_ALLOWED_HOSTS: list[str] = []
    # -- MCP file imports (import_contacts with file_uri) --
    # Server-side directory the MCP import_contacts tool may read vCard/CSV files
    # from. Unset (default) = file-based MCP imports are refused; clients upload
    # through the REST import API instead. When set, file_uri must be a relative
    # name that resolves (symlinks followed) to a file inside this directory.
    IMPORT_STAGING_DIR: str | None = None
    # Stale import-job reaper (CO-SILENT-P2). An import_contacts job runs as an
    # in-process asyncio task; if the API process dies mid-import the row stays
    # "running" forever. The reaper (run at startup + on the Celery beat) fails
    # jobs still "running" with no live worker for longer than this age, with
    # reason "worker stopped". Generous by design: a legitimately long import
    # must never be reaped, so the window must exceed the worst-case import.
    IMPORT_JOB_REAPER_MAX_AGE_HOURS: float = 6.0
    # Billing / metering (P-00075). Suite-credits + Pro-allowance model: CO's
    # metered GPU ops (the entitlement _PRO_TOOLS) emit usage to the shared suite
    # Lago and check a per-plan quota. DORMANT by default: BILLING_PROVIDER
    # 'manual' is a Noop (logs billing_would_emit, zero external calls); the Lago
    # provider also self-disables when LAGO_API_URL/KEY are blank. The quota gate
    # is shadow-first (BILLING_QUOTA_ENFORCED false → log quota_would_deny, allow)
    # and self_host bypasses both metering AND quota. Plan numbers live in
    # contact_ops/billing/catalog.py (tune later); the tier model is reused from
    # entitlement.py, never forked.
    BILLING_PROVIDER: Literal["manual", "lago", "federated"] = "manual"
    LAGO_API_URL: str = ""  # e.g. http://unicorn-lago-api:3000 (internal)
    LAGO_API_KEY: str = ""  # CO-scoped suite Lago key; empty = Lago leg inert
    BILLING_QUOTA_ENFORCED: bool = False
    # Authenticating inbound Lago webhooks (subscription.created / terminated ->
    # plan_tier). This is a MONEY path — an unauthenticated caller must NEVER be
    # able to move a tenant's entitlement, so POST /api/webhooks/lago FAILS CLOSED
    # (503) until it can verify a signature. Real Lago signs every delivery with a
    # per-payload RS256 JWT and publishes its public key at
    # {LAGO_API_URL}/webhooks/public_key; the DEFAULT auth path fetches+caches
    # that key (or uses LAGO_WEBHOOK_PUBLIC_KEY, a raw or base64-encoded PEM, to
    # skip the fetch) and verifies the X-Lago-Signature JWT, rejecting an invalid
    # signature (401). LAGO_WEBHOOK_STATIC_SECRET is an OPT-IN escape hatch: when
    # set, the endpoint constant-time-compares that shared secret against the
    # X-Lago-Signature header INSTEAD of JWT verification — only for deployments
    # where a trusted proxy/sidecar already validated the real signature and
    # injects the secret. Blank (default) => real JWT verification.
    LAGO_WEBHOOK_PUBLIC_KEY: str = ""
    LAGO_WEBHOOK_STATIC_SECRET: str = ""

    # GDPR compliance engine (P-00075). DORMANT master switch for the Art.17
    # erasure + Art.15 export tools. With COMPLIANCE_ENGINE_ENABLED False the
    # erase tool takes the immediate glass-break path (still honest); True turns
    # on the two-phase tombstone (mark + grace, the sweep purges later) so the
    # returned undo window is REAL. ERASURE_GRACE_DAYS is that window;
    # EXPORT_SIGNED_URL_TTL_SECONDS bounds the Garage download link lifetime.
    COMPLIANCE_ENGINE_ENABLED: bool = False
    ERASURE_GRACE_DAYS: int = 30
    EXPORT_SIGNED_URL_TTL_SECONDS: int = 900
    # GDPR compliance — retention sweep (Art.17 grace-purge + Art.5(1)(e)
    # storage limitation). DORMANT by default, mirroring the entitlement/billing
    # "present but OFF" posture. RETENTION_SWEEP_ENABLED gates the daily Celery
    # beat task (contact_ops.agents.retention_sweep) at the top level: with it
    # False the task logs `retention_sweep_disabled` and touches nothing.
    # RETENTION_SWEEP_SHADOW (default True) is the second safety: even with the
    # sweep ENABLED, shadow mode only LOGS `retention_would_purge` with counts
    # and purges NOTHING — flip it False to actually hard-purge. This two-flag
    # rollout matches MEMBERSHIP_GATE_ENFORCED / ENTITLEMENT_ENFORCED: observe in
    # logs first, enforce second. The sweep enumerates tenants via the admin
    # (BYPASSRLS) MIGRATION_DATABASE_URL then purges RLS-bound under the app role;
    # it NEVER touches legal_hold rows or the non-expiring retention classes.
    RETENTION_SWEEP_ENABLED: bool = False
    RETENTION_SWEEP_SHADOW: bool = True
    # TTL scope is a comma-separated list of exact person-tenant tag slugs.
    # Empty/unset is fail-closed: the tombstone grace branch still runs, but
    # the retention-ageing branch selects nobody until an explicit tag scope is
    # configured. This is intentionally tag-based because persons do not carry
    # a usable lead-origin column today.
    RETENTION_SWEEP_TTL_SCOPE: str = ""
    # Dedup BATCH agent master flag, same "present but OFF" posture. The
    # agent-execution bridge (contact_ops.agents.agent_tasks.run_dedup) is wired
    # into the beat schedule, but DORMANT until this is True: with it False the
    # task logs `dedup_agent_disabled` and enumerates/executes nothing. When on,
    # it runs DedupAgent.execute per tenant under RLS through the full
    # governance path (circuit breaker, workspace kill-switch, trust ladder).
    # Proposals land in the approval inbox; the agent starts at T0_PROBATION so
    # nothing auto-applies. Scoring uses the pure-Python fallback in
    # splink_runner (Splink/DuckDB are an optional precision upgrade not in the
    # API image).
    DEDUP_AGENT_ENABLED: bool = False
    # Calibration daemon (trust-ladder self-calibration) two-flag rollout, same
    # observe-before-enforce posture as RETENTION_SWEEP. CALIBRATION_ENABLED gates
    # the global run_calibration task at the top level: with it False the task
    # logs `calibration_disabled` and touches nothing. CALIBRATION_SHADOW (default
    # True) is the second safety: even when ENABLED, shadow mode still updates
    # posteriors + drift state (observations) but only LOGS the tier changes it
    # WOULD make (`calibration_would_demote` / `_would_promote`) without emitting
    # an action_event or changing any agent_trust.current_tier. Flip SHADOW False
    # only after observing the would-be tier changes in the logs: this is the one
    # path that auto-applies autonomy changes (demotions) fleet-wide. The daemon
    # runs as a GLOBAL platform pass under the admin/BYPASSRLS DSN (calibration_run_log
    # is platform-tenant), not per-tenant through the agent-execution bridge.
    CALIBRATION_ENABLED: bool = False
    CALIBRATION_SHADOW: bool = True
    # Per-class TTL (days) for the retention-ageing path, measured from
    # last_interaction_at (falling back to created_at). 'ephemeral_30d' → 30,
    # 'operational_2y' → 730. 'legal_hold' / 'hipaa_6y' / 'indefinite' are
    # NON-EXPIRING and excluded from the sweep entirely (hard invariant, not a
    # tunable). Defaults match the class names so the numbers are self-evident;
    # they're settings only so an operator can lengthen a grace window without a
    # code change.
    RETENTION_EPHEMERAL_TTL_DAYS: int = 30
    RETENTION_OPERATIONAL_TTL_DAYS: int = 730
    # Max persons purged per tenant per tick. Bounds blast radius + keeps each
    # daily run cheap; the backlog drains over subsequent days. Raise for a
    # one-off catch-up, then lower again.
    RETENTION_SWEEP_BATCH_LIMIT: int = 500

    # Graph-sync outbox drain. The GraphSyncWorker (contact_ops.agents.graph_sync)
    # drains ``graph_sync_outbox`` into each tenant's FalkorDB graph, but nothing
    # scheduled it — so the outbox could only grow. A Celery beat task
    # (contact_ops.agents.graph_sync_drain.run_graph_sync) now runs it. UNLIKE the
    # dedup/retention/calibration flags this defaults True: the drain is
    # non-destructive (idempotent Cypher upserts, per-row retry + DLQ) and a cheap
    # no-op when the outbox is empty (it never opens a FalkorDB connection with
    # zero rows), so leaving it OFF would just let the outbox grow again. Flip it
    # False to pause draining (e.g. FalkorDB maintenance). The drain reads across
    # tenants under the admin/BYPASSRLS MIGRATION_DATABASE_URL; each row carries
    # its own tenant_id + graph_name, so the write still lands in the right graph.
    GRAPH_SYNC_DRAIN_ENABLED: bool = True
    # Rows drained per beat tick. Bounds each tick's blast radius; the backlog
    # drains over subsequent ticks (the task runs every minute).
    GRAPH_SYNC_DRAIN_BATCH_LIMIT: int = 500

    # Data Intel federation (Phase 3+; stubs only in Phase 0)
    DATA_INTEL_BASE_URL: str = ""
    DATA_INTEL_CLIENT_ID: str = "contact-ops-publisher"
    DATA_INTEL_TOKEN_EXCHANGE_URL: str = ""

    # Brigade ecosystem registry (per the federation integration spec the
    # ecosystem standardizes on brigade.unicorncommander.ai as the gateway).
    BRIGADE_REGISTRY_URL: str = "https://brigade.unicorncommander.ai/api/registry/services"
    BRIGADE_SERVICE_TOKEN: str = ""
    # Brigade-JWT verifier inputs (used by the verifier the follow-up Codex
    # prompt ships). expected_audience MUST match what Brigade signs tokens
    # with for THIS app; pick a stable string and never change it.
    BRIGADE_TRUSTED_ISSUER: str = "https://brigade.unicorncommander.ai"
    # Multi-issuer trust (CSV). When set, Contact-Ops accepts Brigade JWTs from
    # ANY listed issuer (e.g. a customer broker + the dogfood broker during a
    # sovereign-federation migration) — each verified against its OWN JWKS and
    # bound to its own keys, so a token's signing key MUST belong to the issuer
    # it claims (see brigade_jwt_verifier: the iss-key-mismatch guard blocks one
    # trusted broker from impersonating another). Empty -> falls back to the
    # singular BRIGADE_TRUSTED_ISSUER. Inert unless set: backward compatible.
    BRIGADE_TRUSTED_ISSUERS: str = ""
    BRIGADE_JWKS_URL: str = "https://brigade.unicorncommander.ai/.well-known/jwks.json"
    BRIGADE_EXPECTED_AUDIENCE: str = "contact-ops"

    # Seed data
    SEED_OWNER_USER_ID: str = "00000000-0000-0000-0000-000000000001"

    @field_validator("KEYCLOAK_JWKS_URL", mode="before")
    @classmethod
    def _derive_jwks_url(cls, v: str, info) -> str:  # type: ignore[no-untyped-def]
        if v:
            return v
        issuer = info.data.get("KEYCLOAK_ISSUER", "")
        if issuer:
            return f"{issuer.rstrip('/')}/protocol/openid-connect/certs"
        return ""

    @field_validator("MCP_CANONICAL_URL")
    @classmethod
    def _validate_mcp_canonical_url(cls, value: str) -> str:
        """Reject malformed resource URLs before they reach HTTP headers."""
        value = value.strip()
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.path.rstrip("/") != "/mcp"
            or parsed.query
            or parsed.fragment
            or any(char in value for char in "\r\n\x00")
            or "@" in parsed.netloc
        ):
            raise ValueError(
                "MCP_CANONICAL_URL must be an http(s) URL for the /mcp endpoint "
                "without query, fragment, or userinfo"
            )
        return f"{parsed.scheme}://{parsed.netloc}/mcp"

    @field_validator("KEYCLOAK_AUDIENCE", mode="before")
    @classmethod
    def _default_audience(cls, v: str | None, info) -> str:  # type: ignore[no-untyped-def]
        if v:
            return v
        client_id = info.data.get("KEYCLOAK_CLIENT_ID", "contact-ops-mcp")
        return client_id if isinstance(client_id, str) else "contact-ops-mcp"

    @model_validator(mode="after")
    def _fail_closed_standalone(self) -> Settings:
        if self.STANDALONE_MODE and self.ENV == "prod":
            raise ValueError(
                "STANDALONE_MODE=true is not permitted when ENV=prod. "
                "Set STANDALONE_MODE=false or change ENV."
            )
        return self

    @model_validator(mode="after")
    def _fail_closed_test_routes(self) -> Settings:
        if self.ENABLE_TEST_ROUTES and self.ENV == "prod":
            raise ValueError(
                "ENABLE_TEST_ROUTES=true is not permitted when ENV=prod. "
                "The operator debug router (api/test/*) must stay off in "
                "production; set ENABLE_TEST_ROUTES=false or change ENV."
            )
        return self

    @model_validator(mode="after")
    def _reject_wildcard_cors_with_credentials(self) -> Settings:
        # CO-CONFIG-F2: browsers reject credentialed wildcard CORS, and
        # main.py's CORS comment promises this exact refusal at startup.
        if self.CORS_ALLOW_CREDENTIALS and "*" in self.CORS_ORIGINS:
            raise ValueError(
                "CORS_ORIGINS must not contain '*' while "
                "CORS_ALLOW_CREDENTIALS=true. Browsers reject credentialed "
                "wildcard CORS. List explicit origins instead, or set "
                "CORS_ALLOW_CREDENTIALS=false."
            )
        return self

    @model_validator(mode="after")
    def _require_keycloak_in_non_standalone(self) -> Settings:
        if not self.STANDALONE_MODE and not self.KEYCLOAK_ISSUER:
            raise ValueError(
                "KEYCLOAK_ISSUER is required when STANDALONE_MODE=false. "
                "Set it to your realm URL, e.g. "
                "https://auth.unicorncommander.ai/realms/uchub"
            )
        return self

    @model_validator(mode="after")
    def _require_connector_key_in_non_standalone(self) -> Settings:
        has_legacy_key = bool(self.CONNECTOR_ENCRYPTION_KEY.strip())
        has_keyring = bool(self.CONNECTOR_ENCRYPTION_KEYS.strip())
        if not self.STANDALONE_MODE and self.ENV != "test" and not (
            has_legacy_key or has_keyring
        ):
            raise ValueError(
                "CONNECTOR_ENCRYPTION_KEY or CONNECTOR_ENCRYPTION_KEYS is required "
                "when STANDALONE_MODE=false. "
                "Generate one with: python -c \"from cryptography.fernet import Fernet; "
                "print(Fernet.generate_key().decode())\""
            )
        return self

    @model_validator(mode="after")
    def _default_audit_url(self) -> Settings:
        if self.AUDIT_DATABASE_URL is None:
            self.AUDIT_DATABASE_URL = self.DATABASE_URL
        return self

    @property
    def is_development(self) -> bool:
        return self.ENV in ("dev", "test")

    @property
    def connector_encryption_keyring(self) -> tuple[str, ...]:
        """Return the ordered connector key ring without exposing key material.

        ``CONNECTOR_ENCRYPTION_KEYS`` is deliberately a JSON string setting
        instead of a Pydantic ``list[str]``. That keeps one unambiguous dotenv,
        Compose, worker, and beat representation while still making ordering
        explicit. The first key encrypts new payloads; all remaining keys only
        decrypt existing payloads. The legacy single key is used only when the
        ring is absent.

        Errors are intentionally generic: configuration exceptions must never
        echo a key (or the raw ring) into process logs.
        """

        raw_ring = self.CONNECTOR_ENCRYPTION_KEYS.strip()
        if raw_ring:
            try:
                parsed = json.loads(raw_ring)
            except (json.JSONDecodeError, TypeError) as exc:
                raise RuntimeError(
                    "CONNECTOR_ENCRYPTION_KEYS must be a JSON array of Fernet keys"
                ) from exc
            if not isinstance(parsed, list) or not parsed:
                raise RuntimeError(
                    "CONNECTOR_ENCRYPTION_KEYS must be a non-empty JSON array"
                )
            if any(not isinstance(item, str) or not item.strip() for item in parsed):
                raise RuntimeError(
                    "CONNECTOR_ENCRYPTION_KEYS entries must be non-empty strings"
                )
            keys = tuple(item.strip() for item in parsed)
        else:
            legacy = self.CONNECTOR_ENCRYPTION_KEY.strip()
            keys = (legacy,) if legacy else ()

        if len(set(keys)) != len(keys):
            raise RuntimeError("connector encryption key ring contains duplicate keys")

        # Fernet keys are URL-safe base64 encodings of exactly 32 bytes. Validate
        # with the standard library so every Settings consumer fails at the same
        # process-start boundary, before any connector payload is touched.
        for key in keys:
            try:
                decoded = base64.b64decode(
                    key.encode("ascii"),
                    altchars=b"-_",
                    validate=True,
                )
            except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
                raise RuntimeError("connector encryption key configuration is invalid") from exc
            if len(decoded) != 32:
                raise RuntimeError("connector encryption key configuration is invalid")

        return keys


def controls_summary(settings: Settings) -> dict[str, bool]:
    """CO-CONFIG-F3: on/off state of the optional protections, for boot log.

    Names and booleans only. Never include a secret, URL, or origin value;
    the caller logs the result directly (event ``contact_ops_controls``).
    """
    return {
        "rate_limit_enabled": settings.RATE_LIMIT_ENABLED,
        "rate_limit_shadow": settings.RATE_LIMIT_SHADOW,
        "security_headers_enabled": settings.SECURITY_HEADERS_ENABLED,
        "security_headers_shadow": settings.SECURITY_HEADERS_SHADOW_MODE,
        "ssrf_guard_enabled": settings.SSRF_GUARD_ENABLED,
        "ssrf_shadow": settings.SSRF_SHADOW,
        "body_size_limit_enabled": settings.BODY_SIZE_LIMIT_ENABLED,
        "body_size_shadow": settings.BODY_SIZE_SHADOW_MODE,
        "entitlement_enforced": settings.ENTITLEMENT_ENFORCED,
        "billing_quota_enforced": settings.BILLING_QUOTA_ENFORCED,
        "membership_gate_enforced": settings.MEMBERSHIP_GATE_ENFORCED,
        "retention_sweep_enabled": settings.RETENTION_SWEEP_ENABLED,
        "retention_sweep_shadow": settings.RETENTION_SWEEP_SHADOW,
        "cors_origins_empty": not bool(settings.CORS_ORIGINS),
        "test_routes_enabled": settings.ENABLE_TEST_ROUTES,
    }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    # Validate the shared key contract once at process start. Exceptions are
    # generic and never contain the configured keys.
    _ = settings.connector_encryption_keyring
    return settings
