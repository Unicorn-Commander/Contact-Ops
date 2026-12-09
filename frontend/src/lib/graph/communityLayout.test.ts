import { describe, expect, it } from "vitest";
import {
  getCommunityHubIds,
  getCommunityLayoutTargets,
  getCommunityOrganizationHubIds,
  seedCommunityPositions
} from "./communityLayout";

describe("community layout targets", () => {
  it("keeps five communities deterministic, inside the frame, and apart", () => {
    const communities = ["signal", "field", "civic", "quiet", "lumen"];
    const targets = getCommunityLayoutTargets(communities, 1200, 700, 96);
    const again = getCommunityLayoutTargets(communities, 1200, 700, 96);
    const points = [...targets.values()];

    expect(targets).toEqual(again);
    expect(targets.size).toBe(5);
    expect(points.every((point) => point.x >= 96 && point.x <= 1104 && point.y >= 96 && point.y <= 604)).toBe(true);
    expect(
      Math.min(
        ...points.flatMap((left, leftIndex) =>
          points.slice(leftIndex + 1).map((right) => Math.hypot(left.x - right.x, left.y - right.y))
        )
      )
    ).toBeGreaterThan(150);
  });

  it("seeds nodes near their own community and ranks hubs by degree", () => {
    const nodes = [
      { id: "a", cluster: "one", kind: "Person", val: 4 },
      { id: "b", cluster: "one", kind: "Person", val: 12 },
      { id: "c", cluster: "one", kind: "Organization", val: 30 },
      { id: "d", cluster: "two", kind: "Person", val: 9 }
    ];
    const positions = seedCommunityPositions(nodes, 900, 600);
    const targets = getCommunityLayoutTargets(["one", "two"], 900, 600);
    const one = targets.get("one")!;

    expect(positions.get("a")).toBeDefined();
    expect(Math.hypot(positions.get("a")!.x - one.x, positions.get("a")!.y - one.y)).toBeLessThan(50);
    expect([...getCommunityHubIds(nodes, 1)]).toEqual(["b", "d"]);
    expect([...getCommunityOrganizationHubIds(nodes, 1)]).toEqual(["c"]);
  });
});
