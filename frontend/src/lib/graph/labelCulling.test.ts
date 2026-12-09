import { describe, expect, it } from "vitest";
import { cullLabels } from "./labelCulling";

describe("cullLabels", () => {
  it("keeps the highest-priority label when candidates overlap", () => {
    const labels = cullLabels([
      { id: "low", name: "Low", x: 0, y: 0, priority: 5 },
      { id: "high", name: "High", x: 0, y: 0, priority: 0 },
      { id: "far", name: "Far", x: 160, y: 0, priority: 4 }
    ]);
    expect(labels.map((label) => label.id)).toEqual(["high", "far"]);
  });

  it("responds to zoom by allowing nearby labels at higher scale", () => {
    const candidates = [
      { id: "one", name: "One", x: 0, y: 0 },
      { id: "two", name: "Two", x: 55, y: 0 }
    ];
    expect(cullLabels(candidates, { scale: 1, minDistance: 72 })).toHaveLength(1);
    expect(cullLabels(candidates, { scale: 2, minDistance: 72 })).toHaveLength(2);
  });
});
