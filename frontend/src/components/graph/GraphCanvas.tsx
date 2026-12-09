import { GraphEmptyState } from "@/components/graph/GraphEmptyState";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type ForceGraphMethods } from "react-force-graph-3d";
import ForceGraph2D, { type ForceGraphMethods as ForceGraphMethods2D } from "react-force-graph-2d";
import { Box, Network } from "lucide-react";
import { Skeleton } from "@/components/ui/skeleton";
import { MonoNumeric, Spinner } from "@/design-system";
import { forceConfig } from "@/lib/graph/forceConfig";
import { colorForCluster, colorForNode, edgeChannel, isProposeOnlyRelationship } from "@/lib/graph/colorScheme";
import { avatarColor } from "@/lib/avatar";
import { avatarNodeRadius, drawAvatarNode2d, paintAvatarPointerArea2d } from "@/lib/graph/avatarNode";
import { hasFiniteLinkPositions } from "@/lib/graph/graphGeometry";
import {
  forceCollide as communityForceCollide,
  forceX as communityForceX,
  forceY as communityForceY,
  getCommunityHubIds,
  getCommunityLayoutTargets,
  getCommunityOrganizationHubIds,
  seedCommunityPositions,
  type CommunityLayoutNode,
  type ForceNode
} from "@/lib/graph/communityLayout";
import { placeLabels, type LabelPlacement, type LabelPlacementCandidate } from "@/lib/graph/labelPlacement";
import { cn } from "@/lib/utils";
import type { EgoGraph, GraphLink, GraphNode } from "@/hooks/useEgoGraph";

export type GraphRenderMode = "auto" | "2d" | "3d";

type ScreenLabel = {
  id: string;
  name: string;
  kind: string;
  left: number;
  top: number;
  width: number;
  height: number;
  side: LabelPlacement["side"];
  highlight: boolean;
  primary: boolean;
};

type ScreenCommunityTag = {
  id: string;
  name: string;
  left: number;
  top: number;
  width: number;
  height: number;
  color: string;
};

type LayoutGraphNode = GraphNode & {
  x?: number;
  y?: number;
  z?: number;
  vx?: number;
  vy?: number;
  cluster?: string;
  degree?: number;
};

type SvgLayoutNode = GraphNode & {
  sx: number;
  sy: number;
};

const LABEL_CEILING = 28;

// Single source of truth for the reduced-motion media query. The low-power
// probe, the live hook, and its change listener all read this one string so the
// subscription can never drift from the value it observes.
export const PREFERS_REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";

type ForceApi = {
  d3Force: (name: string, force?: unknown) => unknown;
  d3ReheatSimulation: () => unknown;
};

type LinkForceApi = {
  distance?: (accessor: (link: GraphLink) => number) => unknown;
};

type ChargeForceApi = {
  strength?: (strength: number) => unknown;
};

type CenterForceApi = {
  x?: (x: number) => unknown;
  y?: (y: number) => unknown;
  strength?: (strength: number) => unknown;
};

function communityOf(node: GraphNode | undefined | null) {
  const candidate = node as (GraphNode & { cluster?: string }) | undefined | null;
  return candidate?.cluster ?? null;
}

function isOrganizationKind(kind: string) {
  const normalized = kind.toLowerCase();
  return normalized === "organization" || normalized === "organisation" || normalized === "org" || normalized === "company";
}

function stableLinkHash(link: GraphLink) {
  const source = resolveNodeId(link.source as string | GraphNode | undefined) ?? "";
  const target = resolveNodeId(link.target as string | GraphNode | undefined) ?? "";
  let hash = 2166136261;
  for (const character of `${source}:${target}:${link.type}`) {
    hash ^= character.charCodeAt(0);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

function detectLowPowerHint() {
  if (typeof window === "undefined") return false;
  const reducedMotion = window.matchMedia?.(PREFERS_REDUCED_MOTION_QUERY)?.matches ?? false;
  const lowMemory = typeof navigator !== "undefined" && "deviceMemory" in navigator && Number((navigator as Navigator & { deviceMemory?: number }).deviceMemory ?? 8) <= 4;
  const lowCores = typeof navigator !== "undefined" && Number(navigator.hardwareConcurrency ?? 8) <= 4;
  const automatedBrowser = typeof navigator !== "undefined" && Boolean(navigator.webdriver);
  const hasWebGL = (() => {
    try {
      const canvas = document.createElement("canvas");
      return Boolean(canvas.getContext("webgl") || canvas.getContext("experimental-webgl"));
    } catch {
      return false;
    }
  })();
  return automatedBrowser || reducedMotion || lowMemory || lowCores || !hasWebGL;
}

function prefersReducedMotion() {
  if (typeof window === "undefined") return false;
  return window.matchMedia?.(PREFERS_REDUCED_MOTION_QUERY)?.matches ?? false;
}

function resolveNodeId(value: string | GraphNode | undefined | null) {
  if (!value) return null;
  return typeof value === "string" ? value : value.id;
}

function normalizeKind(kind: string) {
  return kind.toLowerCase();
}

function nodeKindClass(kind: string) {
  switch (normalizeKind(kind)) {
    case "person":
      return "border-primary/25 bg-primary/10 text-foreground";
    case "organization":
    case "org":
      return "border-info/25 bg-info/10 text-foreground";
    case "agent":
      return "border-confidence-amber/35 bg-confidence-amber/10 text-foreground";
    case "topic":
      return "border-warning/25 bg-warning/10 text-foreground";
    case "tag":
      return "border-confidence-rose/30 bg-confidence-rose/10 text-foreground";
    default:
      return "border-border bg-card/90 text-foreground";
  }
}

function nodePriority(node: GraphNode, selectedNodeId: string | null, hoveredNodeId: string | null, rootPersonId?: string) {
  if (node.id === selectedNodeId) return 0;
  if (node.id === hoveredNodeId) return 1;
  if (rootPersonId && node.id === rootPersonId) return 2;
  return 3;
}

function linkLabel(link: GraphLink) {
  const confidence = Math.round((link.strength ?? 0) * 100);
  return `${link.type} · ${confidence}% confidence`;
}

function nodeTooltip(node: GraphNode) {
  return `${node.name} · ${node.kind}`;
}

// Resolve a design-token colour to a PLAIN rgba() string the WebGL renderer can
// parse. three.js / 3d-force-graph (via `polished`) only understand
// hex/rgb(a)/hsl/named — NOT CSS vars, NOT `oklch()`/`color()`, and they THROW
// ("polished error #5: invalid color") on `currentColor`. That throw crashes
// the 3D render loop → blank graph (2D silently tolerates bad colours, which is
// why only 3D broke). Rasterizing the colour to a 1×1 pixel round-trips ANY
// valid CSS colour — oklch included — to a guaranteed rgba() string.
function tokenColorToCanvasColor(tokenColor: string, fallback = "rgba(139,139,139,1)") {
  if (typeof window === "undefined" || typeof document === "undefined") return fallback;
  let cssColor = tokenColor;
  const variable = tokenColor.match(/var\(--([^)]+)\)/)?.[1];
  if (variable) {
    const channel = window.getComputedStyle(document.documentElement).getPropertyValue(`--${variable}`).trim();
    if (!channel) return fallback;
    const alpha = tokenColor.match(/\/\s*([^)]+)\)/)?.[1]?.trim();
    cssColor = alpha ? `oklch(${channel} / ${alpha})` : `oklch(${channel})`;
  }
  try {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return fallback;
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = "#888888"; // safe base if the next assignment is rejected
    ctx.fillStyle = cssColor;
    ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return `rgba(${r}, ${g}, ${b}, ${(a / 255).toFixed(3)})`;
  } catch {
    return fallback;
  }
}

