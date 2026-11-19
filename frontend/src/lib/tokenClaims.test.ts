import { describe, expect, it } from "vitest";

import { accessTokenTenantId } from "@/lib/tokenClaims";

// Unsigned fixture tokens: only the payload is read, never verified here.
function jwtWith(payload: Record<string, unknown>): string {
  const b64 = (obj: Record<string, unknown>) =>
    btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64({ alg: "none" })}.${b64(payload)}.`;
}

describe("accessTokenTenantId", () => {
  it("reads tenant_id from the access token the page sends to /mcp", () => {
    expect(accessTokenTenantId(jwtWith({ tenant_id: "tenant-1" }))).toBe("tenant-1");
  });

  it("is undefined when the access token has no tenant_id, whatever the ID token says", () => {
    expect(accessTokenTenantId(jwtWith({ sub: "fixture-user" }))).toBeUndefined();
  });

  it("ignores claim names the server does not read", () => {
    expect(accessTokenTenantId(jwtWith({ tenant: "t", active_tenant_id: "t" }))).toBeUndefined();
  });

  it("is undefined for a missing or malformed token", () => {
    expect(accessTokenTenantId(undefined)).toBeUndefined();
    expect(accessTokenTenantId("")).toBeUndefined();
    expect(accessTokenTenantId("not-a-jwt")).toBeUndefined();
    expect(accessTokenTenantId("a.%%%.c")).toBeUndefined();
  });
});
