import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchAnalystEnabled } from "@/hooks/useAnalystEnabled";

const reply = (status: number, body: unknown) =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(body), { status }))
  );

describe("fetchAnalystEnabled", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("is true only when the server says so", async () => {
    reply(200, { enabled: true });
    expect(await fetchAnalystEnabled("t")).toBe(true);
  });

  it.each([
    [200, { enabled: false }],
    [200, { enabled: "true" }],
    [200, null],
    [404, { enabled: true }],
    [401, {}]
  ])("is false for %s %j", async (status, body) => {
    reply(status, body);
    expect(await fetchAnalystEnabled("t")).toBe(false);
  });
});
