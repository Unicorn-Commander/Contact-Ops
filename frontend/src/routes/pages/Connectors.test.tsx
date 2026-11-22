import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";
import { MCPError, tools } from "@/lib/mcp";
import type { Connector } from "@/lib/types";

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

const GMAIL: Connector = {
  id: "conn-1",
  provider: "gmail",
  display_name: "Example Gmail",
  status: "connected",
  last_pull_at: null,
  last_pull_summary: null,
  last_error: null,
  configured_at: "2026-01-01T00:00:00Z"
} as Connector;

async function renderConnectors(items: Connector[]) {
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

  it("CNT-4: a refused pull_connector_now shows an error, stops the spinner, and is not unhandled", async () => {
    const unhandled = vi.fn();
    process.on("unhandledRejection", unhandled);
    const pull = vi
      .spyOn(tools, "pullConnectorNow")
      .mockRejectedValue(new MCPError("CONNECTOR_BUSY", "A pull is already running for this connector."));

    try {
      await renderConnectors([GMAIL]);
      await userEvent.click(await screen.findByRole("button", { name: "Pull now" }));

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Couldn't start the pull: A pull is already running for this connector."
      );
      expect(pull).toHaveBeenCalledWith({ connector_id: "conn-1", dry_run: false }, "test-token");
      await waitFor(() => expect(screen.getByRole("button", { name: "Pull now" })).not.toBeDisabled());
      // Give any stray rejection a macrotask to surface.
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(unhandled).not.toHaveBeenCalled();
    } finally {
      process.off("unhandledRejection", unhandled);
    }
  });
});
