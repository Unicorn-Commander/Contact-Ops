/**
 * CO-SILENT-4: the dashboard "Recent activity" card must never render the
 * "nothing happened" empty state when list_action_events FAILS. The tool
 * layer no longer swallows the error, and the card renders the same
 * QueryErrorState the other dashboard cards use. A successful EMPTY list
 * keeps the friendly empty-state copy.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";

const signinRedirect = vi.fn();
vi.mock("react-oidc-context", () => ({
  useAuth: () => ({
    user: { access_token: "test-token", profile: { tenant_id: "tenant-1", name: "Tester" } },
    signinRedirect
  })
}));
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn() })
}));
// The router barrel imports the pages back (cycle); stub the one export used.
vi.mock("@/routes", () => ({ AuditList: () => null }));
vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: React.ReactNode }) => <a href="#">{children}</a>,
  useNavigate: () => vi.fn()
}));
// The canvas ambient graph needs IntersectionObserver / 2D canvas: out of scope.
vi.mock("@/design-system/v2/AmbientGraph", () => ({ AmbientGraph: () => null }));

// Inbox + connectors + shell panel are exercised by their own suites; the
// dashboard only reads their state here.
vi.mock("@/hooks/useInbox", () => ({
  useInboxList: () => ({
    data: { pages: [{ proposals: [], clusters: [], next_cursor: null, total_estimate: 0 }] },
    isLoading: false,
    error: undefined,
    isSuccess: true
  }),
  useApproveMutation: () => ({ isPending: false, variables: undefined, mutate: vi.fn() }),
  useRejectMutation: () => ({ isPending: false, variables: undefined, mutate: vi.fn() })
}));
vi.mock("@/hooks/useConnectors", () => ({
  useConnectors: () => ({ data: { items: [] }, isLoading: false })
}));
vi.mock("@/components/app-shell-context", () => ({
  useAppShell: () => ({ openAnalyst: vi.fn() })
}));

type Json = Record<string, unknown>;

function ok(result: Json): Response {
  return {
    status: 200,
    ok: true,
    json: async () => ({ jsonrpc: "2.0", id: "1", result })
  } as unknown as Response;
}

function serverError(): Response {
  return {
    status: 500,
    ok: false,
    json: async () => ({})
  } as unknown as Response;
}

function envelope(items: unknown[], total: number): Json {
  const structured = { items, count: total, total_count: total };
  return {
    content: [{ type: "text", text: JSON.stringify(structured) }],
    structuredContent: structured
  };
}

/** Route the dashboard's MCP fetches; list_action_events behaviour varies. */
function stubMcpFetch(eventsResult: "fail" | Json) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: unknown, init?: { body?: string }) => {
      const req = JSON.parse(init?.body ?? "{}") as {
        method?: string;
        params?: { name?: string };
      };
      if (req.method === "tools/list") return ok({ tools: [] });
      const name = req.params?.name;
      if (name === "list_action_events") {
        return eventsResult === "fail" ? serverError() : ok(eventsResult);
      }
      if (name === "search_people") return ok(envelope([], 12));
      if (name === "search_organizations") return ok(envelope([], 3));
      if (name === "list_tenants") return ok(envelope([], 1));
      throw new Error(`unexpected tool ${name}`);
    })
  );
}

describe("Dashboard recent activity (CO-SILENT-4)", () => {
  beforeEach(() => {
    signinRedirect.mockReset();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows the card error state (not the empty state) when list_action_events fails", async () => {
    stubMcpFetch("fail");
    const { DashboardRoute } = await import("@/routes/pages/Dashboard");

    render(<DashboardRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load recent activity");
    // The "nothing happened" empty state must NOT render over a failure.
    expect(screen.queryByText("No activity yet")).toBeNull();
    // A 500 is not an auth failure: no login redirect.
    expect(signinRedirect).not.toHaveBeenCalled();
  });

  it("keeps the empty-state copy when the event list succeeds but is empty", async () => {
    stubMcpFetch(envelope([], 0));
    const { DashboardRoute } = await import("@/routes/pages/Dashboard");

    render(<DashboardRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });

    expect(await screen.findByText("No activity yet")).toBeInTheDocument();
    expect(screen.queryByText("Couldn't load recent activity")).toBeNull();
  });
});
