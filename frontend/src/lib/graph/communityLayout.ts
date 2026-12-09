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

export type ForceNode = CommunityLayoutNode & {
  x?: number;
  y?: number;
  vx?: number;
  vy?: number;
};

export type CommunityForce = ((alpha: number) => void) & {
  initialize?: (nodes: ForceNode[]) => void;
};

const RING_START_ANGLE = -Math.PI / 2;
const FULL_TURN = Math.PI * 2;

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
  const radiusX = Math.max(110, (safeWidth - safePadding * 2) * 0.39);
  const radiusY = Math.max(100, (safeHeight - safePadding * 2) * 0.42);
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

/** Pick deterministic, high-degree organization anchors for the quiet overview labels. */
export function getCommunityOrganizationHubIds(
  nodes: readonly CommunityLayoutNode[],
  perCommunity = 1
): Set<string> {
  const byCommunity = new Map<string, CommunityLayoutNode[]>();
  for (const node of nodes) {
    if (!node.cluster || !isOrganization(node)) continue;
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

/** d3-force-compatible x pull, kept local so the 2D and 3D engines share the
 * exact same community behavior without introducing a second force runtime. */
export function forceX(target: (node: ForceNode) => number, strength: number): CommunityForce {
  let nodes: ForceNode[] = [];
  const force = ((alpha: number) => {
    for (const node of nodes) {
      const x = node.x ?? 0;
      node.vx = (node.vx ?? 0) + (target(node) - x) * strength * alpha;
    }
  }) as CommunityForce;
  force.initialize = (nextNodes) => {
    nodes = nextNodes;
  };
  return force;
}

/** d3-force-compatible y pull for a community centroid. */
export function forceY(target: (node: ForceNode) => number, strength: number): CommunityForce {
  let nodes: ForceNode[] = [];
  const force = ((alpha: number) => {
    for (const node of nodes) {
      const y = node.y ?? 0;
      node.vy = (node.vy ?? 0) + (target(node) - y) * strength * alpha;
    }
  }) as CommunityForce;
  force.initialize = (nextNodes) => {
    nodes = nextNodes;
  };
  return force;
}

/** A small deterministic collision force keeps the constellation cores from
 * turning into a second, smaller pile-up while the graph blooms. */
export function forceCollide(radius: (node: ForceNode) => number, strength = 0.7): CommunityForce {
  let nodes: ForceNode[] = [];
  const force = ((alpha: number) => {
    for (let leftIndex = 0; leftIndex < nodes.length; leftIndex += 1) {
      const left = nodes[leftIndex];
      for (let rightIndex = leftIndex + 1; rightIndex < nodes.length; rightIndex += 1) {
        const right = nodes[rightIndex];
        const dx = (right.x ?? 0) - (left.x ?? 0);
        const dy = (right.y ?? 0) - (left.y ?? 0);
        const distance = Math.hypot(dx, dy) || 0.001;
        const overlap = radius(left) + radius(right) - distance;
        if (overlap <= 0) continue;
        const push = (overlap / distance) * strength * alpha * 0.5;
        const pushX = dx * push;
        const pushY = dy * push;
        left.vx = (left.vx ?? 0) - pushX;
        left.vy = (left.vy ?? 0) - pushY;
        right.vx = (right.vx ?? 0) + pushX;
        right.vy = (right.vy ?? 0) + pushY;
      }
    }
  }) as CommunityForce;
  force.initialize = (nextNodes) => {
    nodes = nextNodes;
  };
  return force;
}
