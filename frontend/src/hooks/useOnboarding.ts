import { useEffect, useRef, useState } from "react";
import { useAuth } from "react-oidc-context";
import { env } from "@/lib/env";
import { accessTokenTenantId } from "@/lib/tokenClaims";

/**
 * First-login auto-onboarding (Phase 8 — public onboarding launch).
 *
 * A brand-new user authenticates through Keycloak but their token carries NO
 * `tenant_id` claim yet — they have no personal workspace. This hook detects
 * that, calls the backend ONCE to provision one, then silently re-auths so the
 * refreshed token carries the new `tenant_id` and the app can proceed.
 *
 * Backend contract:
 *   POST {mcpBaseUrl}/api/auth/onboard   (Bearer access token, no body)
 *     200  → org workspace landed + KC `tenant_id` attribute set
 *     200 {provisioned:false, reason:"no_workspace"} → the user has no Ops-Center
 *          org and no membership; the server created NOTHING (CO-PERSONAL-RETIRE-1)
 *     503 SETUP_PENDING → an org workspace exists but a setup step (storage,
 *                         billing) is not finished; retried after Retry-After
 *     503  → onboarding not configured on this deployment
 *     4xx/5xx → other failure
 *
 * A user whose token already carries a workspace still calls onboard once per
 * session (`?setup_check=1`), in the background and never switching their
 * workspace, so an org whose storage or billing step never finished is retried
 * by its existing members too (see the setup-check effect).
 *
 * IDEMPOTENCY / NO-LOOP (the load-bearing invariant):
 *   - We only onboard when the ACCESS token's `tenant_id` is GENUINELY absent
 *     (the one claim the backend binds; the ID token is not what /mcp sees).
 *   - After the silent re-auth the token should carry the claim, so the gate
 *     condition flips false and this never re-fires.
 *   - A `ranRef` guards against React Strict-Mode double-invoke and any
 *     transient re-render before the new token lands. The effect also bails if
 *     a run is already in flight or already completed.
 *   - The post-onboard silent re-auth MIRRORS `useSwitchWorkspace`:
 *     `forceIframeAuth: true` routes through the AUTHORIZE endpoint with
 *     prompt=none so Keycloak re-runs its protocol mappers against the
 *     now-updated user record and re-mints the claim (the refresh_token grant
 *     would reuse the cached, claim-less token).
 */

export type OnboardingPhase =
  | "idle" // no token / not authenticated yet, or tenant already present
  | "onboarding" // POST /api/auth/onboard + silent re-auth in flight
  | "done" // tenant_id present (either never-missing, or freshly provisioned)
  | "no_workspace" // 200 {reason:"no_workspace"}: no Ops-Center org, nothing created
  | "unavailable" // 503: onboarding not configured on this deployment
  | "error"; // network / non-503 failure — surfaced, not retried in a loop

export type OnboardingState = {
  phase: OnboardingPhase;
  /** True while we're actively provisioning — drives the "Setting up…" screen. */
  isOnboarding: boolean;
  /** True once it's safe to render the app (tenant present or onboarding skipped). */
  isReady: boolean;
  /** Human-readable message for the unavailable/error states. */
  message?: string;
  /** Manual retry for the error state (NOT auto-invoked, so no loop). */
  retry: () => void;
};

/** Bounded automatic retries of an unfinished org setup before asking the user. */
export const SETUP_PENDING_RETRIES = 5;
const SETUP_PENDING_MAX_WAIT_MS = 30_000;

/**
 * For a 503 SETUP_PENDING answer, the wait in ms before retrying; otherwise
 * null (a plain 503 means onboarding is not configured here).
 */
export async function setupPendingDelayMs(res: Response): Promise<number | null> {
  if (res.status !== 503) return null;
  let body: unknown;
  try {
    body = await res.clone().json();
  } catch {
    return null;
  }
  const detail = (body as { detail?: { code?: unknown } } | null)?.detail;
  if (!detail || typeof detail !== "object" || detail.code !== "SETUP_PENDING") return null;
  const seconds = Number(res.headers.get("Retry-After"));
  const ms = Number.isFinite(seconds) && seconds >= 0 ? seconds * 1000 : 5000;
  return Math.min(ms, SETUP_PENDING_MAX_WAIT_MS);
}

/** True for the 200 answer `{provisioned:false, reason:"no_workspace"}`. */
export async function isNoWorkspaceAnswer(res: Response): Promise<boolean> {
  try {
    const body = (await res.clone().json()) as { reason?: unknown } | null;
    return body?.reason === "no_workspace";
  } catch {
    return false;
  }
}

/**
 * POST /api/auth/onboard with the page's own Bearer access token. A
 * `setupCheck` call asks the server to finish any missing org setup step
 * without switching the workspace the token names.
 */
function postOnboard(token: string, setupCheck: boolean): Promise<Response> {
  const query = setupCheck ? "?setup_check=1" : "";
  // Bearer-only, matching lib/mcp.ts + useSwitchWorkspace: NO
  // `credentials: "include"`. The endpoint sets no cookie and sending
  // credentials would force a stricter CORS contract.
  return fetch(`${env.mcpBaseUrl}/api/auth/onboard${query}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`
    }
  });
}

/**
 * POST onboard and, while the answer is 503 SETUP_PENDING (an org workspace
 * with a storage or billing step not finished yet; the server retries the
 * missing step on every call), wait and ask again a bounded number of times.
 * Returns the settled answer, "pending" when the retries ran out, or
 * "cancelled".
 */
