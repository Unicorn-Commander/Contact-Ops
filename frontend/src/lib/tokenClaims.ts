/**
 * Decode a JWT payload without verifying its signature. Verification is the
 * BACKEND's job; this only feeds advisory UI decisions, so a tampered token can
 * at most change what the page tries; the server still rejects it.
 */
export function decodeJwtPayload(token: string): Record<string, unknown> | undefined {
  const part = token.split(".")[1];
  if (!part) return undefined;
  try {
    const base64 = part.replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), "=");
    const json = decodeURIComponent(
      atob(padded)
        .split("")
        .map((c) => `%${c.charCodeAt(0).toString(16).padStart(2, "0")}`)
        .join("")
    );
    return JSON.parse(json) as Record<string, unknown>;
  } catch {
    return undefined;
  }
}

/**
 * The workspace the backend will bind for this access token: its `tenant_id`
 * claim, exactly what the JWT middleware reads. The ID token (`user.profile`)
 * is not what the page sends to /mcp, so it cannot answer this.
 */
export function accessTokenTenantId(accessToken: string | undefined): string | undefined {
  if (!accessToken) return undefined;
  const claim = decodeJwtPayload(accessToken)?.["tenant_id"];
  return typeof claim === "string" && claim.length > 0 ? claim : undefined;
}
