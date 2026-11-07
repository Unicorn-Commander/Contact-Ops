export type LabelCandidate = {
  id: string;
  x: number;
  y: number;
  name: string;
  priority?: number;
  kind?: string;
};

export type LabelCullOptions = {
  scale?: number;
  maxLabels?: number;
  minDistance?: number;
};

/**
 * Greedy screen-space label culling. Candidates are ranked first, then a label
 * is admitted only when it is far enough from labels already admitted. Keeping
 * this pure makes the graph's zoom-level LOD deterministic and easy to test.
 */
export function cullLabels(
  candidates: readonly LabelCandidate[],
  { scale = 1, maxLabels = 16, minDistance = 72 }: LabelCullOptions = {}
): LabelCandidate[] {
  if (maxLabels <= 0 || candidates.length === 0) return [];
  const safeScale = Math.max(0.25, scale);
  const layoutDistance = minDistance / safeScale;
  const distanceSquared = layoutDistance * layoutDistance;
  const sorted = [...candidates]
    .filter((candidate) => Number.isFinite(candidate.x) && Number.isFinite(candidate.y))
    .sort(
      (left, right) =>
        (left.priority ?? 10) - (right.priority ?? 10) ||
        left.name.localeCompare(right.name) ||
        left.id.localeCompare(right.id)
    );
  const visible: LabelCandidate[] = [];
  for (const candidate of sorted) {
    if (
      visible.some((other) => {
        const dx = candidate.x - other.x;
        const dy = candidate.y - other.y;
        return dx * dx + dy * dy < distanceSquared;
      })
    ) {
      continue;
    }
    visible.push(candidate);
    if (visible.length >= maxLabels) break;
  }
  return visible;
}
