/**
 * CO-GRAPH-SHOWCASE-1: the /graph/showcase dogfood route is auth-gated like
 * every other app route. It is registered as a child of the "app" route in
 * frontend/src/routes/index.tsx, whose component is the shared AuthGate (the
 * same guard /graph, /people and the dashboard use), so a signed-out visitor
 * sees the sign-in screen instead of the synthetic graph.
 *
 * The route table is asserted statically here: /graph/showcase must be a
 * child of the auth-gated "app" route, not of the root route (where the
 * dev-only design-system previews and the /auth/callback route live).
 */
import { describe, expect, it } from "vitest";

import { routeTree } from "@/routes";

type FlatRoute = {
  options?: { id?: string; path?: string; getParentRoute?: () => FlatRoute };
  children?: FlatRoute[];
};

function collectRoutes(node: FlatRoute, acc: FlatRoute[] = []): FlatRoute[] {
  acc.push(node);
  for (const child of node.children ?? []) collectRoutes(child, acc);
  return acc;
}

describe("route tree: /graph/showcase is auth-gated (CO-GRAPH-SHOWCASE-1)", () => {
  it("mounts /graph/showcase as a child of the auth-gated app route, like /graph", () => {
    const routes = collectRoutes(routeTree as unknown as FlatRoute);
    const rootRoute = routes[0];
    const appRoute = (rootRoute.children ?? []).find((route) => route.options?.id === "app");
    expect(appRoute).toBeDefined();

    const appChildren = appRoute?.children ?? [];
    const showcase = appChildren.find((route) => route.options?.path === "/graph/showcase");
    const graph = appChildren.find((route) => route.options?.path === "/graph");
    expect(showcase).toBeDefined();
    expect(graph).toBeDefined();
    // Both routes sit under the same parent, whose component is AuthGate.
    expect(showcase?.options?.getParentRoute?.()).toBe(appRoute);
    expect(graph?.options?.getParentRoute?.()).toBe(appRoute);
  });

  it("does not expose /graph/showcase as a direct child of the root route", () => {
    const rootRoute = routeTree as unknown as FlatRoute;
    const rootChildPaths = (rootRoute.children ?? []).map((child) => child.options?.path);

    expect(rootChildPaths).not.toContain("/graph/showcase");
    // The known auth-free route stays a direct root child.
    expect(rootChildPaths).toContain("/auth/callback");
  });
});
