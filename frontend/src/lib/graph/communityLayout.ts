export type CommunityPoint = {
  x: number;
  y: number;
};

export type CommunityLayoutNode = {
  id: string;
  cluster?: string;
  kind?: string;
  val?: number;
  degree?: number;
};

const RING_START_ANGLE = -Math.PI / 2;
const FULL_TURN = Math.PI * 2;

function uniqueCommunities(nodes: readonly CommunityLayoutNode[] | readonly string[]) {
  const values = nodes.map((node) => (typeof node === "string" ? node : node.cluster)).filter(
    (cluster): cluster is string => Boolean(cluster)
  );
  return [...new Set(values)];
}

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(max, value));
}

/**
 * Stable constellation centres. The ring keeps the five showcase communities
 * apart while leaving a little breathing room in the middle for bridge edges.
 * The first-seen community order is intentional: the seeded fixture and any
 * filtered view retain the same colour/story order between renders.
 */
export function getCommunityLayoutTargets(
  communities: readonly string[],
  width: number,
  height: number,
  padding = 96
): Map<string, CommunityPoint> {
  const unique = [...new Set(communities)];
  if (unique.length === 0) return new Map();

  const safeWidth = Math.max(320, width);
  const safeHeight = Math.max(320, height);
  const safePadding = Math.max(36, Math.min(padding, Math.min(safeWidth, safeHeight) * 0.28));
  const center = { x: safeWidth / 2, y: safeHeight / 2 };
  const radiusX = Math.max(110, (safeWidth - safePadding * 2) * 0.36);
  const radiusY = Math.max(100, (safeHeight - safePadding * 2) * 0.34);
  const targets = new Map<string, CommunityPoint>();

  unique.forEach((community, index) => {
    const angle = RING_START_ANGLE + (index / unique.length) * FULL_TURN;
    targets.set(community, {
      x: clamp(center.x + Math.cos(angle) * radiusX, safePadding, safeWidth - safePadding),
      y: clamp(center.y + Math.sin(angle) * radiusY, safePadding, safeHeight - safePadding)
    });
  });

  return targets;
}

/** Seed each community close to its centroid so the first two seconds bloom
 * outward from visible islands instead of starting as one random hairball. */
export function seedCommunityPositions(
  nodes: readonly CommunityLayoutNode[],
  width: number,
  height: number
): Map<string, CommunityPoint> {
  const targets = getCommunityLayoutTargets(
    nodes.map((node) => node.cluster ?? ""),
    width,
    height
  );
  const seenByCommunity = new Map<string, number>();
  const positions = new Map<string, CommunityPoint>();

  for (const node of nodes) {
    if (!node.cluster) continue;
    const target = targets.get(node.cluster);
    if (!target) continue;
    const index = seenByCommunity.get(node.cluster) ?? 0;
    seenByCommunity.set(node.cluster, index + 1);
    const angle = index * 2.399963229728653;
    const radius = 16 + (index % 7) * 4;
    positions.set(node.id, {
      x: target.x + Math.cos(angle) * radius,
      y: target.y + Math.sin(angle) * radius
    });
  }

  return positions;
}

function isOrganization(node: CommunityLayoutNode) {
  const kind = node.kind?.toLowerCase();
  return kind === "organization" || kind === "organisation" || kind === "org" || kind === "company";
}

/** Pick deterministic, high-degree people/topics for the overview labels. */
export function getCommunityHubIds(
  nodes: readonly CommunityLayoutNode[],
  perCommunity = 3
): Set<string> {
  const byCommunity = new Map<string, CommunityLayoutNode[]>();
  for (const node of nodes) {
    if (!node.cluster || isOrganization(node)) continue;
    const members = byCommunity.get(node.cluster) ?? [];
    members.push(node);
    byCommunity.set(node.cluster, members);
  }

  const hubs = new Set<string>();
  for (const members of byCommunity.values()) {
    [...members]
      .sort(
        (left, right) =>
          (right.degree ?? right.val ?? 0) - (left.degree ?? left.val ?? 0) ||
          left.id.localeCompare(right.id)
      )
      .slice(0, Math.max(0, perCommunity))
      .forEach((node) => hubs.add(node.id));
  }
  return hubs;
}

