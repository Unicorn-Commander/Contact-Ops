import { describe, expect, it } from "vitest";
import { hasFiniteLinkPositions } from "./graphGeometry";

describe("hasFiniteLinkPositions", () => {
  it("accepts links whose force endpoints have finite x and y coordinates", () => {
    expect(
      hasFiniteLinkPositions({
        source: { x: 120, y: 40 },
        target: { x: 280, y: 160 }
      })
    ).toBe(true);
  });

  it("rejects a transient endpoint with a missing or invalid y coordinate", () => {
    expect(hasFiniteLinkPositions({ source: { x: 120 }, target: { x: 280, y: 160 } })).toBe(false);
    expect(hasFiniteLinkPositions({ source: { x: 120, y: Number.NaN }, target: { x: 280, y: 160 } })).toBe(false);
    expect(hasFiniteLinkPositions({ source: "source-id", target: { x: 280, y: 160 } })).toBe(false);
  });
});
