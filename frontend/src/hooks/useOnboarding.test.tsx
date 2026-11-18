import { describe, expect, it, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";

// An unsigned JWT whose payload carries the given claims (never verified here).
function jwtWith(payload: Record<string, unknown>): string {
  const b64 = (obj: Record<string, unknown>) =>
    btoa(JSON.stringify(obj)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64({ alg: "none" })}.${b64(payload)}.`;
}

const signinSilent = vi.fn();
const signinRedirect = vi.fn();
const mockAuth = {
  isAuthenticated: true,
  user: { access_token: jwtWith({ sub: "fixture-user" }), profile: {} } as
    | { access_token: string; profile: Record<string, unknown> }
    | undefined,
  signinSilent,
  signinRedirect
};

vi.mock("react-oidc-context", () => ({
  useAuth: () => mockAuth
}));

function pending(retryAfter = "0"): Response {
  return new Response(
    JSON.stringify({
      detail: { code: "SETUP_PENDING", retryable: true, pending_steps: ["storage"] }
    }),
    { status: 503, headers: { "Retry-After": retryAfter, "Content-Type": "application/json" } }
  );
}

function ok(): Response {
  return new Response(
    JSON.stringify({ tenant_id: "fixture-tenant", tenant_slug: "fixture", provisioned: true }),
    { status: 200, headers: { "Content-Type": "application/json" } }
  );
}

describe("useOnboarding: unfinished org setup (DESK-241 3)", () => {
  beforeEach(() => {
    signinSilent.mockReset();
    signinRedirect.mockReset();
    vi.unstubAllGlobals();
  });

  it("retries a SETUP_PENDING answer and re-auths only once setup is done", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(pending()).mockResolvedValueOnce(ok());
    vi.stubGlobal("fetch", fetchMock);
    signinSilent.mockResolvedValue({
      access_token: jwtWith({ sub: "fixture-user", tenant_id: "fixture-tenant" })
    });
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { result } = renderHook(() => useOnboarding());
    await waitFor(() => expect(signinSilent).toHaveBeenCalledTimes(1));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(result.current.phase).not.toBe("unavailable");
    expect(result.current.phase).not.toBe("error");
  });

  it("stops after the bounded retries with a manual retry, never re-auths", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(pending()));
    vi.stubGlobal("fetch", fetchMock);
    const { useOnboarding, SETUP_PENDING_RETRIES } = await import("@/hooks/useOnboarding");

    const { result } = renderHook(() => useOnboarding());
    await waitFor(() => expect(result.current.phase).toBe("error"));
    expect(result.current.message).toMatch(/still being set up/);
    expect(fetchMock).toHaveBeenCalledTimes(SETUP_PENDING_RETRIES + 1);
    expect(signinSilent).not.toHaveBeenCalled();
  });

  it("keeps a plain 503 as onboarding not configured", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "onboarding not configured" }), { status: 503 })
      )
    );
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { result } = renderHook(() => useOnboarding());
    await waitFor(() => expect(result.current.phase).toBe("unavailable"));
    expect(signinSilent).not.toHaveBeenCalled();
  });
});

describe("setupPendingDelayMs", () => {
  it("reads Retry-After and caps it", async () => {
    const { setupPendingDelayMs } = await import("@/hooks/useOnboarding");
    expect(await setupPendingDelayMs(pending("5"))).toBe(5000);
    expect(await setupPendingDelayMs(pending("600"))).toBe(30_000);
    expect(await setupPendingDelayMs(ok())).toBeNull();
  });
});