async function onboardUntilSettled(
  token: string,
  isCancelled: () => boolean,
  setupCheck = false
): Promise<Response | "pending" | "cancelled"> {
  let res = await postOnboard(token, setupCheck);
  for (let attempt = 0; ; attempt++) {
    const waitMs = await setupPendingDelayMs(res);
    if (waitMs === null) return res;
    if (attempt >= SETUP_PENDING_RETRIES) return "pending";
    await new Promise((resolve) => setTimeout(resolve, waitMs));
    if (isCancelled()) return "cancelled";
    res = await postOnboard(token, setupCheck);
  }
}

export function useOnboarding(): OnboardingState {
  const auth = useAuth();
  const [phase, setPhase] = useState<OnboardingPhase>("idle");
  const [message, setMessage] = useState<string | undefined>(undefined);
  // Guards a single onboard attempt for this session. Set the instant a run
  // starts (synchronously, before any await) so a Strict-Mode double-mount or a
  // re-render mid-flight cannot fire a second POST.
  const ranRef = useRef(false);
  // Guards the once-per-session setup check for a user who already has a
  // workspace (see the effect below).
  const checkedRef = useRef(false);
  const [retryToken, setRetryToken] = useState(0);

  const isAuthenticated = auth.isAuthenticated;
  // Decide from the ACCESS token: it is the credential the page sends to /mcp,
  // and the server binds the workspace from its tenant_id claim only. A tenant
  // visible only on the ID token would otherwise skip onboarding and 401.
  const tenantId = accessTokenTenantId(auth.user?.access_token);
  const hasTenant = Boolean(tenantId);

  useEffect(() => {
    // Not signed in yet, or still loading — nothing to do; keep phase idle.
    if (!isAuthenticated || !auth.user) return;

    // Tenant already present: never-missing OR the silent re-auth landed.
    // Flipping to "done" here is what makes the post-onboard state terminal,
    // so the POST cannot re-fire.
    if (hasTenant) {
      setPhase("done");
      return;
    }

    // tenant_id genuinely absent → onboard exactly once.
    if (ranRef.current) return;
    ranRef.current = true;
    setPhase("onboarding");
    setMessage(undefined);

    let cancelled = false;

    void (async () => {
      const token = auth.user?.access_token ?? "";
      try {
        const res = await onboardUntilSettled(token, () => cancelled);
        if (res === "cancelled" || cancelled) return;
        if (res === "pending") {
          setMessage("Your workspace is still being set up. Please try again in a moment.");
          setPhase("error");
          return;
        }

        if (res.status === 503) {
          if (cancelled) return;
          setMessage(
            "Workspace setup isn't available on this deployment yet. Please contact your administrator."
          );
          setPhase("unavailable");
          return;
        }
        if (res.status === 401) {
          // Bearer died between login and this call — bounce to a fresh login
          // rather than spin. (Mirrors the dead-bearer branch in useMcp.ts.)
          await auth.signinRedirect();
          return;
        }
        if (!res.ok) {
          throw new Error(`onboard failed: HTTP ${res.status}`);
        }

        // No Ops-Center org and no membership: nothing was created. Terminal
        // state (no re-auth, no retry loop); the page shows "No workspace yet".
        if (await isNoWorkspaceAnswer(res)) {
          if (cancelled) return;
          setPhase("no_workspace");
          return;
        }

        // Provisioned. Re-mint the token so it carries the new tenant_id.
        // `forceIframeAuth: true` → AUTHORIZE + prompt=none so Keycloak re-runs
        // its mappers against the now-updated user (see useSwitchWorkspace).
        const newUser = await auth.signinSilent({ forceIframeAuth: true });

        if (cancelled) return;

        // Assert the claim actually re-minted. If the mapper/session cache
        // hasn't caught up, the gate would otherwise re-trigger — so surface it
        // as an error (manual retry) instead of looping. On success the
        // top-level `hasTenant` branch will flip us to "done" on the re-render
        // the new token triggers; we don't set "done" here to keep one source
        // of truth for the terminal state.
        const newClaim = accessTokenTenantId(newUser?.access_token);
        if (!newClaim) {
          setMessage("Your workspace was created but didn't activate. Please try again.");
          setPhase("error");
          return;
        }
        // tenant present now — leave phase as-is; the hasTenant effect run
        // (fired by USER_LOADED from the silent re-auth) sets "done".
      } catch (err) {
        if (cancelled) return;
        setMessage(err instanceof Error ? err.message : "Workspace setup failed.");
        setPhase("error");
      }
    })();

    return () => {
      cancelled = true;
    };
    // retryToken is included so a manual retry re-runs this effect after we've
    // reset ranRef in `retry()`.
  }, [isAuthenticated, hasTenant, auth, retryToken]);

  // A user who already has a workspace still calls onboard ONCE per session,
  // as a setup check. An org member's token can carry the org tenant while one
  // of the org's setup steps (storage, billing) never finished, e.g. an org set
  // up before those steps were recorded; only onboard retries a missing step,
  // so without this call such a member would never reach the retry. The check
  // never switches the workspace the token names (setup_check: no Keycloak
  // write), runs in the background (the app is already usable), and a failed
  // check never locks a member out: the next session checks again. Skipped in
  // a session that just onboarded: that run went through the same server path.
  useEffect(() => {
    if (!isAuthenticated || !hasTenant || ranRef.current || checkedRef.current) return;
    checkedRef.current = true;
    const token = auth.user?.access_token ?? "";
    void onboardUntilSettled(token, () => false, true).catch(() => undefined);
  }, [isAuthenticated, hasTenant, auth]);

  return {
    phase,
    isOnboarding: phase === "onboarding",
    // App may render once a workspace exists. The unavailable/error states are
    // surfaced by AuthGate as their own screens (NOT counted as ready) so we
    // never drop a tenant-less user into a broken app.
    isReady: phase === "done",
    message,
    retry: () => {
      ranRef.current = false;
      setMessage(undefined);
      setPhase("onboarding");
      setRetryToken((n) => n + 1);
    }
  };
}
