export type LabelPlacementCandidate = {
  id: string;
  name: string;
  kind: string;
  x: number;
  y: number;
  width: number;
  height: number;
  radius?: number;
  priority?: number;
};

export type LabelObstacle = {
  id: string;
  x: number;
  y: number;
  radius: number;
};

export type LabelPlacement = LabelPlacementCandidate & {
  left: number;
  top: number;
  side: "right" | "left" | "top" | "bottom";
};

export type LabelPlacementOptions = {
  maxLabels?: number;
  gap?: number;
  obstacles?: readonly LabelObstacle[];
  viewport?: { width: number; height: number };
};

type LabelBox = Pick<LabelPlacement, "left" | "top" | "width" | "height">;

function boxesOverlap(left: LabelBox, right: LabelBox, gap: number) {
  return !(
    left.left + left.width + gap <= right.left ||
    right.left + right.width + gap <= left.left ||
    left.top + left.height + gap <= right.top ||
    right.top + right.height + gap <= left.top
  );
}

function boxHitsCircle(box: LabelBox, circle: LabelObstacle, gap: number) {
  const closestX = Math.max(box.left, Math.min(circle.x, box.left + box.width));
  const closestY = Math.max(box.top, Math.min(circle.y, box.top + box.height));
  const dx = circle.x - closestX;
  const dy = circle.y - closestY;
  const radius = circle.radius + gap;
  return dx * dx + dy * dy < radius * radius;
}

function isFiniteCandidate(candidate: LabelPlacementCandidate) {
  return [candidate.x, candidate.y, candidate.width, candidate.height, candidate.radius ?? 0].every(Number.isFinite);
}

/**
 * Greedy screen-space label placement. Candidates are admitted by priority,
 * tried beside their node in four directions, and skipped when their actual
 * rectangle would collide with an earlier label or any node obstacle.
 */
export function placeLabels(
  candidates: readonly LabelPlacementCandidate[],
  { maxLabels = 24, gap = 5, obstacles = [], viewport }: LabelPlacementOptions = {}
): LabelPlacement[] {
  if (maxLabels <= 0 || candidates.length === 0) return [];

  const sorted = [...candidates]
    .filter((candidate) => isFiniteCandidate(candidate) && candidate.width > 0 && candidate.height > 0)
    .sort(
      (left, right) =>
        (left.priority ?? 10) - (right.priority ?? 10) ||
        left.name.localeCompare(right.name) ||
        left.id.localeCompare(right.id)
    );
  const placed: LabelPlacement[] = [];

  for (const candidate of sorted) {
    if (placed.length >= maxLabels) break;
    const distance = (candidate.radius ?? 0) + gap;
    const options: Array<Pick<LabelPlacement, "left" | "top" | "side">> = [
      { side: "right", left: candidate.x + distance, top: candidate.y - candidate.height / 2 },
      { side: "left", left: candidate.x - distance - candidate.width, top: candidate.y - candidate.height / 2 },
      { side: "top", left: candidate.x - candidate.width / 2, top: candidate.y - distance - candidate.height },
      { side: "bottom", left: candidate.x - candidate.width / 2, top: candidate.y + distance }
    ];

    const placement = options.find((option) => {
      const box = { ...option, width: candidate.width, height: candidate.height };
      if (
        viewport &&
        (box.left < 0 || box.top < 0 || box.left + box.width > viewport.width || box.top + box.height > viewport.height)
      ) {
        return false;
      }
      if (placed.some((other) => boxesOverlap(box, other, gap))) return false;
      return !obstacles.some(
        (obstacle) => obstacle.id !== candidate.id && boxHitsCircle(box, obstacle, gap)
      );
    });

    if (placement) placed.push({ ...candidate, ...placement });
  }

  return placed;
}