function colorWithAlpha(color: string, alpha: number) {
  const normalized = color.startsWith("#") ? tokenColorToCanvasColor(color) : color;
  const rgba = normalized.match(/^rgba?\(([^)]+)\)$/i);
  if (rgba) {
    const channels = rgba[1].split(",").slice(0, 3).map((channel) => channel.trim());
    return `rgba(${channels.join(", ")}, ${Math.max(0, Math.min(1, alpha))})`;
  }
  return normalized;
}

function canvasRoundRect(
  ctx: CanvasRenderingContext2D,
  left: number,
  top: number,
  width: number,
  height: number,
  radius: number
) {
  const right = left + width;
  const bottom = top + height;
  ctx.beginPath();
  ctx.moveTo(left + radius, top);
  ctx.arcTo(right, top, right, bottom, radius);
  ctx.arcTo(right, bottom, left, bottom, radius);
  ctx.arcTo(left, bottom, left, top, radius);
  ctx.arcTo(left, top, right, top, radius);
  ctx.closePath();
}

export function GraphCanvas({
  graph,
  selectedNodeId,
  renderMode,
  rootPersonId,
  hiddenEdgeTypes,
  focusNodeId,
  cinematic = false,
  tourNonce = 0,
  ambientMotion = false,
  loading = false,
  fitNonce = 0,
  className,
  onNodeClick,
  onBackgroundClick
}: {
  graph?: EgoGraph;
  selectedNodeId: string | null;
  renderMode: GraphRenderMode;
  rootPersonId?: string;
  /** Relationship types the user has toggled OFF in the controls. */
  hiddenEdgeTypes?: Set<string>;
  /** Imperatively fly the camera to this node when search or a selection changes. */
  focusNodeId?: string | null;
  /** Enable the deliberately slow 3D auto-orbit used by the showcase. */
  cinematic?: boolean;
  /** Bump to fly through the current communities and return to overview. */
  tourNonce?: number;
  /** Keep the canvas alive for the showcase's low-cost ambient glow. */
  ambientMotion?: boolean;
  loading?: boolean;
  /** Bump this from the controls to imperatively re-fit ("Recenter") on demand. */
  fitNonce?: number;
  className?: string;
  onNodeClick: (node: GraphNode) => void;
  /** Clicking empty canvas — used to dismiss the node detail drawer. */
  onBackgroundClick?: () => void;
}) {
  const [wrapElement, setWrapElement] = useState<HTMLDivElement | null>(null);
  const graphRef = useRef<ForceGraphMethods<GraphNode, GraphLink> | undefined>(undefined);
  const graph2dRef = useRef<ForceGraphMethods2D<GraphNode, GraphLink> | undefined>(undefined);
  const [size, setSize] = useState({ width: 900, height: 700 });
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [engineTick, setEngineTick] = useState(0);
  const engineTickRef = useRef(0);
  const engineFrameRef = useRef<number | null>(null);
  const tourTimeoutsRef = useRef<number[]>([]);
  const ambientPhaseRef = useRef(0);
  const labelPlacementCacheRef = useRef({ key: "", placements: new Map<string, LabelPlacement>() });
  const lowPowerHint = useMemo(() => detectLowPowerHint(), []);
  // lowPowerHint is sampled once at mount; this stays live so a mid-session flip
  // of the OS "reduce motion" setting retires the ambient loop and auto-orbit
  // without a reload.
  const [reducedMotion, setReducedMotion] = useState(prefersReducedMotion);
  // Live mirror for stable camera callbacks that must read the current setting
  // at tween time without re-subscribing their effects on every OS flip.
  const reducedMotionRef = useRef(reducedMotion);
  const ambientActive = ambientMotion && !reducedMotion;
  const effectiveMode: "2d" | "3d" = renderMode === "auto" ? (lowPowerHint ? "2d" : "3d") : renderMode;
  const [colorVersion, setColorVersion] = useState(0);

  // Load ForceGraph3D as a CLIENT-ONLY dynamic import (the pattern the sibling
  // apps — customer-ops/meeting-ops — use). A static import evaluates
  // react-force-graph-3d + its three/d3-force-3d at chunk-load, and the
  // component can start its animation cycle before the force layout exists →
  // "Cannot read properties of undefined (reading 'tick')" → blank 3D. Deferring
  // the import to post-mount lets the module fully initialise first.
  // Typed `any` like the sibling apps' dynamic-loaded force graph — the props
  // below are the same ones the static <ForceGraph3D> type-checked.
  // (`no-explicit-any` is disabled repo-wide, so no inline directive is needed.)
  const [FG3D, setFG3D] = useState<any>(null);
  const [threeModule, setThreeModule] = useState<typeof import("three") | null>(null);
  useEffect(() => {
    if (effectiveMode !== "3d") return;
    let alive = true;
    // 3d-force-graph will use window.THREE when it exists. Loading the same
    // module instance first keeps custom node geometry compatible with the
    // renderer and avoids the duplicate-THREE failure that custom sprites can
    // trigger in some bundlers.
    void import("three").then((three) => {
      if (typeof window !== "undefined") {
        (window as Window & { THREE?: typeof three }).THREE = three;
      }
      if (alive) setThreeModule(three);
      return import("react-force-graph-3d");
    }).then((m) => {
      if (alive) setFG3D(() => m.default);
    });
    return () => {
      alive = false;
    };
  }, [effectiveMode]);

  useEffect(() => {
    if (!wrapElement) return;
    // Loading/empty states do not mount a canvas. Subscribe when its actual
    // element appears, not only during the component's initial loading render.
    const measure = (rect: Pick<DOMRectReadOnly, "width" | "height">) => {
      const next = { width: Math.max(320, rect.width), height: Math.max(320, rect.height) };
      setSize((previous) => previous.width === next.width && previous.height === next.height ? previous : next);
    };
    measure(wrapElement.getBoundingClientRect());
    const observer = new ResizeObserver(([entry]) => measure(entry.contentRect));
    observer.observe(wrapElement);
    return () => observer.disconnect();
  }, [wrapElement]);


  useEffect(() => {
    const controls = graphRef.current?.controls?.() as
      | { autoRotate?: boolean; autoRotateSpeed?: number; enableDamping?: boolean; enablePan?: boolean; enableZoom?: boolean }
      | undefined;
    if (!controls) return;
    controls.autoRotate = effectiveMode === "3d" && cinematic && !lowPowerHint && !reducedMotion;
    controls.autoRotateSpeed = 0.24;
    controls.enableDamping = true;
    controls.enablePan = true;
    controls.enableZoom = true;
    // FG3D mounts asynchronously (dynamic import), so the ref does not exist on
    // the first pass; re-run once it does or the autoRotate gate never applies.
  }, [cinematic, effectiveMode, lowPowerHint, reducedMotion, FG3D]);

  useEffect(() => {
    const media = window.matchMedia?.(PREFERS_REDUCED_MOTION_QUERY);
    if (!media) return;
    const update = () => {
      reducedMotionRef.current = media.matches;
      setReducedMotion(media.matches);
    };
    update();
    // Modern MediaQueryList exposes addEventListener; fall back to the legacy
    // addListener/removeListener where it is missing (older Safari) so the
    // live retires still subscribe and unsubscribe cleanly.
    if (typeof media.addEventListener === "function") {
      media.addEventListener("change", update);
      return () => media.removeEventListener("change", update);
    }
    media.addListener(update);
    return () => media.removeListener(update);
  }, []);

  useEffect(() => {
    return () => {
      if (engineFrameRef.current !== null) window.cancelAnimationFrame(engineFrameRef.current);
      tourTimeoutsRef.current.forEach((timeout) => window.clearTimeout(timeout));
    };
  }, []);

  useEffect(() => {
    if (!ambientActive) return;
    let frame = 0;
    const animate = (timestamp: number) => {
      ambientPhaseRef.current = timestamp / 7000;
      frame = window.requestAnimationFrame(animate);
    };
    frame = window.requestAnimationFrame(animate);
    return () => window.cancelAnimationFrame(frame);
  }, [ambientActive]);

  useEffect(() => {
    const media = window.matchMedia?.("(prefers-color-scheme: dark)");
    const update = () => setColorVersion((value) => value + 1);
    media?.addEventListener?.("change", update);
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class", "style"] });
    return () => {
      media?.removeEventListener?.("change", update);
      observer.disconnect();
    };
  }, []);

  const canvasColors = useMemo(() => {
    void colorVersion;
    return {
      node: (kind: string) => tokenColorToCanvasColor(colorForNode(kind)),
      // Per-entity hue (the 9-colour avatar palette) so the 3D network reads as
      // a colourful crowd rather than a sea of one colour — and matches the same
      // entity's puck in the 2D graph and the directory cards.
      avatar: (seed: string) => tokenColorToCanvasColor(avatarColor(seed)),
      edge: (channel: string, confidence: number) => tokenColorToCanvasColor(`oklch(var(--${channel}) / ${confidence})`)
    };
  }, [colorVersion]);

  // react-force-graph MUTATES graphData in place: it rewrites each link's
  // string source/target into the actual node OBJECT and stamps x/y/z onto
  // nodes. Reusing those already-mutated React-Query-cached objects on a later
  // mount feeds the layout links whose source/target are stale node objects,
  // the force layout fails to build, its `layout` stays undefined, and the
  // animation loop crashes with "reading 'tick'" → blank 3D. The working
  // sibling app (customer-ops) sidesteps this by handing the graph FRESH copies
  // every render. Do the same: deep-copy nodes, rebuild links with plain string
  // ids, and drop any dangling link (endpoint not in nodes).
  const data = useMemo(() => {
    const g = graph ?? { nodes: [], links: [] };
    const ids = new Set((g.nodes ?? []).map((n) => n.id));
    const links = (g.links ?? [])
      .map((l) => {
        const s = typeof l.source === "object" ? (l.source as GraphNode).id : (l.source as string);
        const t = typeof l.target === "object" ? (l.target as GraphNode).id : (l.target as string);
        return { ...l, source: s, target: t };
      })
      .filter((l) => ids.has(l.source) && ids.has(l.target))
      // Hide relationship types the user toggled off in the controls.
      .filter((l) => !(hiddenEdgeTypes && hiddenEdgeTypes.has(l.type)));
    const seedPositions = seedCommunityPositions(
      (g.nodes ?? []) as CommunityLayoutNode[],
      size.width,
      size.height
    );
    return {
      nodes: (g.nodes ?? []).map((node) => {
        const seeded = seedPositions.get(node.id);
        return seeded ? { ...node, x: seeded.x, y: seeded.y } : { ...node };
      }),
      links
    };
  }, [graph, hiddenEdgeTypes, size.height, size.width]);

  const communityTargets = useMemo(
    () =>
      getCommunityLayoutTargets(
        data.nodes
          .map((node) => communityOf(node))
          .filter((cluster): cluster is string => Boolean(cluster)),
        size.width,
        size.height
      ),
    [data.nodes, size.height, size.width]
  );
  const hasCommunityLayout = communityTargets.size > 1;
  const nodeById = useMemo(() => new Map(data.nodes.map((node) => [node.id, node])), [data.nodes]);
  const linkIsCrossCommunity = useCallback(
    (link: GraphLink) => {
      const source = nodeById.get(resolveNodeId(link.source as string | GraphNode | undefined) ?? "");
      const target = nodeById.get(resolveNodeId(link.target as string | GraphNode | undefined) ?? "");
      const sourceCluster = communityOf(source);
      const targetCluster = communityOf(target);
      return Boolean(sourceCluster && targetCluster && sourceCluster !== targetCluster);
    },
    [nodeById]
  );

  const communityHubIds = useMemo(
    () => getCommunityHubIds(data.nodes as CommunityLayoutNode[], 2),
    [data.nodes]
  );
  const communityOrganizationHubIds = useMemo(
    () => getCommunityOrganizationHubIds(data.nodes as CommunityLayoutNode[], 1),
    [data.nodes]
  );
  const restingLabelIds = useMemo(
    () => new Set([...communityHubIds, ...communityOrganizationHubIds]),
    [communityHubIds, communityOrganizationHubIds]
  );

  const configureCommunityForces = useCallback(
    (instance: ForceApi | undefined) => {
      if (!instance || typeof instance.d3Force !== "function") return;
      const api = instance;
      if (!hasCommunityLayout) {
        api.d3Force("community-x", null);
        api.d3Force("community-y", null);
        api.d3Force("community-collision", null);
        return;
      }

      const linkForce = api.d3Force("link") as LinkForceApi | undefined;
      linkForce?.distance?.((link) => linkIsCrossCommunity(link) ? forceConfig.crossCommunityLinkDistance : forceConfig.linkDistance);
      const chargeForce = api.d3Force("charge") as ChargeForceApi | undefined;
      chargeForce?.strength?.(forceConfig.chargeStrength);
      const centerForce = api.d3Force("center") as CenterForceApi | undefined;
      centerForce?.x?.(size.width / 2);
      centerForce?.y?.(size.height / 2);
      centerForce?.strength?.(forceConfig.centerStrength);

      const targetForNode = (node: ForceNode) =>
        communityTargets.get(node.cluster ?? "") ?? { x: size.width / 2, y: size.height / 2 };
      api.d3Force(
        "community-x",
        communityForceX((node) => targetForNode(node).x, forceConfig.communityStrength)
      );
      api.d3Force(
        "community-y",
        communityForceY((node) => targetForNode(node).y, forceConfig.communityStrength)
      );
      api.d3Force(
        "community-collision",
        communityForceCollide(
          (node) => forceConfig.collisionRadius + Math.sqrt(node.val ?? 4) * 0.55,
          0.8
        )
      );
      api.d3ReheatSimulation();
    },
    [communityTargets, hasCommunityLayout, linkIsCrossCommunity, size.height, size.width]
  );

  useEffect(() => {
    const instance = (effectiveMode === "2d" ? graph2dRef.current : graphRef.current) as unknown as ForceApi | undefined;
    configureCommunityForces(instance);
  }, [configureCommunityForces, data, effectiveMode]);

  // Camera framing: auto-fit the whole graph as the force layout settles, but
  // ONLY until the user takes the camera (a wheel-zoom, drag, or pan). The
  // moment they do, we stop re-framing — so a manual zoom is never yanked back
  // out ("keeps zooming out after I zoom in"). A genuinely new graph (new
  // focused person / new node count) re-enables auto-fit. Before, a 1.5s timer
  // AND every onEngineStop re-fit on every react-query refetch + engine
  // re-settle, fighting the user; a later one-shot variant fit too EARLY (while
  // the layout was still clustered near origin) and then never re-framed.
  const fitGraph = useCallback((ms = 700, pad = 40) => {
    // Under reduce, the fit still happens but without the animated tween.
    const duration = reducedMotionRef.current ? 0 : ms;
    // Only one renderer is mounted at a time, so the other ref is undefined and
    // its `?.` call is a no-op — calling both keeps each call typed to its own
    // ForceGraph methods (a union call can fail to typecheck).
    try {
      graphRef.current?.zoomToFit(duration, pad);
      graph2dRef.current?.zoomToFit(duration, pad);
    } catch {
      /* ref not ready yet — onEngineStop / the settle timer will catch it */
    }
  }, []);

  const runCommunityTour = useCallback(() => {
    if (communityTargets.size < 2) return;
    tourTimeoutsRef.current.forEach((timeout) => window.clearTimeout(timeout));
    tourTimeoutsRef.current = [];
    userTookCameraRef.current = true;
    const stops = [...communityTargets.entries()];
    const stopDuration = 2500;
    stops.forEach(([, point], index) => {
      const timeout = window.setTimeout(() => {
        const tween = reducedMotionRef.current ? 0 : 2100;
        if (effectiveMode === "2d") {
          graph2dRef.current?.centerAt(point.x, point.y, tween);
          graph2dRef.current?.zoom(1.42, tween);
          return;
        }
        const distance = Math.max(180, Math.min(size.width, size.height) * 0.38);
        graphRef.current?.cameraPosition(
          { x: point.x + distance * 0.56, y: point.y - distance * 0.3, z: distance },
          { x: point.x, y: point.y, z: 0 },
          tween
        );
      }, index * stopDuration);
      tourTimeoutsRef.current.push(timeout);
    });
    const returnTimeout = window.setTimeout(() => {
      fitGraph(1200, 40);
    }, stops.length * stopDuration);
    tourTimeoutsRef.current.push(returnTimeout);
  }, [communityTargets, effectiveMode, fitGraph, size.height, size.width]);

  const firstTourNonce = useRef(tourNonce);
  useEffect(() => {
    if (tourNonce === firstTourNonce.current) return;
    firstTourNonce.current = tourNonce;
    runCommunityTour();
  }, [runCommunityTour, tourNonce]);

  const focusOnNode = useCallback(
    (nodeId: string) => {
      const node = data.nodes.find((candidate) => candidate.id === nodeId) as LayoutGraphNode | undefined;
      if (!node || node.x == null || node.y == null) return;
      const tween = reducedMotionRef.current ? 0 : 720;
      if (effectiveMode === "2d") {
        graph2dRef.current?.centerAt(node.x, node.y, tween);
        graph2dRef.current?.zoom(2.15, tween);
        return;
      }
      const z = node.z ?? 0;
      const distance = Math.max(95, Math.sqrt(node.val ?? 8) * 18);
      graphRef.current?.cameraPosition(
        { x: node.x + distance * 0.52, y: node.y + distance * 0.36, z: z + distance },
        { x: node.x, y: node.y, z },
        reducedMotionRef.current ? 0 : 900
      );
    },
    [data.nodes, effectiveMode]
  );

  useEffect(() => {
    if (focusNodeId) focusOnNode(focusNodeId);
  }, [focusNodeId, focusOnNode]);
  const userTookCameraRef = useRef(false);

  const fitKey = `${effectiveMode}:${rootPersonId ?? "overview"}:${data.nodes.length}`;
  const lastFitKeyRef = useRef<string | null>(null);
  useEffect(() => {
    if (lastFitKeyRef.current === fitKey) return;
    lastFitKeyRef.current = fitKey;
    userTookCameraRef.current = false; // a new graph frames itself again
  }, [fitKey]);
  // Re-frame as the layout settles, unless the user already grabbed the camera.
  const autoFit = useCallback((ms = 600) => {
    if (userTookCameraRef.current) return;
    fitGraph(ms);
  }, [fitGraph]);
  // Size changes update the renderer first, then fit the measured viewport.
  // Do not reset userTookCameraRef: resizing must preserve a deliberate camera.
  useEffect(() => {
    autoFit(300);
  }, [size.width, size.height, autoFit]);
  // The moment the user wheels/drags on the canvas, hand them the camera so we
  // stop re-framing. Bound in the CAPTURE phase so the WebGL canvas can't
  // swallow the event first; re-bound whenever the canvas (re)mounts or the
  // render mode flips. (autoRotate is programmatic and fires neither event.)
  useEffect(() => {
    const el = wrapElement;
    if (!el) return;
    const mark = () => {
      userTookCameraRef.current = true;
    };
    const opts = { capture: true, passive: true } as const;
    el.addEventListener("wheel", mark, opts);
    el.addEventListener("pointerdown", mark, opts);
    return () => {
      el.removeEventListener("wheel", mark, opts);
      el.removeEventListener("pointerdown", mark, opts);
    };
  }, [wrapElement, effectiveMode, FG3D, data.nodes.length]);
  // Track the expanding force layout to a framed view across the settle window
  // (warmup 80 + cooldown 120 ticks ≈ a couple seconds). onEngineStop alone can
  // fire while a large graph is still mid-expansion — it then frames too tight
  // and never re-frames — so poll a few times. Each autoFit no-ops the instant
  // the user grabs the camera, and the poll self-clears then too.
  useEffect(() => {
    if (!graph || data.nodes.length === 0) return;
    let elapsed = 0;
    const step = 500;
    const id = setInterval(() => {
      elapsed += step;
      autoFit(300);
      if (elapsed >= 6000 || userTookCameraRef.current) clearInterval(id);
    }, step);
    return () => clearInterval(id);
  }, [fitKey, graph, data.nodes.length, autoFit]);
  // Manual "Recenter" from the controls — always re-fits, even after the user
  // has taken the camera over (they explicitly asked for it).
  const firstFitNonce = useRef(fitNonce);
  useEffect(() => {
    if (fitNonce === firstFitNonce.current) return;
    fitGraph(700, 40);
  }, [fitNonce, fitGraph]);
  const incidentNodeIds = useMemo(() => {
    const selected = selectedNodeId ? [selectedNodeId] : [];
    const hovered = hoveredNodeId && hoveredNodeId !== selectedNodeId ? [hoveredNodeId] : [];
    const root = rootPersonId && rootPersonId !== selectedNodeId && rootPersonId !== hoveredNodeId ? [rootPersonId] : [];
    const linked = new Set<string>([...selected, ...hovered, ...root].filter(Boolean));
    const focusIds = [...linked];
    for (const link of data.links) {
      const source = resolveNodeId(link.source as string | GraphNode | undefined);
      const target = resolveNodeId(link.target as string | GraphNode | undefined);
      if (!source || !target) continue;
      if (linked.has(source)) linked.add(target);
      if (linked.has(target)) linked.add(source);
    }
    return focusIds.concat([...linked].filter((id) => !focusIds.includes(id)));
  }, [data.links, hoveredNodeId, rootPersonId, selectedNodeId]);

  const hasInteractionFocus = Boolean(selectedNodeId || hoveredNodeId);
  const labelPriority = useCallback(
    (node: GraphNode) => {
      if (node.id === selectedNodeId) return 0;
      if (node.id === hoveredNodeId) return 1;
      if (rootPersonId && node.id === rootPersonId) return 2;
      if (communityHubIds.has(node.id)) return 3;
      if (isOrganizationKind(node.kind)) return 4;
      if (incidentNodeIds.includes(node.id)) return 5;
      return 10;
    },
    [communityHubIds, hoveredNodeId, incidentNodeIds, rootPersonId, selectedNodeId]
  );

  const labelNodes = useMemo(() => {
    if (hasInteractionFocus) return data.nodes;
    return data.nodes.filter((node) => restingLabelIds.has(node.id));
  }, [data.nodes, hasInteractionFocus, restingLabelIds]);

  const projectedLabels = useMemo<ScreenLabel[]>(() => {
    const instance = graphRef.current;
    if (!instance) return [];
    void engineTick;
    const projected = labelNodes
      .map((node) => {
        const layoutNode = node as LayoutGraphNode;
        if (layoutNode.x == null || layoutNode.y == null || layoutNode.z == null) return null;
        const projected = instance.graph2ScreenCoords(layoutNode.x, layoutNode.y, layoutNode.z);
        if (
          !Number.isFinite(projected.x) ||
          !Number.isFinite(projected.y) ||
          projected.x < -120 ||
          projected.x > size.width + 120 ||
          projected.y < -120 ||
          projected.y > size.height + 120
        ) {
          return null;
        }
        const organization = isOrganizationKind(node.kind);
        const hubOffset = communityHubIds.has(node.id) ? 16 : 0;
        return {
          id: node.id,
          name: node.name,
          kind: node.kind,
          x: projected.x,
          y: projected.y,
          width: Math.min(180, (organization ? 7.2 : 5.9) * node.name.length + 18),
          height: organization ? 22 : 18,
          radius: (organization ? 10 : Math.max(7, avatarNodeRadius(node) * 0.9)) + hubOffset,
          priority: labelPriority(node),
          highlight: node.id === selectedNodeId || node.id === hoveredNodeId,
          primary: node.id === selectedNodeId
        };
      })
      .filter(Boolean) as LabelPlacementCandidate[];
    const obstacles = projected
      .map((candidate) => ({ id: candidate.id, x: candidate.x, y: candidate.y, radius: candidate.radius ?? 8 }));
    return placeLabels(projected, {
      maxLabels: LABEL_CEILING,
      gap: 7,
      obstacles,
      viewport: { width: size.width, height: size.height }
    }).map((label) => ({
      ...label,
      highlight: label.id === selectedNodeId || label.id === hoveredNodeId,
      primary: label.id === selectedNodeId
    }));
  }, [communityHubIds, engineTick, hoveredNodeId, labelNodes, labelPriority, selectedNodeId, size.height, size.width]);

  const highlightedNodeSet = useMemo(() => {
    const set = new Set<string>();
    if (selectedNodeId) set.add(selectedNodeId);
    if (hoveredNodeId) set.add(hoveredNodeId);
    if (rootPersonId) set.add(rootPersonId);
    for (const id of incidentNodeIds) set.add(id);
    return set;
  }, [incidentNodeIds, hoveredNodeId, rootPersonId, selectedNodeId]);
  const linkIsFocused = useCallback(
    (link: GraphLink) => {
      const source = resolveNodeId(link.source as string | GraphNode | undefined);
      const target = resolveNodeId(link.target as string | GraphNode | undefined);
      return source === selectedNodeId || target === selectedNodeId || source === hoveredNodeId || target === hoveredNodeId;
    },
    [hoveredNodeId, selectedNodeId]
  );

  const edgeColor = useCallback(
    (link: GraphLink) => {
      // Relationship hue still carries meaning, but the overview is a quiet
      // field of filaments: intra-community links are just above 0.12 alpha,
      // bridges are fainter, and focus temporarily brings a trail forward.
      const confidence = Math.max(0.28, Math.min(0.9, (link.strength ?? 0.6) * 0.78));
      const baseColor = link.color?.startsWith("#")
        ? link.color
        : canvasColors.edge(edgeChannel(link.type), confidence);
      const focused = !hasInteractionFocus || linkIsFocused(link);
      const crossCommunity = linkIsCrossCommunity(link);
      const alpha = focused ? (crossCommunity ? 0.07 : 0.14) : 0.022;
      return colorWithAlpha(baseColor, alpha);
    },
    [canvasColors, hasInteractionFocus, linkIsCrossCommunity, linkIsFocused]
  );

  const edgeWidth = useCallback(
    (link: GraphLink) => {
      const focused = !hasInteractionFocus || linkIsFocused(link);
      const crossCommunity = linkIsCrossCommunity(link);
      if (!focused) return 0.45;
      if (isProposeOnlyRelationship(link.type)) return crossCommunity ? 0.75 : 1.05;
      return crossCommunity ? 0.55 : 0.82;
    },
    [hasInteractionFocus, linkIsCrossCommunity, linkIsFocused]
  );

  const edgeParticles = useCallback(
    (link: GraphLink) => {
      // Flow particles are continuous animation: fully retired under
      // prefers-reduced-motion (selected edges included), restored live when
      // the setting flips back.
      if (reducedMotion) return 0;
      const source = resolveNodeId(link.source as string | GraphNode | undefined);
      const target = resolveNodeId(link.target as string | GraphNode | undefined);
      const active = source === selectedNodeId || target === selectedNodeId || source === hoveredNodeId || target === hoveredNodeId;
      if (active) return isProposeOnlyRelationship(link.type) ? 2 : 1;
      return linkIsCrossCommunity(link) && stableLinkHash(link) % 11 === 0 ? 1 : 0;
    },
    [hoveredNodeId, linkIsCrossCommunity, reducedMotion, selectedNodeId]
  );

  const edgeParticleColor = useCallback((link: GraphLink) => edgeColor(link), [edgeColor]);

  // Canvas-ready ring colours for the avatar pucks, recomputed on theme change.
  // Resting nodes get a soft border; focused (selected/hovered/incident) nodes
  // get a brand-tinted ring.
  const avatarRing = useMemo(() => {
    void colorVersion;
    return {
      rest: tokenColorToCanvasColor("oklch(var(--border) / 0.7)", "rgba(255,255,255,0.18)"),
      active: tokenColorToCanvasColor("oklch(var(--co-brand-300))", "#c9a9ff")
    };
  }, [colorVersion]);

  const visible2dLabelPlacements = useCallback(
    (globalScale: number, ctx: CanvasRenderingContext2D) => {
      const key = `${globalScale.toFixed(2)}:${selectedNodeId ?? ""}:${hoveredNodeId ?? ""}:${data.nodes.length}:${engineTickRef.current}`;
      if (labelPlacementCacheRef.current.key === key) return labelPlacementCacheRef.current.placements;
      if (globalScale < 0.45) {
        labelPlacementCacheRef.current = { key, placements: new Map() };
        return labelPlacementCacheRef.current.placements;
      }
      const revealAll = globalScale >= 1.18 || hasInteractionFocus;
      const candidateNodes = revealAll ? data.nodes : labelNodes;
      const candidates = candidateNodes
        .map((node) => {
          const layoutNode = node as LayoutGraphNode;
          if (layoutNode.x == null || layoutNode.y == null) return null;
          const organization = isOrganizationKind(node.kind);
          const hubOffset = communityHubIds.has(node.id) && !hasInteractionFocus
            ? 24 / Math.max(globalScale, 0.25)
            : 0;
          const fontSize = organization ? 12 / globalScale : 10 / globalScale;
          ctx.font = `${organization ? 650 : 500} ${fontSize}px Inter, ui-sans-serif, system-ui, sans-serif`;
          return {
            id: node.id,
            name: node.name,
            kind: node.kind,
            x: layoutNode.x,
            y: layoutNode.y,
            width: Math.min(190 / globalScale, ctx.measureText(node.name).width + 14 / globalScale),
            height: (organization ? 20 : 17) / globalScale,
            radius: avatarNodeRadius(node) + hubOffset,
            priority: labelPriority(node)
          } satisfies LabelPlacementCandidate;
        })
        .filter((candidate) => candidate !== null) as LabelPlacementCandidate[];
      const obstacles = data.nodes
        .map((node) => {
          const layoutNode = node as LayoutGraphNode;
          return layoutNode.x == null || layoutNode.y == null
            ? null
            : { id: node.id, x: layoutNode.x, y: layoutNode.y, radius: avatarNodeRadius(node) };
        })
        .filter((obstacle): obstacle is { id: string; x: number; y: number; radius: number } => obstacle !== null);
      const placements = new Map(
        placeLabels(candidates, {
          maxLabels: revealAll ? 42 : 36,
          gap: 7 / globalScale,
          obstacles
        }).map((placement) => [placement.id, placement])
      );
      labelPlacementCacheRef.current = { key, placements };
      return placements;
    },
    [communityHubIds, data.nodes, hasInteractionFocus, hoveredNodeId, labelNodes, labelPriority, selectedNodeId]
  );

  const drawCommunityTags2d = useCallback((ctx: CanvasRenderingContext2D, globalScale: number) => {
    if (globalScale < 0.42 || communityTargets.size === 0) return;
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    const fontSize = Math.max(8, Math.min(10, 10 / globalScale));
    const height = 18 / globalScale;
    const offset = 58;
    for (const [community, point] of communityTargets) {
      const label = community.toUpperCase();
      ctx.font = `650 ${fontSize}px Inter, ui-sans-serif, system-ui, sans-serif`;
      const width = ctx.measureText(label).width + 16 / globalScale;
      const top = point.y - offset - height / 2;
      canvasRoundRect(ctx, point.x - width / 2, top, width, height, 5 / globalScale);
      ctx.fillStyle = "rgba(14, 20, 29, 0.58)";
      ctx.fill();
      ctx.strokeStyle = colorWithAlpha(colorForCluster(community), 0.3);
      ctx.lineWidth = 0.8 / globalScale;
      ctx.stroke();
      ctx.fillStyle = "rgba(214, 224, 236, 0.66)";
      ctx.fillText(label, point.x, top + height / 2 + 0.5 / globalScale);
    }
    ctx.restore();
  }, [communityTargets]);

  const projectedCommunityTags = useMemo<ScreenCommunityTag[]>(() => {
    const instance = graphRef.current;
    if (!instance) return [];
    void engineTick;
    return [...communityTargets.entries()]
      .map(([community, point]) => {
        const projected = instance.graph2ScreenCoords(point.x, point.y - 58, 0);
        const width = Math.min(180, community.length * 7 + 22);
        const height = 20;
        return {
          id: `community-tag-${community}`,
          name: community,
          left: projected.x - width / 2,
          top: projected.y - height / 2,
          width,
          height,
          color: colorForCluster(community)
        };
      })
      .filter(
        (tag) =>
          Number.isFinite(tag.left) &&
          Number.isFinite(tag.top) &&
          tag.left > -120 &&
          tag.left < size.width + 120 &&
          tag.top > -120 &&
          tag.top < size.height + 120
      );
  }, [communityTargets, engineTick, size.height, size.width]);

  // People = circular initials pucks, orgs = rounded-square tiles, coloured by
  // the same deterministic hue as the directory cards. 2D paints into the canvas
  // with zoom LOD; 3D bakes a billboard sprite. Pointer-area paint keeps hit-
  // testing aligned to the custom puck shape.
  const nodeCanvasObject = useCallback(
    (node: GraphNode, ctx: CanvasRenderingContext2D, globalScale: number) => {
      const placement = visible2dLabelPlacements(globalScale, ctx).get(node.id);
      drawAvatarNode2d(node, ctx, globalScale, {
        highlighted: highlightedNodeSet.has(node.id),
        dimmed: hasInteractionFocus && !highlightedNodeSet.has(node.id),
        showLabel: Boolean(placement),
        labelPlacement: placement,
        ambientPhase: ambientActive ? ambientPhaseRef.current : undefined,
        ambientHub: communityHubIds.has(node.id),
        ringColor: avatarRing.rest,
        ringColorActive: avatarRing.active
      });
    },
    [ambientActive, avatarRing, communityHubIds, hasInteractionFocus, highlightedNodeSet, visible2dLabelPlacements]
  );
  const nodePointerAreaPaint = useCallback(
    (node: GraphNode, color: string, ctx: CanvasRenderingContext2D) => paintAvatarPointerArea2d(node, color, ctx),
    []
  );
  const nodeOpacityAccessor = useCallback(
    (node: GraphNode) => (hasInteractionFocus && !highlightedNodeSet.has(node.id) ? 0.12 : 0.92),
    [hasInteractionFocus, highlightedNodeSet]
  );
  // Lightweight geometry keeps the 3D visual grammar legible without remote
  // textures: people are spheres, organisations are beveled tiles, and topics
  // are diamonds. The renderer still owns positioning and hit-testing.
  const nodeThreeObjectCacheRef = useRef(new Map<string, import("three").Object3D>());
  const nodeThreeObjectAccessor = useCallback(
    (node: GraphNode) => {
      if (!threeModule) return undefined;
      const cached = nodeThreeObjectCacheRef.current.get(node.id);
      if (cached) {
        const material = (cached as import("three").Mesh).material as import("three").Material & { opacity?: number };
        if (typeof material.opacity === "number") material.opacity = nodeOpacityAccessor(node);
        return cached;
      }
      const normalizedKind = node.kind.toLowerCase();
      const size = Math.max(3.8, Math.min(12, 2.6 + Math.sqrt(node.val ?? 4) * 0.95));
      const color = node.color && /^(#|rgb\(|hsl\()/i.test(node.color) ? node.color : canvasColors.avatar(node.name || node.id);
      const material = new threeModule.MeshBasicMaterial({
        color,
        transparent: true,
        opacity: nodeOpacityAccessor(node)
      });
      let geometry: import("three").BufferGeometry;
      if (normalizedKind === "topic" || normalizedKind === "tag") {
        geometry = new threeModule.OctahedronGeometry(size * 1.15, 0);
      } else if (normalizedKind === "organization" || normalizedKind === "org" || normalizedKind === "company") {
        const shape = new threeModule.Shape();
        const width = size * 1.4;
        const height = size * 1.4;
        const radius = size * 0.28;
        shape.moveTo(-width / 2 + radius, -height / 2);
        shape.lineTo(width / 2 - radius, -height / 2);
        shape.quadraticCurveTo(width / 2, -height / 2, width / 2, -height / 2 + radius);
        shape.lineTo(width / 2, height / 2 - radius);
        shape.quadraticCurveTo(width / 2, height / 2, width / 2 - radius, height / 2);
        shape.lineTo(-width / 2 + radius, height / 2);
        shape.quadraticCurveTo(-width / 2, height / 2, -width / 2, height / 2 - radius);
        shape.lineTo(-width / 2, -height / 2 + radius);
        shape.quadraticCurveTo(-width / 2, -height / 2, -width / 2 + radius, -height / 2);
        geometry = new threeModule.ExtrudeGeometry(shape, { depth: size * 0.5, bevelEnabled: true, bevelSegments: 1, bevelSize: size * 0.05, bevelThickness: size * 0.05 });
        geometry.center();
      } else {
        geometry = new threeModule.SphereGeometry(size, 12, 8);
      }
      const mesh = new threeModule.Mesh(geometry, material);
      nodeThreeObjectCacheRef.current.set(node.id, mesh);
      return mesh;
    },
    [canvasColors, nodeOpacityAccessor, threeModule]
  );

  // Stable accessor identities: react-force-graph re-applies any prop whose
  // reference changes, and onEngineTick re-renders every simulation tick, so
  // inline accessors would be re-applied to the graph every frame during layout.
  const nodeColorAccessor = useCallback(
    (node: GraphNode) =>
      node.color && /^(#|rgb\(|hsl\()/i.test(node.color) ? node.color : canvasColors.avatar(node.name || node.id),
    [canvasColors]
  );
  const nodeValAccessor = useCallback(
    (node: GraphNode) => {
      const highlighted = highlightedNodeSet.has(node.id);
      return (node.val ?? 4) * (highlighted ? 1.6 : 1);
    },
    [highlightedNodeSet]
  );
  const nodeLabelAccessor = useCallback((node: GraphNode) => nodeTooltip(node), []);
  const linkColorAccessor = useCallback((link: GraphLink) => edgeColor(link), [edgeColor]);
  const linkVisibilityAccessor = useCallback((link: GraphLink) => hasFiniteLinkPositions(link), []);
  const linkWidthAccessor = useCallback((link: GraphLink) => edgeWidth(link), [edgeWidth]);
  const linkCurvatureAccessor = useCallback((link: GraphLink) => (isProposeOnlyRelationship(link.type) ? 0.12 : 0.04), []);
  const linkArrowLengthAccessor = useCallback((link: GraphLink) => (isProposeOnlyRelationship(link.type) ? 4 : 0), []);
  const linkArrowColorAccessor = useCallback((link: GraphLink) => edgeColor(link), [edgeColor]);
  const linkOpacityAccessor = useCallback(
    (link: GraphLink) => {
      if (hasInteractionFocus && !linkIsFocused(link)) return 0.02;
      return linkIsCrossCommunity(link) ? 0.07 : 0.14;
    },
    [hasInteractionFocus, linkIsCrossCommunity, linkIsFocused]
  );
  const linkParticlesAccessor = useCallback((link: GraphLink) => edgeParticles(link), [edgeParticles]);
  const linkParticleWidthAccessor = useCallback((link: GraphLink) => (isProposeOnlyRelationship(link.type) ? 1.5 : 1), []);
  const linkParticleColorAccessor = useCallback((link: GraphLink) => edgeParticleColor(link), [edgeParticleColor]);
  const linkLabelAccessor = useCallback((link: GraphLink) => linkLabel(link), []);
  const handleNodeClick = useCallback((node: GraphNode) => {
    focusOnNode(node.id);
    onNodeClick(node);
  }, [focusOnNode, onNodeClick]);
  const handleNodeHover = useCallback((node: GraphNode | null) => setHoveredNodeId(node ? node.id : null), []);
  const handleBackgroundClick = useCallback(() => {
    setHoveredNodeId(null);
    onBackgroundClick?.();
  }, [onBackgroundClick]);
  const handleEngineTick = useCallback(() => {
    engineTickRef.current += 1;
    if (engineFrameRef.current !== null) return;
    engineFrameRef.current = window.requestAnimationFrame(() => {
      engineFrameRef.current = null;
      setEngineTick((value) => value + 1);
    });
  }, []);
  // Frame the whole graph as the simulation settles (see autoFit above) — a
  // large root-less overview would otherwise lay out off-camera; ego graphs are
  // tiny + centered so they always showed. autoFit no-ops once the user has
  // grabbed the camera, so this never fights a manual zoom.
  const handleEngineStop = useCallback(() => autoFit(), [autoFit]);
  const handleEngineStop2d = useCallback(() => autoFit(), [autoFit]);

  // Kept as a small compatibility path for the authenticated SVG fallback;
  // ForceGraph2D is the active renderer for both surfaces.
  const labels = labelNodes;
  const svgNodes = useMemo<SvgLayoutNode[]>(() => {
    if (!graph || data.nodes.length === 0) return [];
    const compact = size.width < 640;
    const centerX = size.width / 2;
    const centerY = compact ? size.height * 0.58 : size.height / 2;
    const radius = Math.max(compact ? 68 : 120, Math.min(size.width, size.height) * (compact ? 0.2 : 0.32));

    // Overview (no focused person): cluster people by their organization so the
    // graph reads as employer groups laid out in a grid, instead of one giant
    // ring/hairball. Ego views (a focused person) keep the centre+ring below.
    if (!rootPersonId && data.nodes.length > 24) {
      const byId = new Map<string, GraphNode>(data.nodes.map((node) => [node.id, node]));
      const isOrg = (node: GraphNode) => node.kind === "Organization";
      const orgOfPerson = new Map<string, string>();
      for (const link of data.links) {
        const a = resolveNodeId(link.source as string | GraphNode);
        const b = resolveNodeId(link.target as string | GraphNode);
        if (!a || !b) continue;
        const na = byId.get(a);
        const nb = byId.get(b);
        if (na && nb && isOrg(nb) && !isOrg(na)) orgOfPerson.set(a, b);
        else if (na && nb && isOrg(na) && !isOrg(nb)) orgOfPerson.set(b, a);
      }
      type Cluster = { org: GraphNode | undefined; people: GraphNode[] };
      const clusters = new Map<string, Cluster>();
      const loose: GraphNode[] = [];
      for (const node of data.nodes) {
        if (isOrg(node)) {
          const cluster = clusters.get(node.id) ?? { org: undefined, people: [] };
          cluster.org = node;
          clusters.set(node.id, cluster);
        } else {
          const orgId = orgOfPerson.get(node.id);
          if (orgId) {
            const cluster = clusters.get(orgId) ?? { org: byId.get(orgId), people: [] };
            cluster.people.push(node);
            clusters.set(orgId, cluster);
          } else {
            loose.push(node);
          }
        }
      }
      const clusterList = [...clusters.values()]
        .filter((cluster) => cluster.org || cluster.people.length > 0)
        .sort((a, b) => b.people.length - a.people.length);
      const count = clusterList.length || 1;
      const cols = Math.max(1, Math.round(Math.sqrt(count * (size.width / Math.max(1, size.height)))));
      const rows = Math.max(1, Math.ceil(count / cols));
      const cellW = size.width / cols;
      const cellH = size.height / (rows + (loose.length ? 0.6 : 0));
      const out: SvgLayoutNode[] = [];
      clusterList.forEach((cluster, index) => {
        const cx = ((index % cols) + 0.5) * cellW;
        const cy = (Math.floor(index / cols) + 0.5) * cellH;
        if (cluster.org) out.push({ ...cluster.org, sx: cx, sy: cy });
        const baseR = Math.max(16, Math.min(cellW, cellH) * 0.3);
        const perRing = 8;
        cluster.people.forEach((person, j) => {
          const ringR = baseR + Math.floor(j / perRing) * 15;
          const angle = ((j % perRing) / perRing) * Math.PI * 2 - Math.PI / 2;
          out.push({ ...person, sx: cx + Math.cos(angle) * ringR, sy: cy + Math.sin(angle) * ringR });
        });
      });
      if (loose.length) {
        const ly = size.height - cellH * 0.3;
        loose.forEach((person, j) => {
          out.push({ ...person, sx: ((j + 0.5) / loose.length) * size.width, sy: ly });
        });
      }
      return out;
    }

    const sorted = [...data.nodes].sort((a, b) => nodePriority(a, selectedNodeId, hoveredNodeId, rootPersonId) - nodePriority(b, selectedNodeId, hoveredNodeId, rootPersonId));
    const rootIndex = sorted.findIndex((node) => node.id === rootPersonId);
    if (rootIndex > 0) {
      const [root] = sorted.splice(rootIndex, 1);
      sorted.unshift(root);
    }
    return sorted.map((node, index) => {
      if (index === 0) return { ...node, sx: centerX, sy: centerY };
      const angle = ((index - 1) / Math.max(1, sorted.length - 1)) * Math.PI * 2 - Math.PI / 2;
      const confidenceOffset = ((node.val ?? 4) % 3) * 18;
      return {
        ...node,
        sx: centerX + Math.cos(angle) * (radius + confidenceOffset),
        sy: centerY + Math.sin(angle) * (radius + confidenceOffset)
      };
    });
  }, [data.nodes, data.links, graph, hoveredNodeId, rootPersonId, selectedNodeId, size.height, size.width]);

  const svgNodeMap = useMemo(() => new Map(svgNodes.map((node) => [node.id, node])), [svgNodes]);

  const visibleSvgLabels = useMemo(() => {
    const allowed = new Set(labels.map((label) => label.id));
    return svgNodes.filter((node) => allowed.has(node.id)).slice(0, LABEL_CEILING);
  }, [labels, svgNodes]);
  // Retained from the prior SVG fallback; ForceGraph2D is the active 2D
  // renderer now. TODO: remove the svgNodes/svgNodeMap/visibleSvgLabels chain.
  void svgNodeMap;
  void visibleSvgLabels;

  const graphBody = loading ? (
    <div className="flex h-full min-h-[520px] w-full items-center justify-center">
      <div className="space-y-3 rounded-lg border border-border bg-card/85 px-6 py-5 shadow-[var(--shadow-2)] backdrop-blur-xl">
        <div className="flex items-center gap-3 text-sm text-muted-foreground">
          <Spinner size="sm" label="Loading graph" />
          <span>Projecting the ego network</span>
        </div>
        <Skeleton className="h-40 w-[min(26rem,80vw)]" />
      </div>
    </div>
  ) : !graph || data.nodes.length === 0 ? (
    <div className="flex h-full min-h-[520px] w-full items-center justify-center px-4">
      <div className="max-w-md space-y-4 rounded-lg border border-border bg-card/80 p-6 text-left shadow-[var(--shadow-2)] backdrop-blur-xl">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-md border border-border bg-background text-muted-foreground">
            <Network className="h-5 w-5" />
          </div>
          <GraphEmptyState rootPersonId={rootPersonId} />
        </div>
      </div>
    </div>
  ) : effectiveMode === "2d" ? (
    <div ref={setWrapElement} className="relative h-full min-h-[520px] w-full overflow-hidden bg-background">
      <ForceGraph2D
        ref={graph2dRef}
        width={size.width}
        height={size.height}
        autoPauseRedraw={!ambientActive}
        graphData={data}
        backgroundColor="transparent"
        nodeId="id"
        nodeLabel={nodeLabelAccessor}
        nodeColor={nodeColorAccessor}
        nodeVal={nodeValAccessor}
        nodeRelSize={5}
        nodeCanvasObjectMode={() => "replace" as const}
        nodeCanvasObject={nodeCanvasObject}
        nodePointerAreaPaint={nodePointerAreaPaint}
        linkVisibility={linkVisibilityAccessor}
        linkColor={linkColorAccessor}
        linkWidth={linkWidthAccessor}
        linkCurvature={linkCurvatureAccessor}
        linkDirectionalArrowLength={linkArrowLengthAccessor}
        linkDirectionalArrowColor={linkArrowColorAccessor}
        linkDirectionalArrowRelPos={0.92}
        linkDirectionalParticles={linkParticlesAccessor}
        linkDirectionalParticleWidth={linkParticleWidthAccessor}
        linkDirectionalParticleColor={linkParticleColorAccessor}
        linkDirectionalParticleSpeed={0.0025}
        d3VelocityDecay={forceConfig.velocityDecay}
        d3AlphaDecay={forceConfig.alphaDecay}
        cooldownTicks={forceConfig.cooldownTicks}
        warmupTicks={forceConfig.warmupTicks}
        cooldownTime={forceConfig.cooldownTime}
        onEngineTick={handleEngineTick}
        onEngineStop={handleEngineStop2d}
        onRenderFramePost={drawCommunityTags2d}
        onNodeClick={handleNodeClick}
        onNodeHover={handleNodeHover}
        onBackgroundClick={handleBackgroundClick}
      />
      <div className="pointer-events-none absolute left-3 bottom-3 flex items-center gap-2 rounded-md border border-border bg-card/80 px-3 py-2 text-[11px] text-muted-foreground shadow-[var(--shadow-1)] backdrop-blur-xl">
        <Box className="h-3.5 w-3.5" />
        <span>
          <MonoNumeric tone="muted">{data.nodes.length}</MonoNumeric> contacts ·{" "}
          <MonoNumeric tone="muted">{data.links.length}</MonoNumeric> links
        </span>
      </div>
    </div>
  ) : (
    <div ref={setWrapElement} className="relative h-full min-h-[520px] w-full overflow-hidden bg-background">
      {FG3D ? (
      <FG3D
        ref={graphRef}
        width={size.width}
        height={size.height}
        graphData={data}
        backgroundColor="rgba(0,0,0,0)"
        nodeId="id"
        numDimensions={3}
        nodeLabel={nodeLabelAccessor}
        nodeColor={nodeColorAccessor}
        nodeVal={nodeValAccessor}
        nodeOpacity={nodeOpacityAccessor}
        nodeThreeObject={threeModule ? nodeThreeObjectAccessor : undefined}
        nodeRelSize={5}
        nodeResolution={16}
        linkVisibility={linkVisibilityAccessor}
        linkColor={linkColorAccessor}
        linkOpacity={linkOpacityAccessor}
        linkWidth={linkWidthAccessor}
        linkCurvature={linkCurvatureAccessor}
        linkDirectionalArrowLength={linkArrowLengthAccessor}
        linkDirectionalArrowColor={linkArrowColorAccessor}
        linkDirectionalArrowRelPos={0.92}
        linkDirectionalParticles={linkParticlesAccessor}
        linkDirectionalParticleSpeed={0.0025}
        linkDirectionalParticleWidth={linkParticleWidthAccessor}
        linkDirectionalParticleColor={linkParticleColorAccessor}
        d3VelocityDecay={forceConfig.velocityDecay}
        d3AlphaDecay={forceConfig.alphaDecay}
        cooldownTicks={forceConfig.cooldownTicks}
        warmupTicks={forceConfig.warmupTicks}
        cooldownTime={forceConfig.cooldownTime}
        linkLabel={linkLabelAccessor}
        showNavInfo={false}
        enableNavigationControls
        enablePointerInteraction
        onEngineTick={handleEngineTick}
        onEngineStop={handleEngineStop}
        onNodeClick={handleNodeClick}
        onNodeHover={handleNodeHover}
        onBackgroundClick={handleBackgroundClick}
        />
      ) : (
        <div className="flex h-full w-full items-center justify-center">
          <Spinner size="sm" label="Loading 3D graph…" />
        </div>
      )}
      <div className="pointer-events-none absolute inset-0">
        {projectedCommunityTags.map((tag) => (
          <div
            key={tag.id}
            className="absolute inline-flex items-center justify-center rounded-full border px-2 font-mono text-[9px] font-semibold uppercase tracking-[0.16em] text-muted-foreground/80"
            style={{
              left: tag.left,
              top: tag.top,
              width: tag.width,
              height: tag.height,
              borderColor: colorWithAlpha(tag.color, 0.3),
              backgroundColor: "rgba(14, 20, 29, 0.58)"
            }}
          >
            {tag.name}
          </div>
        ))}
        {projectedLabels.map((label) => (
          <div
            key={label.id}
            className={cn(
              "absolute inline-flex items-center gap-2 rounded-md border px-2 py-1 shadow-[var(--shadow-1)] backdrop-blur-xl",
              nodeKindClass(label.kind),
              label.highlight && "ring-1 ring-primary/25",
              label.primary && "z-20"
            )}
            style={{
              left: label.left,
              top: label.top,
              width: label.width,
              height: label.height,
              fontSize: isOrganizationKind(label.kind) ? 12 : 10,
              fontWeight: isOrganizationKind(label.kind) ? 650 : 500
            }}
          >
            <span className={cn("h-2 w-2 shrink-0 rounded-full", label.primary ? "bg-primary" : "bg-muted-foreground")} />
            <span className="min-w-0">
              <span className="block truncate text-[11px] font-medium leading-none text-foreground">{label.name}</span>
              <span className="block truncate font-mono text-[10px] leading-none text-muted-foreground">{label.kind}</span>
            </span>
          </div>
        ))}
      </div>
      <div className="pointer-events-none absolute left-3 bottom-3 flex items-center gap-2 rounded-md border border-border bg-card/80 px-3 py-2 text-[11px] text-muted-foreground shadow-[var(--shadow-1)] backdrop-blur-xl">
        <Box className="h-3.5 w-3.5" />
        <span>3D orbit active</span>
        <MonoNumeric tone="muted">{projectedLabels.length}</MonoNumeric>
        <span>labels</span>
      </div>
    </div>
  );

  return <div className={cn("relative h-full min-h-[520px] w-full", className)}>{graphBody}</div>;
}
