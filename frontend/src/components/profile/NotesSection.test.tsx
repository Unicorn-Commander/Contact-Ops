import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";
import { MCPError, tools } from "@/lib/mcp";

// CNT-6: a refused delete_note left the note in place with no explanation.

vi.mock("react-oidc-context", () => ({
  useAuth: () => ({
    user: { access_token: "test-token", profile: { sub: "user-1", name: "Ada Example" } },
    signinRedirect: vi.fn()
  })
}));

const NOTE = {
  id: "note-1",
  target_type: "user",
  target_id: null,
  author_type: "user",
  author_id: "user-1",
  text: "Call the example vendor on Monday.",
  source: null,
  created_at: "2026-01-01T00:00:00Z"
};

describe("NotesSection — delete note", () => {
  it("CNT-6: a refused delete shows an error and the note stays listed", async () => {
    vi.spyOn(tools, "listNotes").mockResolvedValue({ items: [NOTE], count: 1 } as never);
    const del = vi
      .spyOn(tools, "deleteNote")
      .mockRejectedValue(new MCPError("FORBIDDEN", "delete_note refused"));
    const { NotesSection } = await import("@/components/profile/NotesSection");

    render(<NotesSection targetType="user" />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await userEvent.click(await screen.findByRole("button", { name: "Delete note" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't delete this note: delete_note refused");
    expect(del).toHaveBeenCalledWith({ note_id: "note-1" }, "test-token");
    expect(screen.getByText("Call the example vendor on Monday.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Delete note" })).not.toBeDisabled());
  });
});
