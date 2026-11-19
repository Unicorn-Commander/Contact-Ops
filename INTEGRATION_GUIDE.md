# Contact-Ops Integration Guide

**Date**: 2026-07-18
**Audience**: Developers of ecosystem apps (Listing-Ops, Crisis-Ops, Project-Ops, Meeting-Ops, Stable, Brigade, Majiks-*) integrating with Contact-Ops MCP.
**Status**: v2.19.x — the MCP tool surface is live (~95 tools across 23 domains). The handshake, OBO infrastructure, and the tools described below are all registered and serving.

For end-user docs (Aaron-as-user) see `docs/USER_GUIDE.md`. For day-to-day Contact-Ops developer workflow see `docs/DEVELOPER_GUIDE.md`. For the architecture summary see `ARCHITECTURE.md`.

---

## 1. What Contact-Ops is for ecosystem apps

Contact-Ops is the canonical person and organization registry. Your app should never store its own copy of "who is this user" or "who is this org" beyond an ID reference. Instead:

- Hold a `contact_ops_person_id` (UUID) or `contact_ops_org_id` per record in your DB.
- Resolve display name / primary email / current employment at render time via `get_person` or `get_org`, with a short local cache (60s typical).
- Push back into Contact-Ops when your app learns something new (new participant in a meeting, new party in a case, new task assignee, new mention).

Each of your app's references to a person also creates an `identifier` row in Contact-Ops with your namespace (e.g., `meeting-ops.session.speaker`, `crisis-ops.case.party`, `project-ops.task.assignee`). This is how Contact-Ops's Dedup Agent knows that "person at Meeting-Ops session 1234 speaker 3" and "person on Project-Ops task assignment 5678" are the same person.

---

## 2. Onboarding your service

### 2.1 Register your service as an MCP client in Keycloak

Contact-Ops trusts five categories of MCP clients in the `uchub` realm on commander:

