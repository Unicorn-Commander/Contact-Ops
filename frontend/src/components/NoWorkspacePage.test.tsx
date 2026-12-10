import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { NoWorkspacePage } from "@/components/NoWorkspacePage";

describe("NoWorkspacePage", () => {
  it("says no workspace and links to the configured plans page", () => {
    render(<NoWorkspacePage signupUrl="https://plans.example.com/signup" onSignOut={vi.fn()} />);
    expect(screen.getByText("No workspace yet")).toBeTruthy();
    expect(screen.getByText(/comes with an Ops-Center plan/)).toBeTruthy();
    const link = screen.getByRole("link", { name: "See plans" });
    expect(link.getAttribute("href")).toBe("https://plans.example.com/signup");
  });

  it("shows no plans link when no signup URL is configured", () => {
    render(<NoWorkspacePage onSignOut={vi.fn()} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
  });
});
