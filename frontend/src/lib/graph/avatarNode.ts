/**
 * Avatar/logo node rendering for the relationship graph — the "people graph"
 * look. People render as circular initials pucks and organizations as rounded-
 * square tiles, both coloured by the SAME deterministic hue as the directory
 * cards (`@/lib/avatar`), so an entity is instantly recognizable in the list and
 * in the graph. Two renderers share one visual language:
 *   - 2D: `drawAvatarNode2d` paints directly into the ForceGraph2D canvas with
 *     zoom-aware level-of-detail (initials only appear once the puck is big
 *     enough on screen).
 *
 * (3D nodes use ForceGraph3D's default coloured spheres — see GraphCanvas. The
 * old custom CanvasTexture sprite was removed: it both blanked the 3D scene and
 * pulled a second `three` instance into the static bundle, which broke
 * react-force-graph-3d's force layout. `three` now lives ONLY in the dynamic 3D
 * chunk.)
 *
 * No remote photos are loaded yet (the graph node payload carries no image URL),
 * so the monogram puck IS the avatar — which keeps the graph fast, sovereign
 * (no third-party image egress), and visually consistent with the rest of the app.
 */
import { avatarColor } from "@/lib/avatar";
import { initials } from "@/lib/utils";

type GraphNodeLike = {
  id: string;
  name: string;
  kind: string;
  val?: number;
  color?: string;
  x?: number;
  y?: number;
};

function isOrgKind(kind: string): boolean {
  const k = kind.toLowerCase();
  return k === "organization" || k === "org" || k === "company";
}

function isTopicKind(kind: string): boolean {
  const k = kind.toLowerCase();
  return k === "topic" || k === "tag";
}

/** Node radius in graph units, derived from the node's `val` (importance). */
export function avatarNodeRadius(node: GraphNodeLike): number {
  return Math.max(3.2, Math.min(12, 2.6 + Math.sqrt(node.val ?? 4) * 1.15));
}

function roundRectPath(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  rad: number
): void {
  ctx.moveTo(x + rad, y);
  ctx.arcTo(x + w, y, x + w, y + h, rad);
  ctx.arcTo(x + w, y + h, x, y + h, rad);
  ctx.arcTo(x, y + h, x, y, rad);
  ctx.arcTo(x, y, x + w, y, rad);
}

export type AvatarDrawOptions = {
  highlighted: boolean;
  dimmed?: boolean;
  showLabel?: boolean;
  labelPlacement?: {
    left: number;
    top: number;
    width: number;
    height: number;
    side: "right" | "left" | "top" | "bottom";
  };
  /** Seconds-like phase used for the subtle hub breathing glow. */
  ambientPhase?: number;
  ambientHub?: boolean;
  /** Resolved ring colour (canvas-ready) for resting nodes. */
  ringColor: string;
  /** Resolved ring colour for the selected/hovered/incident set. */
  ringColorActive: string;
};

/**
 * Paint one node as an avatar puck into the 2D force-graph canvas. Used as
 * `nodeCanvasObject` with `nodeCanvasObjectMode="replace"`.
 */