- `contact-ops-app`, human UI (you don't use this).
- `contact-ops-mcp`, your service's standard MCP client.
- `contact-ops-carddav`, CardDAV adapter (you don't use this).
- `contact-ops-publisher`, outbound to Data Intel (you don't use this).
- `contact-ops-bridge-inbound`, inbound from Data Intel (you don't use this).

For your ecosystem app, register a confidential OIDC client in the `uchub` realm following the Keycloak client bootstrap procedure. The client config should include:

- **Client ID**: `<your-app>-mcp-client` (e.g., `crisis-ops-mcp-client`)
- **Access type**: confidential
- **Service accounts enabled**: yes (for service-to-service calls)
- **Direct access grants**: disabled
- **OAuth 2.0 device authorization**: disabled
- **Resource indicators (RFC 8707) enabled**: yes
- **Token exchange (RFC 8693) enabled**: yes
- **Mapper**: `uc_uid` from user-attributes scope (gives you `uc_uid` in JWT)
- **Allowed audiences**: include `mcp.contacts.example.com`

The specific Keycloak client bootstrap doc lives in another track. For Phase 0, ask Aaron to register your client manually via the Keycloak admin UI at `auth.unicorncommander.ai/admin` (per `~/.claude/projects/-Users-aaronstransky/memory/reference_keycloak_admin.md`).

### 2.2 Obtain an OBO token via RFC 8693 token exchange

When a human in your app triggers an action that needs to call Contact-Ops on their behalf, you exchange the user's access token for a downscoped token that targets Contact-Ops, preserving the actor chain.

```python
import httpx

KEYCLOAK_TOKEN_URL = "https://auth.unicorncommander.ai/realms/uchub/protocol/openid-connect/token"
CONTACT_OPS_AUDIENCE = "mcp.contacts.example.com"

async def exchange_for_contact_ops_token(
    subject_token: str,
    client_id: str,
    client_secret: str,
    requested_scopes: list[str],
) -> str:
    """
    RFC 8693 token exchange. Returns an access token targeting
    Contact-Ops with the original user (and any prior actor chain) preserved
    as a nested `act` claim.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            KEYCLOAK_TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "client_id": client_id,
                "client_secret": client_secret,
                "subject_token": subject_token,
                "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "audience": CONTACT_OPS_AUDIENCE,
                "scope": " ".join(requested_scopes),
            },
        )
        resp.raise_for_status()
        return resp.json()["access_token"]
```

The returned token carries a nested `act` claim recording your service as the immediate actor and the user (or upstream caller) as the authority. Contact-Ops records the full chain in `action_event.actor` and denormalizes the root user into `action_event.human_authority` for inbox filtering.

Example actor chain for a Crisis-Ops case lookup that triggers a Contact-Ops party search:

```json
{
  "sub": "ai-system",
  "act": {
    "sub": "crisis-ops-mcp",
    "act": {
      "sub": "contact-ops-relationship-inference-agent-v1.2",
      "act": {
        "sub": "REMOVED"
      }
    }
  }
}
```

---

## 3. Calling Contact-Ops MCP tools

### 3.1 Endpoint + transport

| Setting | Value |
|---------|-------|
| URL | `https://mcp.contacts.example.com/mcp` |
| Transport | HTTP POST (JSON-RPC 2.0) for tool calls; SSE for tool list / push updates |
| Auth | `Authorization: Bearer <obo-access-token>` from §2.2 |
| Content-Type | `application/json` |
| Resource indicator | Set `resource=https://mcp.contacts.example.com` in the OAuth flow per RFC 8707 |

### 3.2 JSON-RPC envelope

Standard MCP JSON-RPC 2.0:

```json
{
  "jsonrpc": "2.0",
  "id": "request-uuid-1",
  "method": "tools/call",
  "params": {
    "name": "get_person",
    "arguments": {
      "person_id": "01985-...",
      "include": ["emails", "phones", "current_employments"]
    }
  }
}
```

Response on success:

```json
{
  "jsonrpc": "2.0",
  "id": "request-uuid-1",
  "result": {
    "content": [{"type": "text", "text": "<JSON string of result>"}],
    "isError": false
  }
}
```

Response on tool-level error (still HTTP 200; JSON-RPC distinguishes app errors from transport errors):

```json
{
  "jsonrpc": "2.0",
  "id": "request-uuid-1",
  "result": {
    "content": [{"type": "text", "text": "{\"isError\":true,\"code\":\"PERSON_NOT_FOUND\",\"message\":\"...\",\"retryable\":false}"}],
    "isError": true
  }
}
```

JSON-RPC transport errors (malformed envelope, server crash) come back as HTTP 4xx/5xx with a `error` object.

### 3.3 Registered tools

The MCP server registers the full tool surface (~95 tools across 23 domains). It responds to:

- `initialize`, handshake, returns server info and capabilities.
- `tools/list`, returns the full list of registered tools with their input/output schemas and annotations.
- `tools/call`, executes the named tool; an unknown name returns `isError: true`.

The core read + write tools (people, orgs, employment, identifiers, emails, phones, addresses, tags, search) plus tenancy, ACL, photos, voice, agent-pipeline, imports, and personal-access-token tools are all live. Call `tools/list` for the authoritative, current surface.

### 3.4 Tool conventions (applies to all tools)

- **Tenant**: read from the JWT claim. Do NOT pass a `tenant_id` argument. Cross-tenant tools use `scope` or `include_tenants`.
- **Idempotency**: every `create_*` / `bulk_*` tool accepts `idempotency_key: UUID`. Replays within 24h return the original result.
- **Etag**: every `update_*` tool requires the current `etag` from the prior read. Stale etag returns `STALE_ETAG`.
- **Confidence**: every agent-callable mutation accepts `confidence: 0-1`. Below threshold, the tool returns `{status: "proposed", proposal_id}`. Above, returns `{status: "applied", event_id}`.
- **Pagination**: cursor-based. Default `limit` 25, max 100. Returns `items`, `count`, `next_cursor`, optional `total_count`.
- **Errors**: `{isError: true, code, message, retryable, hint?, retry_after_ms?, details?}`. Common codes: `INSUFFICIENT_ROLE`, `INSUFFICIENT_SCOPE`, `ENTITLEMENT_REQUIRED`, `QUOTA_EXCEEDED`, `TENANT_MISMATCH`, `STALE_ETAG`, `VALIDATION_FAILED`, plus tool-specific codes (e.g. `PERSON_NOT_FOUND`). The authoritative catalog is `backend/contact_ops/mcp/errors.py`.

### Mapping an Ops-Center org to its Contact-Ops tenant

A user who signs in from an Ops-Center organization lands in the tenant that
org owns (`tenants.ops_center_org_id`, migration 0054), never in a personal
workspace. A service that needs the tenant for an org asks by the org id, and
only by the org id:

```
GET /api/service/ops-center-orgs/{org_id}/tenant
Authorization: Bearer <access token of the lookup client>

200 {"ops_center_org_id": "...", "tenant_id": "...", "tenant_slug": "..."}
404 the org owns no tenant (a personal tenant is never returned)
401 any other token; 422 org_id is not a UUID; 503 not configured
```

The bearer is a Keycloak access token (`typ` "Bearer") from the lookup
client's client-credentials grant, verified in full (signature, issuer,
expiry). Its `aud` must contain `ORG_LOOKUP_AUDIENCE`
(`contact-ops-org-lookup` by default) and its `azp` must be
`ORG_LOOKUP_CLIENT_ID`. That audience and client are refused on every other
Contact-Ops route. The route stays dormant (503) until the client id is set.

Never map an org to a tenant by name, email or first match.

### Ops-Center app provisioning (contract D)

Ops-Center creates org tenants and removes members through
`/api/v1/provisioning/workspaces`. Every call carries Ops-Center's HS256
service token (`iss` "ops-center", `aud` "contact-ops", 60-second `exp`, unique
`jti`, signed with `PROVISIONING_JWT_SECRET`, which Ops-Center holds as
`PROVISIONING_CONTACT_OPS_JWT_SECRET`). No other token is accepted there, and
that token is accepted nowhere else. A `jti` is accepted once.

```
POST   /workspaces                      {org_id, display_name|name, owner: {subject, email}, ...}
         200 {workspace_id: <tenant id>, status, created}   create, or adopt the tenant
         503 SETUP_PENDING (storage/billing unfinished; retry finishes it)
GET    /workspaces?org_id=<uuid>        200 {workspace_id, status} | 404
GET    /workspaces/{id}                 200 {workspace_id, status} | 404
PATCH  /workspaces/{id} {state}         active | suspended | archived; 200 {workspace_id, status}
DELETE /workspaces/{id}/members/{sub}   200 {workspace_id, subject, status, changed}
         409 LAST_ADMIN (the tenant's last active admin is kept)
```

`PROVISIONING_ENABLED` off: every path is 404. On with the secret unset or
under 32 bytes: 503. Suspended refuses every member request to the tenant
(Keycloak service accounts still run); archived refuses every request.
Members are admitted at sign-in from Ops-Center's entitlements answer
(`OPS_CENTER_ENTITLEMENTS_URL`), read with the person's own token on the first
request of each new token; an answer older than a removal never undoes it.
That token is sent only to a host named in `OPS_CENTER_ALLOWED_HOSTS` (https,
or plain http to a single-label internal service name such as
`ops-center-backend`). With the list empty, or the URL off it, admission is
off: nothing is read, nothing is admitted, and Contact-Ops logs
`control_plane_admission_url_refused` once.

Admission fails closed. If Ops-Center is down, slow (past
`OPS_CENTER_ENTITLEMENTS_TIMEOUT_SECONDS`, 3 s by default) or answers with an
error while a token is admitted, that token admits nobody new and keeps every
current role; nothing is removed. The read is not retried for the same token:
the person's next token retries it, about 300 s later on `contact-ops-app`. A
new member who signs in during an outage therefore waits up to one token
lifetime after Ops-Center recovers, and a demotion made in Ops-Center during
the outage reaches Contact-Ops on the first token read after it recovers.

Known limit: each token asks about at most `PROVISIONING_ADMISSION_MAX_ORGS`
org tenants (25 by default), oldest tenant first, one Ops-Center read each.
Past that cap the newer org tenants are not asked for that token
(`control_plane_admission_capped` is logged), so a person whose org owns one
of them is not admitted or refreshed there until the cap is raised.

---

## 4. Common integration patterns

### 4.1 Resolve a person at render time

```python
async def resolve_person(person_id: str, access_token: str) -> dict:
    """Cached for 60s in your service."""
    cached = await cache.get(f"contact_ops:person:{person_id}")
    if cached:
        return cached

    result = await mcp_call(
        access_token=access_token,
        tool="get_person",
        arguments={
            "person_id": person_id,
            "include": ["primary_email", "current_employments"],
        },
    )
    await cache.set(f"contact_ops:person:{person_id}", result, ttl=60)
    return result
```

### 4.2 Upsert when your app learns about a new person

Use `upsert_person` for any inbound (CSV import, LinkedIn pull, scraped data, user paste). Provide at least one natural key in `match_by`:

```python
async def push_meeting_speaker_to_contacts(
    meeting_id: str,
    speaker_email: str | None,
    speaker_name: str,
    access_token: str,
) -> dict:
    if not speaker_email:
        # No email -> use voice fingerprint match instead (Phase 3)
        return await mcp_call(
            access_token=access_token,
            tool="voice_match_run",
            arguments={"voice_sample_id": "..."},
        )

    return await mcp_call(
        access_token=access_token,
        tool="upsert_person",
        arguments={
            "match_by": [{"namespace": "email", "value": speaker_email}],
            "display_name": speaker_name,
            "emails": [{"address": speaker_email, "type": "work"}],
            "source_label": f"meeting-ops:session:{meeting_id}",
            "confidence": 0.85,
            "idempotency_key": str(uuid4()),
        },
    )
```

### 4.3 Register your app as an identifier source

When your app first encounters a person, register your namespace + ID as an identifier so future calls can dedupe:

```python
await mcp_call(
    access_token=access_token,
    tool="add_identifier",
    arguments={
        "person_id": contact_ops_person_id,
        "namespace": "project-ops.user",
        "value": project_ops_user_id,
        "confidence": 1.0,
    },
)
```

Now any other ecosystem app pushing data tagged `project-ops.user:<id>` will hit the same canonical person.

### 4.4 Subscribe to person/org changes

`graph_sync_outbox` is the internal-only outbox table. If your service needs to react to person/org changes (e.g., re-render a UI when a person's name changes), the recommended pattern is **server-sent events on the MCP endpoint**:

```python
async with httpx.AsyncClient() as client:
    async with client.stream(
        "GET",
        "https://mcp.contacts.example.com/events",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "text/event-stream"},
        params={"event_types": "person.applied,org.applied"},
    ) as resp:
        async for line in resp.aiter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                await handle_event(event)
```

SSE endpoint lands in Phase 1 alongside the core tools. Filter by `event_types` query param.

### 4.5 Push contact data to Data Intel (separate flow)

Data Intel is a peer system, not a feature of Contact-Ops. Push to Data Intel via Data Intel's own endpoint:

```python
await client.post(
    "https://verify.centerdeep.online/catalogue/submit",
    headers={"Authorization": f"Bearer {data_intel_access_token}"},
    json={
        "company": {...},
        "contacts": [...],
        "source_app": "your-app-name",
    },
)
```

**Most ecosystem apps should NOT push to Data Intel.** Contact-Ops handles outbound publishing automatically via the Data Intel Bridge agent when:
1. The tenant has `data_intel_publish_consent = true`.
2. The person/org has an active `consent_records` row with `purpose = 'data_intel_share'`.
3. The tenant is not HIPAA.

Only push directly if your service is the source of truth for B2B verification data (e.g., a future SMTP-verify worker that doesn't go through Contact-Ops at all).

### 4.6 Query Contact-Ops vs Data Intel

| You want... | Call... |
|-------------|---------|
| Display info for a known person in your app | Contact-Ops `get_person` |
| "Is this email deliverable" | Data Intel `/api/v1/verify/email` |
| "Have we ever heard of this person" (across all apps) | Contact-Ops `find_person_by_identifier` |
| "Do we know anything about example.com" (B2B catalogue) | Data Intel `/api/v1/catalogue/lookup/domain/example.com` |
| "Who in my tenant knows this person" | Contact-Ops `who_knows` (graph query, Phase 4) |
| "Suggest similar companies" | Data Intel (Qdrant collection of org descriptions) |

When in doubt: if it's about an entity your tenant actively manages, use Contact-Ops. If it's a passive lookup against the global B2B catalogue, use Data Intel.

---

### 4.5 Contact category (PERSONAL and PROSPECT)

`persons.category` is `PERSONAL` or `PROSPECT` (uppercase labels, not null, server default `PERSONAL`). `PERSONAL` is the owner's own network. `PROSPECT` is a sourced lead: not someone the owner knows, and not a customer yet. This is not `persons.is_personal` and not the free-text relationship category (`friend`, `coworker`, …).

Indexed with the tenant key: `(canonical_owner_tenant_id, category)`.

**Who sees which rows.** List, search, find-by-identifier, tag search, and tenant export take `category` (`PERSONAL`, `PROSPECT`, or `ALL`).

- A human signed in through the UI (Keycloak session, or the standalone owner session) sees both categories unless they pass a filter. `get_person` by id is unchanged. The device address book (CardDAV) is that same owner's phone book and is not narrowed.
- A service or agent principal sees **PROSPECT only** when `category` is omitted. That includes a personal access token, a Brigade / federation actor (Customer-Ops `upsertContact` uses this), a Keycloak service account (`preferred_username` like `service-account-…`), and any token with a nested RFC 8693 `act` claim. Passing `ALL` does not widen that default.
- Reading `PERSONAL` requires the caller to pass `category=PERSONAL` **and** hold `contacts:read_personal`. Service tokens are not granted that scope. A one-person export of a `PERSONAL` row is refused without it. Row-level security is unchanged; this filter sits on top of it.

**Writes.** `create_person` and `upsert_person` accept `category`. An explicit value wins. If it is omitted, a human write stays `PERSONAL` and a service or agent write is stored as `PROSPECT`. That is how Customer-Ops lead intake (`LeadIntakeService.ingest_lead` → `upsertContact` → `upsert_person`) lands a prospect without sending the field. A membership tag `sourced-prospect` also forces `PROSPECT` when category is omitted. `bulk_upsert_people` uses the same rule per row. A service may write `PERSONAL` only by passing `category=PERSONAL` and holding `contacts:read_personal`.

**No silent merge across the line.** An email, phone, or exact display-name match between a `PROSPECT` and a `PERSONAL` record does not update, merge, or overwrite the other row. The write creates (or keeps) the incoming record, links the two with `person_person_relation.relation_type = suspected_same_as` ("possible same person"), and raises a review item: action event `person.possible_same_person` with status `proposed`. The dedup agent will not auto-merge that pair, even when the email or phone matches; it links `suspected_same_as` and leaves `dedup.propose_merge` for a person to approve. `merge_people` from an automation is rejected when the categories differ. A human can merge them on purpose. The graph alias edge is not written for that pair unless the merge was human-authorized.

Prospects join organizations the same way personal contacts do. `infer_orgs_from_email_domains` already scans every person in the tenant; there is no second org-from-domain path.

## 5. Interpreting action_event audit entries

When you call Contact-Ops, every mutation lands in `action_event` with your service in the actor chain. You can read your own audit trail via `list_audit_log`:

```python
result = await mcp_call(
    access_token=access_token,
    tool="list_audit_log",
    arguments={
        "actor_contains_sub": "crisis-ops-mcp",
        "event_types": ["person.applied_update", "identifier.applied_add"],
        "since": "2026-05-01T00:00:00Z",
        "limit": 50,
    },
)
```

Each entry includes `actor` (full OBO chain), `evidence` (sources + trace_id + prompt_hash + model + tool_calls), and `payload` (before/after diff).

Use this to:
- Debug why a person record looks unexpected ("which app last touched this?")
- Build per-app activity dashboards in your service
- Reconcile your service's local cache against Contact-Ops authoritative state

---

## 6. Error handling + retry semantics

### 6.1 Error envelope

```json
{
  "isError": true,
  "code": "STALE_ETAG",
  "message": "Etag mismatch: refresh and retry",
  "retryable": false,
  "hint": "Call get_person to obtain the current etag",
  "details": {
    "current_etag": "abc123...",
    "supplied_etag": "def456..."
  }
}
```

### 6.2 Retry guidance

> Reconcile these code names against the authoritative catalog in `backend/contact_ops/mcp/errors.py`: the server emits `INSUFFICIENT_ROLE`, `INSUFFICIENT_SCOPE`, `VALIDATION_FAILED`, and `QUOTA_EXCEEDED` (not `FORBIDDEN_ROLE`, `FORBIDDEN_SCOPE`, `VALIDATION_ERROR`, or `RATE_LIMITED`). The retry semantics by category still hold.

| Code | Retryable? | Backoff |
|------|-----------|---------|
| `UNAUTHORIZED` | No | Refresh token, then retry once |
| `FORBIDDEN_ROLE` | No | Don't retry; check role/scopes |
| `FORBIDDEN_SCOPE` | No | Don't retry; widen requested scope |
| `TENANT_NOT_FOUND` | No | Don't retry; check tenant claim |
| `RATE_LIMITED` | Yes | Use `retry_after_ms` from envelope |
| `STALE_ETAG` | No | Re-read, then retry with fresh etag |
| `VALIDATION_ERROR` | No | Don't retry; fix input |
| `INTERNAL` | Yes | Exponential backoff with jitter, max 3 retries |
| Tool-specific (e.g., `PERSON_NOT_FOUND`) | Depends on the tool | Read the tool docs |

### 6.3 Idempotency on retries

Always set `idempotency_key` on `create_*` and `bulk_*` calls so that retries after network errors don't create duplicates:

```python
from uuid import uuid4

idempotency_key = str(uuid4())

for attempt in range(3):
    try:
        result = await mcp_call(
            access_token=access_token,
            tool="create_person",
            arguments={
                "display_name": "Jane Doe",
                "idempotency_key": idempotency_key,
                # ...
            },
        )
        break
    except TransientError:
        await asyncio.sleep(2 ** attempt)
```

The server returns the original result on replay (same `idempotency_key`), so retrying after a timeout never produces a duplicate.

---

## 7. Language-specific examples

### 7.1 Python (httpx)

```python
import httpx
import json
from uuid import uuid4

class ContactOpsMCPClient:
    def __init__(self, base_url: str, access_token: str):
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.client = httpx.AsyncClient(
            timeout=30.0,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )

    async def call_tool(self, name: str, arguments: dict) -> dict:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid4()),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        resp = await self.client.post(f"{self.base_url}/mcp", json=payload)
        resp.raise_for_status()
        result = resp.json()
        if "error" in result:
            raise RuntimeError(f"MCP error: {result['error']}")
        # Extract the tool result from the content envelope
        content = result["result"]["content"][0]["text"]
        parsed = json.loads(content)
        if parsed.get("isError"):
            raise ToolError(parsed["code"], parsed["message"], parsed.get("hint"))
        return parsed

    async def close(self):
        await self.client.aclose()


class ToolError(Exception):
    def __init__(self, code: str, message: str, hint: str | None = None):
        self.code = code
        self.message = message
        self.hint = hint
        super().__init__(f"{code}: {message}" + (f" ({hint})" if hint else ""))


# Usage (Phase 1+, once tools exist)
async def main():
    client = ContactOpsMCPClient(
        base_url="https://mcp.contacts.example.com",
        access_token=obo_token,
    )
    try:
        person = await client.call_tool("get_person", {
            "person_id": "01985-...",
            "include": ["emails", "current_employments"],
        })
        print(person["display_name"])
    finally:
        await client.close()
```

### 7.2 TypeScript

```typescript
type MCPRequest = {
  jsonrpc: "2.0";
  id: string;
  method: string;
  params?: unknown;
};

type ToolError = {
  isError: true;
  code: string;
  message: string;
  retryable: boolean;
  hint?: string;
  details?: unknown;
};

class ContactOpsMCPClient {
  constructor(
    private baseUrl: string,
    private accessToken: string,
  ) {}

  async callTool<T = unknown>(name: string, args: unknown): Promise<T> {
    const payload: MCPRequest = {
      jsonrpc: "2.0",
      id: crypto.randomUUID(),
      method: "tools/call",
      params: { name, arguments: args },
    };
    const resp = await fetch(`${this.baseUrl}/mcp`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${this.accessToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      throw new Error(`MCP transport error: ${resp.status} ${resp.statusText}`);
    }
    const body = await resp.json();
    if (body.error) {
      throw new Error(`MCP error: ${JSON.stringify(body.error)}`);
    }
    const text = body.result.content[0].text as string;
    const parsed = JSON.parse(text);
    if ((parsed as ToolError).isError) {
      const e = parsed as ToolError;
      const err = new Error(`${e.code}: ${e.message}`);
      (err as any).code = e.code;
      (err as any).retryable = e.retryable;
      throw err;
    }
    return parsed as T;
  }
}
```

### 7.3 Bash / curl

```bash
# Tool call (Phase 1+, once tools exist)
curl -X POST https://mcp.contacts.example.com/mcp \
  -H "Authorization: Bearer $OBO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "req-1",
    "method": "tools/call",
    "params": {
      "name": "get_person",
      "arguments": {
        "person_id": "01985-...",
        "include": ["emails", "current_employments"]
      }
    }
  }'

# Handshake
curl -X POST https://mcp.contacts.example.com/mcp \
  -H "Authorization: Bearer $OBO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "init-1",
    "method": "initialize",
    "params": {
      "protocolVersion": "2024-11-05",
      "capabilities": {},
      "clientInfo": {"name": "my-app", "version": "1.0.0"}
    }
  }'

# List available tools
curl -X POST https://mcp.contacts.example.com/mcp \
  -H "Authorization: Bearer $OBO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "list-1",
    "method": "tools/list"
  }'
```

---

## 8. OAuth scopes you'll need

Request scopes that match what your service actually does. Don't ask for the kitchen sink, Contact-Ops audits scope usage. Common scope sets:

| Use case | Scopes |
|----------|--------|
| Render person info in your UI | `person:read` |
| Render org info | `org:read` |
| Push new participants from Meeting-Ops | `person:write`, `identifier:write`, `voice:write` |
| Add case parties from Crisis-Ops | `person:write`, `relationship:write`, `identifier:write` |
| Add task assignees from Project-Ops | `person:read`, `identifier:write`, `person_org_role:write` |
| Bulk import from CSV | `person:write`, `person:bulk`, `org:write`, `org:bulk` |
| Query graph (Phase 4) | `graph:read` |
| Approve agent proposals (Phase 3) | `proposal:read`, `proposal:approve` |

Full scope list in design doc §3.6 (lines 250-324).

---

## 9. Federation chain example

Example chain when Crisis-Ops adds a party to a case:

```
1. Human (Aaron) clicks "Add party" in Crisis-Ops UI.
2. Crisis-Ops backend gets the user's access token, exchanges it for an
   OBO token targeting Contact-Ops:
     audience = "mcp.contacts.example.com"
     scopes = "person:write identifier:write relationship:write"
3. Crisis-Ops POSTs to https://mcp.contacts.example.com/mcp:
     {
       "method": "tools/call",
       "params": {
         "name": "upsert_person",
         "arguments": {
           "match_by": [{"namespace": "email", "value": "REMOVED"}],
           "display_name": "Opposing Counsel Name",
           "source_label": "crisis-ops:case:CASE-0042",
           "confidence": 0.95
         }
       }
     }
4. Contact-Ops backend validates the OBO token, extracts the actor chain:
     human (Aaron) -> crisis-ops-mcp -> contact-ops-mcp
   Records the chain in action_event.actor.
5. Contact-Ops returns {person_id, etag, status: "applied"}.
6. Crisis-Ops follows up with link_relationship:
     {
       "from_person_id": <Aaron's person_id>,
       "to_person_id": <new person_id>,
       "relation_type": "counsel_for",
       "case_id": "CASE-0042",
       "confidence": 1.0
     }
7. Because counsel_for is in the propose_only forever list, the relationship
   lands as a proposal regardless of confidence. Aaron approves via the Inbox.
```

This is the pattern that makes the ecosystem coherent: every ecosystem app talks to Contact-Ops the same way, every change carries the full actor chain, and every legal-class assertion gets human review.

---

## 10. Migration order from §9.5 of the design doc

When Phase 5 of Contact-Ops lands, ecosystem apps migrate to use Contact-Ops as the canonical contact registry in this order:

1. **Listing-Ops** (~1 week): 5 user rows -> `contact_ops_person_id`. Easiest, used as the smoke test.
2. **Crisis-Ops** (~1.5 weeks, highest value): clients, witnesses, opposing counsel per case. HIPAA fence applied. Sullivan + Rocky FRB911 + Shafen LIFE/LOANS cases seeded.
3. **Project-Ops** (~1 week): users + clients + organizations.
4. **Meeting-Ops** (~1 week): participants per session via Voice Match Agent.
5. **Stable** (~3 days): workspace members + mention-based interactions.
6. **Brigade** (~3 days): agent identities, cross-referenced via `brigade:agent_id` namespace.
7. **Nextcloud address book** (~3 days): CardDAV pull.
8. **iOS contacts** (~3 days, manual one-shot): Aaron exports vCard, runs `import_vcard`.

If you're working on one of these apps, coordinate with the orchestrator (Aaron via Claude) before starting your migration, schema-touching changes in your service should pair with Contact-Ops federation work.

---

## 11. Open questions for your integration

Add to `/Users/aaronstransky/Documents/Contact-Ops-Open-Questions.md` if any of these apply:

- Does your app need a Postmark sender domain attribution? (Yes, mostly.)
- Does your app have a writable Keycloak client today, or do you need one bootstrapped?
- Does your app's data have any HIPAA or regulated-PII implications that should trigger `hipaa_mode = true` on a tenant?
- Does your app already have an identifier namespace registered with Contact-Ops? (Phase 1 will manage these.)
- Does your app have a "soft delete" concept that maps cleanly onto `archive_person`, or are you doing something fancier?
