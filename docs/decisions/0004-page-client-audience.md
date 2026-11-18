# 0004. The page's own access token is accepted for its own tenant only

**Date**: 2026-11-18
**Status**: Proposed
**Deciders**: Aaron Stransky (pending), Claude Opus (author)

## Context

F15: the Contact-Ops page gets 401 on `POST /mcp`. The page signs in through the
`contact-ops-app` client and sends that access token as the bearer
(`frontend/src/lib/mcp.ts`). ADR 0003 and `docs/KEYCLOAK_CLIENTS.md` say that
token carries `aud=contact-ops-app` and that the browser exchanges it (RFC 8693)
for `aud=contact-ops-mcp`. The SPA never performs that exchange, and the API
accepted only `KEYCLOAK_AUDIENCE` (`contact-ops-mcp`). The page only works on a
realm where `scripts/keycloak_bootstrap.sh` added an `aud-contact-ops-mcp`
mapper to `contact-ops-app`; any realm without it refuses every page call.

## Decision

Revised 2026-11-18 (round 2, DESK-241 findings 1 and 2, decided rule, no
Keycloak change). Round 1 matched the page token on `aud == azp ==
contact-ops-app`; that admitted the client's ID token and refused a real access
token, whose `aud` on a standard realm is not `contact-ops-app` (only
`contact-ops-mcp` has an audience mapper).

`KEYCLOAK_PAGE_CLIENT_IDS` (default `["contact-ops-app"]`) names page clients.
A token is accepted on the page path when, and only when:

- `typ == "Bearer"` (an access token). Any token typed `ID`, `Refresh`,
  `Logout` or anything else is refused on EVERY path, MCP audience included;
- `azp` is a configured page client;
- signature, issuer, expiry, `nbf`, `iat` and algorithm all verify exactly as
  for an MCP-audience token. `aud` is NOT required on this path;
- it carries a UUID `tenant_id` claim (unchanged rule);
- the user holds an ACTIVE membership in that tenant, checked on every request
  whatever `MEMBERSHIP_GATE_ENFORCED` says (403 otherwise, 503 when the lookup
  itself fails). This applies to every page-client token, including one that
  also carries `aud=contact-ops-mcp` through a realm mapper. `POST
  /api/auth/onboard` and `POST /api/auth/switch-workspace` are exempt: each
  authorizes from membership itself (onboard resolves the tenant, switch checks
  the TARGET workspace).

Tokens of other clients on `contact-ops-mcp` keep the existing path. An empty
list restores the old behaviour.

## Consequences

- A signed-in user's page reaches their own tenant without a Keycloak change.
- The API now trusts a token issued to its own web client, which ADR 0003's
  strict RFC 8707 separation did not. The blast radius is bounded by the
  access-token type, the azp binding and the always-on membership check.
- A page-client token whose tenant claim has no active membership row is now
  refused even where it carries `aud=contact-ops-mcp`. Measure before rollout:
  every active page user must hold a membership in the tenant their token names.
- One extra membership query per page-token request (same DEFINER predicate the
  gate uses).

## Alternatives considered

- Implement the RFC 8693 exchange in the SPA: correct per ADR 0003 but needs the
  token-exchange permission configured on the realm (a Keycloak change, out of
  scope here) and adds a round trip to every token refresh.
- Request the `mcp` client scope from the SPA: requires that scope to be
  assigned to `contact-ops-app` on the realm, else login fails with
  `invalid_scope`.
- Add the audience mapper on prod `contact-ops-app`: a Keycloak change; still
  the cleanest operational fix, and compatible with this decision.