export function drawAvatarNode2d(
  node: GraphNodeLike,
  ctx: CanvasRenderingContext2D,
  globalScale: number,
  opts: AvatarDrawOptions
): void {
  const x = node.x ?? 0;
  const y = node.y ?? 0;
  const org = isOrgKind(node.kind);
  const topic = isTopicKind(node.kind);
  const r = avatarNodeRadius(node) * (opts.highlighted ? 1.25 : 1);
  const fill = node.color?.startsWith("#") || node.color?.startsWith("rgb") ? node.color : avatarColor(node.name || node.id);
  const hash = [...(node.id || node.name)].reduce((sum, character) => sum + character.charCodeAt(0), 0);
  const pulse = opts.ambientHub && opts.ambientPhase != null
    ? 0.5 + Math.sin(opts.ambientPhase * Math.PI * 2 + hash * 0.17) * 0.5
    : 0;

  ctx.save();
  ctx.globalAlpha = opts.dimmed ? 0.13 : 1;
  if (opts.ambientHub && !opts.dimmed) {
    ctx.save();
    ctx.globalAlpha = 0.07 + pulse * 0.09;
    ctx.shadowColor = fill;
    ctx.shadowBlur = (24 + pulse * 16) / globalScale;
    ctx.fillStyle = fill;
    ctx.beginPath();
    ctx.arc(x, y, r * (1.55 + pulse * 0.18), 0, Math.PI * 2);
    ctx.fill();
    ctx.globalAlpha = 0.12 + pulse * 0.08;
    ctx.shadowBlur = 0;
    ctx.lineWidth = 1.2 / globalScale;
    ctx.strokeStyle = fill;
    ctx.beginPath();
    ctx.arc(x, y, r * (1.28 + pulse * 0.06), 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }
  // A restrained shadow gives the otherwise flat canvas nodes a soft bloom.
  ctx.shadowColor = fill;
  ctx.shadowBlur = (opts.highlighted ? 15 : 7 + pulse * 5) / globalScale;
  // Puck body.
  ctx.beginPath();
  if (topic) {
    ctx.moveTo(x, y - r);
    ctx.lineTo(x + r, y);
    ctx.lineTo(x, y + r);
    ctx.lineTo(x - r, y);
    ctx.closePath();
  } else if (org) {
    roundRectPath(ctx, x - r, y - r, r * 2, r * 2, r * 0.34);
  } else {
    ctx.arc(x, y, r, 0, Math.PI * 2);
  }
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.shadowBlur = 0;
  // Ring — brand-tinted when the node is in focus, soft otherwise.
  ctx.lineWidth = (opts.highlighted ? 2 : 1.1) / globalScale;
  ctx.strokeStyle = opts.highlighted ? opts.ringColorActive : opts.ringColor;
  ctx.stroke();
  // Initials — level-of-detail: only when the puck is large enough on screen to
  // be legible, so a zoomed-out overview reads as calm coloured dots.
  if (!topic && r * globalScale > (opts.ambientHub ? 5.2 : 7)) {
    const text = initials(node.name) || "?";
    ctx.fillStyle = "white";
    ctx.font = `600 ${r * 0.84}px Inter, ui-sans-serif, system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, x, y + r * 0.04);
  }
  if (opts.showLabel && opts.labelPlacement && globalScale > 0.45) {
    const placement = opts.labelPlacement;
    const labelFontSize = org ? Math.max(9, Math.min(12, 12 / globalScale)) : Math.max(8, Math.min(10.5, 10 / globalScale));
    const labelX = placement.left;
    const labelY = placement.top;
    const anchorX = placement.side === "right" ? labelX : placement.side === "left" ? labelX + placement.width : x;
    const anchorY = placement.side === "top" ? labelY + placement.height : placement.side === "bottom" ? labelY : y;
    ctx.strokeStyle = org ? "rgba(207, 235, 255, 0.24)" : "rgba(238, 243, 250, 0.13)";
    ctx.lineWidth = 0.8 / globalScale;
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(anchorX, anchorY + (placement.side === "right" || placement.side === "left" ? placement.height / 2 - y : 0));
    ctx.stroke();
    ctx.font = `${org ? 650 : 500} ${labelFontSize}px Inter, ui-sans-serif, system-ui, sans-serif`;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillStyle = opts.dimmed ? "rgba(14, 20, 29, 0.32)" : org ? "rgba(14, 20, 29, 0.94)" : "rgba(14, 20, 29, 0.82)";
    ctx.beginPath();
    roundRectPath(ctx, labelX, labelY, placement.width, placement.height, 4 / globalScale);
    ctx.fill();
    ctx.fillStyle = opts.dimmed ? "rgba(238, 243, 250, 0.35)" : org ? "rgba(238, 243, 250, 0.96)" : "rgba(214, 224, 236, 0.82)";
    ctx.fillText(node.name, labelX + 6 / globalScale, labelY + placement.height / 2);
  }
  ctx.restore();
}

/**
 * Paint the node's clickable/hover hit-area for the 2D graph. Used as
 * `nodePointerAreaPaint` so hit-testing matches the custom puck shape.
 */
export function paintAvatarPointerArea2d(
  node: GraphNodeLike,
  color: string,
  ctx: CanvasRenderingContext2D
): void {
  const x = node.x ?? 0;
  const y = node.y ?? 0;
  const r = avatarNodeRadius(node);
  ctx.beginPath();
  if (isTopicKind(node.kind)) {
    ctx.moveTo(x, y - r);
    ctx.lineTo(x + r, y);
    ctx.lineTo(x, y + r);
    ctx.lineTo(x - r, y);
    ctx.closePath();
  } else if (isOrgKind(node.kind)) roundRectPath(ctx, x - r, y - r, r * 2, r * 2, r * 0.34);
  else ctx.arc(x, y, r, 0, Math.PI * 2);
  ctx.fillStyle = color;
  ctx.fill();
}
