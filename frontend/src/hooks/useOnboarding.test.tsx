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
    mockAuth.user = { access_token: jwtWith({ sub: "fixture-user" }), profile: {} };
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

describe("useOnboarding: a member who already has a workspace (round 4, item 2)", () => {
  const onOrgTenant = () => jwtWith({ sub: "fixture-user", tenant_id: "fixture-org-tenant" });

  beforeEach(() => {
    signinSilent.mockReset();
    signinRedirect.mockReset();
    vi.unstubAllGlobals();
    mockAuth.user = { access_token: onOrgTenant(), profile: {} };
  });

  it("calls onboard once so the server retries an unfinished org setup step", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(pending())
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            tenant_id: "fixture-org-tenant",
            tenant_slug: "fixture-org",
            provisioned: false
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      );
    vi.stubGlobal("fetch", fetchMock);
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { result, rerender } = renderHook(() => useOnboarding());
    // The app is usable at once: the check runs in the background.
    expect(result.current.phase).toBe("done");
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    // A setup-only call: the server finishes missing steps, never switches.
    expect(url).toMatch(/\/api\/auth\/onboard\?setup_check=1$/);
    expect(init.method).toBe("POST");
    expect((init.headers as Record<string, string>).Authorization).toBe(
      `Bearer ${mockAuth.user?.access_token}`
    );
    rerender();
    expect(result.current.phase).toBe("done");
    expect(signinSilent).not.toHaveBeenCalled();
  });

  it("checks once per session, not on every render", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ provisioned: false }), { status: 200 })
      );
    vi.stubGlobal("fetch", fetchMock);
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { rerender } = renderHook(() => useOnboarding());
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    rerender();
    rerender();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("never re-auths from the check, even on a provisioned answer", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(ok()));
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { result } = renderHook(() => useOnboarding());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(signinSilent).not.toHaveBeenCalled();
    expect(result.current.phase).toBe("done");
  });

  it("a failed check never locks out a member who has a workspace", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("upstream down", { status: 502 }))
    );
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { result } = renderHook(() => useOnboarding());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(result.current.phase).toBe("done");
    expect(signinRedirect).not.toHaveBeenCalled();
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

describe("useOnboarding: no workspace (CO-PERSONAL-RETIRE-1)", () => {
  beforeEach(() => {
    signinSilent.mockReset();
    signinRedirect.mockReset();
    vi.unstubAllGlobals();
    mockAuth.user = { access_token: jwtWith({ sub: "fixture-user" }), profile: {} };
  });

  it("settles on no_workspace: one POST, no re-auth, no retry loop", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          tenant_id: null,
          tenant_slug: null,
          provisioned: false,
          reason: "no_workspace"
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      )
    );
    vi.stubGlobal("fetch", fetchMock);
    const { useOnboarding } = await import("@/hooks/useOnboarding");

    const { result } = renderHook(() => useOnboarding());
    await waitFor(() => expect(result.current.phase).toBe("no_workspace"));
    expect(result.current.isOnboarding).toBe(false);
    expect(result.current.isReady).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(signinSilent).not.toHaveBeenCalled();
  });
});
