type PositionedEndpoint = {
  x?: unknown;
  y?: unknown;
};

type GraphLinkLike = {
  source?: string | PositionedEndpoint | null;
  target?: string | PositionedEndpoint | null;
};

/**
 * The canvas renderer checks an endpoint's `x` property before drawing, but
 * older force-graph frames can briefly expose an endpoint whose `y` is still
 * unset. Canvas treats that missing coordinate as zero, creating a false line
 * from the top edge. Keep every link-dependent paint path behind this guard.
 */
export function hasFiniteLinkPositions(link: GraphLinkLike) {
  const source = link.source;
  const target = link.target;
  if (!source || typeof source === "string" || !target || typeof target === "string") return false;
  return [source.x, source.y, target.x, target.y].every((value) => typeof value === "number" && Number.isFinite(value));
}
