import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";
import { MCPError, tools } from "@/lib/mcp";

// CNT-3 / CNT-4: a refused connector action is shown on the page, never
// swallowed into console.error or an unhandled rejection.

vi.mock("react-oidc-context", () => ({
  useAuth: () => ({
    user: { access_token: "test-token", profile: {} },
    signinRedirect: vi.fn()
  })
}));
vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => vi.fn(),
  useRouterState: () => ({})
}));

async function renderConnectors(items: unknown[]) {
  vi.spyOn(tools, "listConnectors").mockResolvedValue({ items, count: items.length } as never);
  vi.spyOn(tools, "listConnectorRuns").mockResolvedValue({ items: [], count: 0 } as never);
  const { ConnectorsRoute } = await import("@/routes/pages/Connectors");
  return render(<ConnectorsRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
}

describe("Connectors — refused actions are visible", () => {
  let consoleError: ReturnType<typeof vi.spyOn>;
  beforeEach(() => {
    consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  it("CNT-3: a refused get_oauth_start_url shows an error and opens nothing", async () => {
    vi.spyOn(tools, "getOauthStartUrl").mockRejectedValue(
      new MCPError("INSUFFICIENT_SCOPE", "missing required scope(s): connector:write")
    );
    const open = vi.spyOn(window, "open").mockImplementation(() => null);

    await renderConnectors([]);
    const connectButtons = await screen.findAllByRole("button", { name: "Connect" });
    // PROVIDERS order: iCloud, Microsoft 365, Gmail.
    await userEvent.click(connectButtons[1]);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't start Microsoft 365 sign-in: Your sign-in is missing the permission connector:write."
    );
    expect(open).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "Dismiss error" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
