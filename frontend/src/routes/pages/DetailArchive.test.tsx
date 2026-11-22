import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { makeTestQueryClient, withQueryClient } from "@/test/utils";
import { MCPError, UnauthorizedError, tools } from "@/lib/mcp";

// CNT-5: the person/org detail actions used `void mutateAsync(...)` with no
// catch. Each refusal must now be visible (one toast) and a refused archive
// must NOT navigate away from the still-active record.

const toastError = vi.hoisted(() => vi.fn());
const navigate = vi.hoisted(() => vi.fn());
const params = vi.hoisted(() => ({ id: "" }));
// ONE shared redirect spy, so the 401 path can assert the sign-in redirect.
const signinRedirect = vi.hoisted(() => vi.fn());

vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: toastError, success: vi.fn() })
}));
vi.mock("react-oidc-context", () => ({
  useAuth: () => ({ user: { access_token: "test-token", profile: {} }, signinRedirect })
}));
vi.mock("@tanstack/react-router", () => ({
  useParams: () => params,
  useNavigate: () => navigate,
  Link: ({ children }: { children: React.ReactNode }) => <a href="#">{children}</a>
}));
// @/routes is the router module that imports these pages back (a cycle that
// leaves AuditList undefined at render); stub just that export.
vi.mock("@/routes", () => ({ AuditList: () => null }));
// Children that open their own mutation suites and have their own tests.
vi.mock("@/components/domain/ContactDetailsEditor", () => ({ ContactDetailsEditor: () => null }));
vi.mock("@/components/domain/PersonNamesEditor", () => ({ PersonNamesEditor: () => null }));

const refused = (message: string) => new MCPError("FORBIDDEN", message);

describe("CNT-5 — person/org detail actions surface failures", () => {
  beforeEach(() => {
    toastError.mockReset();
    navigate.mockReset();
    signinRedirect.mockReset();
    // Drive the real read hooks through the tool layer (no useMcp mock).
    vi.spyOn(tools, "getPerson").mockResolvedValue({
      person_id: "person-1",
      display_name: "Ada Example",
      relationship_category: null,
      emails: [],
      phones: []
    } as never);
    vi.spyOn(tools, "listPhotos").mockResolvedValue({ items: [], count: 0 } as never);
    vi.spyOn(tools, "getOrganization").mockResolvedValue({
      organization: { org_id: "org-1", display_name: "Example Org" },
      employee_count: 0
    } as never);
    // usePeople reads through search_people (useMcp.ts), not list_people.
    vi.spyOn(tools, "searchPeople").mockResolvedValue({ items: [], count: 0 } as never);
  });

  it("a refused person archive shows one error and stays on the person", async () => {
    params.id = "person-1";
    const archive = vi.spyOn(tools, "archivePerson").mockRejectedValue(refused("archive_person refused"));
    const { PersonDetailRoute } = await import("@/routes/pages/People");
    render(<PersonDetailRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await screen.findByRole("heading", { name: "Ada Example" });

    await userEvent.click(screen.getByRole("button", { name: "Archive" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith("Couldn't archive this person: archive_person refused");
    expect(archive).toHaveBeenCalledWith({ person_id: "person-1", reason: "other" }, "test-token");
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { name: "Ada Example" })).toBeInTheDocument();
  });

  it("a successful person archive still navigates back to the list", async () => {
    params.id = "person-1";
    vi.spyOn(tools, "archivePerson").mockResolvedValue({ ok: true });
    const { PersonDetailRoute } = await import("@/routes/pages/People");
    render(<PersonDetailRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await screen.findByRole("heading", { name: "Ada Example" });

    await userEvent.click(screen.getByRole("button", { name: "Archive" }));

    await waitFor(() => expect(navigate).toHaveBeenCalledWith({ to: "/people" }));
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a refused relationship-category change shows one error", async () => {
    params.id = "person-1";
    const setCategory = vi
      .spyOn(tools, "setRelationshipCategory")
      .mockRejectedValue(refused("set_relationship_category refused"));
    const { PersonDetailRoute } = await import("@/routes/pages/People");
    render(<PersonDetailRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await screen.findByRole("heading", { name: "Ada Example" });

    await userEvent.click(screen.getByRole("button", { name: /Relationship/ }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Mentor" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith(
      "Couldn't change the relationship category: set_relationship_category refused"
    );
    expect(setCategory).toHaveBeenCalledWith({ person_id: "person-1", category: "Mentor" }, "test-token");
  });

  it("a refused organization archive shows one error and stays on the org", async () => {
    params.id = "org-1";
    const archive = vi
      .spyOn(tools, "archiveOrganization")
      .mockRejectedValue(refused("archive_organization refused"));
    const { OrgDetailRoute } = await import("@/routes/pages/Orgs");
    render(<OrgDetailRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await screen.findByRole("heading", { name: "Example Org" });

    await userEvent.click(screen.getByRole("button", { name: "Archive" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith("Couldn't archive this organization: archive_organization refused");
    expect(archive).toHaveBeenCalledWith({ org_id: "org-1", reason: "other" }, "test-token");
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { name: "Example Org" })).toBeInTheDocument();
  });

  it("CNT-7b/7c: a 401 on archive or category change redirects to sign-in, no toast", async () => {
    params.id = "person-1";
    vi.spyOn(tools, "archivePerson").mockRejectedValue(new UnauthorizedError());
    const setCategory = vi.spyOn(tools, "setRelationshipCategory").mockRejectedValue(new UnauthorizedError());
    const { PersonDetailRoute } = await import("@/routes/pages/People");
    const view = render(<PersonDetailRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await screen.findByRole("heading", { name: "Ada Example" });

    await userEvent.click(screen.getByRole("button", { name: "Archive" }));
    await userEvent.click(screen.getByRole("button", { name: /Relationship/ }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Mentor" }));
    await waitFor(() => expect(setCategory).toHaveBeenCalled());
    await waitFor(() => expect(signinRedirect).toHaveBeenCalledTimes(2));
    view.unmount();

    params.id = "org-1";
    const archiveOrg = vi.spyOn(tools, "archiveOrganization").mockRejectedValue(new UnauthorizedError());
    const { OrgDetailRoute } = await import("@/routes/pages/Orgs");
    render(<OrgDetailRoute />, { wrapper: withQueryClient(makeTestQueryClient()) });
    await screen.findByRole("heading", { name: "Example Org" });
    await userEvent.click(screen.getByRole("button", { name: "Archive" }));
    await waitFor(() => expect(archiveOrg).toHaveBeenCalled());
    await waitFor(() => expect(signinRedirect).toHaveBeenCalledTimes(3));

    expect(toastError).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });
});
