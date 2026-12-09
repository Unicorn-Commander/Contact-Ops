<h1 align="center">Contact-Ops</h1>

<p align="center">
  <strong>A self-hosted contact and identity registry for a small company and the AI agents that work with it.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="Apache-2.0 license">
  <img src="https://img.shields.io/badge/frontend-React%20%2B%20TypeScript-61dafb.svg" alt="React and TypeScript frontend">
  <img src="https://img.shields.io/badge/backend-FastAPI-009688.svg" alt="FastAPI backend">
  <img src="https://img.shields.io/badge/agents-MCP--native-ff6b35.svg" alt="MCP-native agent surface">
</p>

<p align="center">
  <a href="#what-it-does-today">What it does today</a> ·
  <a href="#part-of-unicorn-commander">Part of Unicorn Commander</a> ·
  <a href="#run-it-yourself">Run it yourself</a> ·
  <a href="#multi-user-and-multi-tenant">Multi-user and multi-tenant</a> ·
  <a href="#hosted-version">Hosted version</a> ·
  <a href="#contributing">Contributing</a>
</p>

Contact-Ops keeps the people, organizations, emails, phones, identifiers, and relationships of a small company in one canonical, tenant-scoped record. Humans and AI agents work on the same data through the same surface: agents read and write through an authenticated Model Context Protocol (MCP) endpoint, and changes they make land in a review queue where a person approves, rejects, or snoozes them before anything becomes canonical. The project is early: the review queue, the confidence-driven approver, and the import connectors work today, while the optional AI analyst and some background agents are switch-gated and off by default.

## What it does today

- **Canonical people and organizations.** Each person and organization record stores identity fields, emails, phones, postal addresses, identifiers, URLs, names, tags, and relationships, scoped to the tenant that owns it.
- **Agent access through MCP.** An HTTP MCP endpoint at `/mcp` accepts JSON-RPC 2.0 `initialize`, `tools/list`, and `tools/call`. The current source registers well over 100 tools, including `search_people`, `get_person`, `search_organizations`, `graph_overview`, `shortest_path`, `who_knows`, `mutual_connections`, `suggest_intro`, `find_duplicates_graph`, `propose_vcard_records`, `propose_csv_records`, `pull_connector_now`, `list_pending_proposals`, `approve_proposal`, `reject_proposal`, `get_proposal_evidence`, and `issue_personal_access_token`.
- **Human review queue.** Imports and connector pulls emit proposals with evidence. A person approves, rejects, or snoozes them, one by one or in bulk, and can undo a same-session approval within a 30-second window.
- **Confidence-driven auto-apply.** A background approver auto-applies a proposal only when its confidence is 0.95 or higher, it is `reversible` or `reversible_24h`, it is not HIPAA-flagged, it is not cross-tenant, it has no parent proposal, it has no open conflict, and the tenant has not disabled auto-apply. An agent auto-apply can be undone within five minutes.
- **Source-aware imports.** vCard and CSV files import as proposals that wait for review unless the import sets `auto_approve`. Connectors pull from iCloud, Microsoft 365, and Google People and record every run.
- **Duplicate discovery and merge.** Tools find duplicate candidates and merge them; merges stay reversible for a bounded window.
- **Append-only audit.** Every mutation writes an `action_event` row. The table is append-only at the database role level: the application role cannot update or delete audit rows.
- **Relationship graph.** A FalkorDB projection of the relationship data answers path and introduction queries such as `shortest_path`, `who_knows`, `mutual_connections`, and `suggest_intro`.
- **Optional AI Contacts Analyst.** A streaming chat endpoint (`POST /chat`, server-sent events) talks to an OpenAI-compatible chat model. The analyst's curated tools are reads plus `propose_merge`, which lands in the review queue. It has no direct writes. This feature is off until you configure an OpenAI-compatible endpoint.

## Part of Unicorn Commander

Contact-Ops is one app in an open-source suite called Unicorn Commander. The suite is designed to share one sign-in: every app authenticates through Keycloak, and the same identity works across apps. Each app also exposes its operations to AI agents through MCP, so an agent that holds a token for one app can be granted scoped access to another. Contact-Ops can additionally register with the optional Brigade federation to publish its agent capabilities to the rest of the suite.

## Run it yourself

The supported stranger install is a single Docker Compose file: [`docker-compose.selfhost.yml`](docker-compose.selfhost.yml). It bundles everything: Postgres 16 with pgvector, Redis, FalkorDB, Qdrant, Garage object storage, Keycloak, the FastAPI API and MCP server, and the React web UI. All three browser-facing ports bind to loopback only.

Requirements: Docker Engine with the Compose plugin and `curl`.

From the repository root:

