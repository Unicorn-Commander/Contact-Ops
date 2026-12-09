import { describe, expect, it } from "vitest";
import { placeLabels } from "./labelPlacement";

describe("placeLabels", () => {
  it("keeps the higher-priority label and skips a collision when no legal side remains", () => {
    const placed = placeLabels(
      [
        { id: "hub", name: "Hub", kind: "Person", x: 50, y: 20, width: 70, height: 18, radius: 8, priority: 0 },
        { id: "near", name: "Near", kind: "Person", x: 50, y: 20, width: 70, height: 18, radius: 8, priority: 4 }
      ],
      { viewport: { width: 200, height: 40 }, maxLabels: 4 }
    );

    expect(placed.map((label) => label.id)).toEqual(["hub"]);
    expect(placed[0]).toMatchObject({ side: "right", left: 63, top: 11 });
  });

  it("places labels beside nodes and avoids node obstacles", () => {
    const placed = placeLabels(
      [
        { id: "first", name: "First", kind: "Person", x: 70, y: 60, width: 42, height: 16, radius: 8, priority: 0 },
        { id: "second", name: "Second", kind: "Person", x: 124, y: 60, width: 50, height: 16, radius: 8, priority: 1 }
      ],
      {
        obstacles: [
          { id: "first", x: 70, y: 60, radius: 8 },
          { id: "second", x: 124, y: 60, radius: 8 }
        ],
        maxLabels: 4
      }
    );

    expect(placed).toHaveLength(2);
    expect(placed.every((label) => label.side !== undefined)).toBe(true);
    expect(placed[0].left + placed[0].width <= placed[1].left || placed[1].left + placed[1].width <= placed[0].left || placed[0].top + placed[0].height <= placed[1].top || placed[1].top + placed[1].height <= placed[0].top).toBe(true);
  });
});

