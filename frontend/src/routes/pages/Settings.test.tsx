import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";
import { MCPError, tools } from "@/lib/mcp";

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

const PASSWORD = {
  id: "pw-1",
  label: "Example phone",
  last_4_chars: "wxyz",
  created_at: "2026-01-01T00:00:00Z",
  last_used_at: null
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
      "Could not revoke this app password: revoke_carddav_app_password refused It is still active."
    );
    expect(revoke).toHaveBeenCalledWith({ app_password_id: "pw-1" }, "test-token");
    expect(screen.getByText("Example phone")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revoke password" })).not.toBeDisabled();
    // Inline alert only: the hook's default toast is switched off here.
    expect(toastError).not.toHaveBeenCalled();
  });
});