```bash
cp deploy/selfcontained/.env.selfcontained.template .env
```

The template at [`deploy/selfcontained/.env.selfcontained.template`](deploy/selfcontained/.env.selfcontained.template) ships with blank secret values. At minimum, fill in the blank secret values, including `PG_ADMIN_PASSWORD`, `CO_RUNTIME_PASSWORD`, `KC_ADMIN_PASS`, `KEYCLOAK_BOOTSTRAP_ADMIN_PASSWORD`, `KEYCLOAK_SWITCH_CLIENT_SECRET`, `QDRANT_API_KEY`, `GARAGE_RPC_SECRET`, `GARAGE_ADMIN_TOKEN`, and `CONNECTOR_ENCRYPTION_KEY`, with fresh values you generate locally (for example with `openssl rand -hex 24`). The three database URLs (`DATABASE_URL`, `AUDIT_DATABASE_URL`, `MIGRATION_DATABASE_URL`) are pre-filled in the template and pick up the passwords once you set them. The root [`.env.example`](.env.example) is a shorter example that omits several of these.

```bash
docker compose -f docker-compose.selfhost.yml up -d --build
```

Before the API accepts traffic, a one-shot `contact-ops-db-bootstrap` service runs `alembic upgrade head` and seeds two strict row-level-security probe tenants. The Keycloak bootstrap service creates the realm and a first admin before the API starts.

When it is up, check the API readiness probe:

```bash
curl -fsS http://127.0.0.1:8501/health/ready
```

It returns `"status": "ready"` when all dependencies are up. The other endpoints:

- UI: `http://127.0.0.1:3000/`
- OIDC issuer: `http://contact-ops.localhost:8080/realms/contact-ops`

Sign in at the UI with the bootstrap admin (`KEYCLOAK_BOOTSTRAP_ADMIN_USERNAME`, which is `admin` in the template) and the password you generated. A user with no workspace yet can create their personal one on first sign-in:

```bash
curl -fsS -X POST http://127.0.0.1:8501/api/auth/onboard
```

Self-registration is off by default (`SIGNUP_ENABLED=false`); set it to `true` in `.env` before the first `up` if you want the registration screen on the login page.

To stop the cell:

```bash
docker compose -f docker-compose.selfhost.yml down
```

## Run from source

For backend development, [`docker-compose.yml`](docker-compose.yml) publishes Postgres on port 5432 and Redis on port 6379 and sets `STANDALONE_MODE=true` for the API service. `STANDALONE_MODE` skips JWT validation and is refused at startup when `ENV=prod`, so it is a development-only switch. The API in that file is built as an image, not a live source mount. [CONTRIBUTING.md](CONTRIBUTING.md) covers the full development workflow and the checks to run before opening a pull request.

## Multi-user and multi-tenant

Contact-Ops is multi-tenant by construction. Every tenant-scoped table carries a tenant column and a Postgres row-level-security policy that compares it against the current tenant, which the application sets from the signed-in user's JWT claim, never from a request header. Policies are forced on, so they apply to the table owner as well. A tenant sees its own people, organizations, and proposals, and nothing else.

Members belong to a workspace (tenant) with a role: `CLIENT`, `STAFF`, `MANAGER` or `ADMIN` (backend mcp/rbac.py). The application reads that role from the JWT claim and enforces the ladder on every MCP tool: most reads are available to `CLIENT`, while mutations require `STAFF` or higher, and cross-workspace actions are reserved for the platform `ADMIN`. Workspace membership is managed through MCP tools such as `grant_workspace_access`, `invite_workspace_member`, `update_workspace_member_role`, and `revoke_workspace_member`, all of which require the `tenant:write` and `membership:write` scopes.

Every mutation is recorded in an append-only `action_event` table with the full actor chain (human, agent, source system) and the evidence that justified it. The application role is granted only `INSERT` and `SELECT` on that table; `UPDATE` and `DELETE` are revoked.

Tenants can be flagged HIPAA mode, which changes merge behavior and is checked at the database level.

## Hosted version

Hosted by Magic Unicorn at https://unicorncommander.ai.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow.

- Backend checks run from `backend/`: `ruff check contact_ops/` and `pytest tests/ -v --tb=short`.
- Frontend checks run from `frontend/`: `npm ci`, `npm run lint`, `npm run test`, and `npm run build`.

Use synthetic data for local development and keep `.env` files, access tokens, OAuth secrets, and connector credentials out of commits and issue reports.

## Security

Please do not report vulnerabilities in a public issue. Use the private vulnerability reporting process in [SECURITY.md](SECURITY.md).

## License

Contact-Ops is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution. The names and logos in this repository are covered by [TRADEMARKS.md](TRADEMARKS.md).
