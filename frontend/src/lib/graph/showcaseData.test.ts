import { describe, expect, it } from "vitest";
import { colorForCluster } from "./colorScheme";
import { SHOWCASE_CLUSTERS, SHOWCASE_RELATIONSHIP_TYPES, createShowcaseGraph } from "./showcaseData";

describe("showcase graph generator", () => {
  it("creates the documented deterministic fictional corpus", () => {
    const graph = createShowcaseGraph();
    expect(graph.nodes.filter((node) => node.kind === "Person")).toHaveLength(120);
    expect(graph.nodes.filter((node) => node.kind === "Organization")).toHaveLength(25);
    expect(graph.nodes.filter((node) => node.kind === "Topic")).toHaveLength(10);
    expect(graph.node_count).toBe(155);
    expect(graph.edge_count).toBeGreaterThan(700);
    expect(graph.nodes.every((node) => node.name !== "Aaron" && !node.name.includes("Aaron"))).toBe(true);
    expect(new Set(graph.nodes.map((node) => node.cluster))).toEqual(new Set(SHOWCASE_CLUSTERS));
  });

  it("is stable for the same seed and varies only when asked", () => {
    expect(createShowcaseGraph()).toEqual(createShowcaseGraph());
    expect(createShowcaseGraph(19)).not.toEqual(createShowcaseGraph());
  });

  it("includes every filming relationship type and valid endpoints", () => {
    const graph = createShowcaseGraph();
    const ids = new Set(graph.nodes.map((node) => node.id));
    const types = new Set(graph.links.map((link) => link.type));
    expect(types).toEqual(new Set(SHOWCASE_RELATIONSHIP_TYPES));
    expect(graph.links.every((link) => ids.has(link.source) && ids.has(link.target))).toBe(true);
  });

  it("keeps most edges inside their declared community and a small bridge set between them", () => {
    const graph = createShowcaseGraph();
    const clusters = new Map(graph.nodes.map((node) => [node.id, node.cluster]));
    const crossCommunity = graph.links.filter((link) => clusters.get(link.source) !== clusters.get(link.target));

    expect(crossCommunity.length).toBeGreaterThan(0);
    expect(crossCommunity.length).toBeLessThan(graph.links.length * 0.18);
  });
});

describe("cluster colors", () => {
  it("is deterministic and shared by every node in a community", () => {
    const graph = createShowcaseGraph();
    expect(new Set(SHOWCASE_CLUSTERS.map((cluster) => colorForCluster(cluster))).size).toBe(SHOWCASE_CLUSTERS.length);
    for (const cluster of SHOWCASE_CLUSTERS) {
      const colors = new Set(graph.nodes.filter((node) => node.cluster === cluster).map((node) => node.color));
      expect(colors).toEqual(new Set([colorForCluster(cluster)]));
    }
  });
});
