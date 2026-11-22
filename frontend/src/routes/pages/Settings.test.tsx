import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";
import { MCPError, UnauthorizedError, tools } from "@/lib/mcp";

// CNT-1 / CNT-2: a refused CardDAV revoke or generate must be visible, and the
// credential state on screen must match the server (row still listed after a
// refused revoke; no plaintext shown after a refused generate).

const toastError = vi.hoisted(() => vi.fn());
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: toastError, success: vi.fn() })
}));
vi.mock("react-oidc-context", () => ({
  useAuth: () => ({
    user: { access_token: "test-token", profile: { name: "Ada Example", email: "REMOVED" } },
    signinRedirect: vi.fn(),
    signoutRedirect: vi.fn()
  })
}));
vi.mock("@/lib/consent", () => ({
  useConsent: () => ({ consent: { web: false, product: false }, setConsent: vi.fn() })
}));
// Sibling sections have their own data hooks and tests; stub them out.
vi.mock("@/components/profile/NotesSection", () => ({ NotesSection: () => null }));
vi.mock("@/components/profile/PersonalAccessTokensSection", () => ({
  PersonalAccessTokensSection: () => null
}));
vi.mock("@/components/profile/WorkspaceMembersSection", () => ({
  WorkspaceMembersSection: () => null
}));

// The real AppPasswordSummary shape returned by list_carddav_app_passwords.
const PASSWORD = {
  app_password_id: "7f1c2a9e-0000-4000-8000-000000000001",
  device_label: "Example phone",
  last_4_chars: "wxyz",
  scopes: ["carddav:read"],
  created_at: "2026-01-01T00:00:00Z",
  last_used_at: null,
  last_used_user_agent: null,
  last_used_ip: null
};

async function renderSettings() {
  const { SettingsRoute } = await import("@/routes/pages/Settings");
  return render(<SettingsRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
}

describe("Settings — CardDAV app passwords", () => {
  beforeEach(() => {
    toastError.mockReset();
    vi.spyOn(tools, "listCardDavPasswords").mockResolvedValue({ items: [PASSWORD], count: 1 } as never);
  });

  it("CNT-1: a refused revoke shows an error and the row stays listed", async () => {
    const revoke = vi
      .spyOn(tools, "revokeCardDavPassword")
      .mockRejectedValue(new MCPError("FORBIDDEN", "revoke_carddav_app_password refused"));

    await renderSettings();
    await userEvent.click(await screen.findByRole("button", { name: "Revoke password" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not revoke the app password for Example phone (ending wxyz): revoke_carddav_app_password refused It is still active."
    );
    expect(revoke).toHaveBeenCalledWith(
      { app_password_id: "7f1c2a9e-0000-4000-8000-000000000001" },
      "test-token"
    );
    expect(screen.getByText("Example phone")).toBeInTheDocument();
    expect(screen.getByText(/Ending wxyz/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke password" })).not.toBeDisabled();
    // Inline alert only: the hook's default toast is switched off here.
    expect(toastError).not.toHaveBeenCalled();
  });

  it("CNT-2: a refused generate shows an error and no password", async () => {
    vi.spyOn(tools, "generateCardDavPassword").mockRejectedValue(
      new MCPError("INSUFFICIENT_SCOPE", "missing required scope(s): carddav:write")
    );
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);

    await renderSettings();
    await screen.findByText("Example phone");
    await userEvent.click(screen.getByRole("button", { name: "Generate" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not generate a new app password: Your sign-in is missing the permission carddav:write."
    );
    expect(screen.getByRole("alert")).toHaveTextContent("No new password was created.");
    expect(screen.getByRole("alert")).not.toHaveTextContent("still the one to copy");
    expect(screen.queryByText("New app password generated")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy app password" })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Generate" })).not.toBeDisabled());
    expect(toastError).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
  });

  it("CNT-2b: a refused second generate keeps the first plaintext on screen", async () => {
    vi.spyOn(tools, "generateCardDavPassword")
      .mockResolvedValueOnce({
        device_label: "Example laptop",
        app_password_plaintext: "first-plaintext-abcd",
        last_4_chars: "abcd"
      } as never)
      .mockRejectedValueOnce(new MCPError("RATE_LIMITED", "too many app passwords"));

    await renderSettings();
    await screen.findByText("Example phone");
    await userEvent.click(screen.getByRole("button", { name: "Generate" }));
    expect(await screen.findByText("first-plaintext-abcd")).toBeInTheDocument();

    await waitFor(() => expect(screen.getByRole("button", { name: "Generate" })).not.toBeDisabled());
    await userEvent.click(screen.getByRole("button", { name: "Generate" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not generate a new app password:");
    expect(alert).toHaveTextContent("No new password was created.");
    expect(alert).toHaveTextContent("The password shown below is still the one to copy.");
    expect(screen.getByText("first-plaintext-abcd")).toBeInTheDocument();
    expect(screen.getByText("New app password generated")).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("CNT-1c: a refused list shows the error, not the empty state", async () => {
    vi.spyOn(tools, "listCardDavPasswords").mockRejectedValue(
      new MCPError("INTERNAL", "list_carddav_app_passwords refused")
    );

    await renderSettings();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load your CardDAV app passwords: list_carddav_app_passwords refused"
    );
    expect(screen.queryByText("No CardDAV app passwords have been created.")).not.toBeInTheDocument();
  });

  it("CNT-1c: a refused refetch keeps the last rows and shows the error", async () => {
    const client = makeTestQueryClient();
    const { SettingsRoute } = await import("@/routes/pages/Settings");
    const list = vi.mocked(tools.listCardDavPasswords);
    render(<SettingsRoute />, { wrapper: withQueryClient(client) });
    await screen.findByText("Example phone");

    list.mockRejectedValue(new MCPError("INTERNAL", "list_carddav_app_passwords refused"));
    await client.refetchQueries();
    expect(list).toHaveBeenCalledTimes(2);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load your CardDAV app passwords: list_carddav_app_passwords refused Showing the last list loaded."
    );
    expect(screen.getByText("Example phone")).toBeInTheDocument();
    expect(screen.queryByText("No CardDAV app passwords have been created.")).not.toBeInTheDocument();
  });

  it("CNT-1d: a 401 on the list shows neither the alert nor the empty state", async () => {
    const list = vi.spyOn(tools, "listCardDavPasswords").mockRejectedValue(new UnauthorizedError());

    await renderSettings();
    await waitFor(() => expect(list).toHaveBeenCalled());
    // Let the rejection settle into the query state before asserting.
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText(/Could not load your CardDAV app passwords/)).not.toBeInTheDocument();
    expect(screen.queryByText("No CardDAV app passwords have been created.")).not.toBeInTheDocument();
  });
});
