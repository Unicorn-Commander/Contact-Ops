import { GraphEmptyState } from "@/components/graph/GraphEmptyState";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { type ForceGraphMethods } from "react-force-graph-3d";
import ForceGraph2D, { type ForceGraphMethods as ForceGraphMethods2D } from "react-force-graph-2d";
import { Box, Network } from "lucide-react";
import { Skeleton } from "@/components/ui/skeleton";
import { MonoNumeric, Spinner } from "@/design-system";
import { forceConfig } from "@/lib/graph/forceConfig";
import { colorForNode, edgeChannel, isProposeOnlyRelationship } from "@/lib/graph/colorScheme";
import { avatarColor } from "@/lib/avatar";
import { drawAvatarNode2d, paintAvatarPointerArea2d } from "@/lib/graph/avatarNode";
import { cullLabels } from "@/lib/graph/labelCulling";
import { cn } from "@/lib/utils";
import type { EgoGraph, GraphLink, GraphNode } from "@/hooks/useEgoGraph";

export type GraphRenderMode = "auto" | "2d" | "3d";

type ScreenLabel = {
  id: string;
  name: string;
  kind: string;
  x: number;
  y: number;
  highlight: boolean;
  primary: boolean;
};

type LayoutGraphNode = GraphNode & {
  x?: number;
  y?: number;
  z?: number;
};

type SvgLayoutNode = GraphNode & {
  sx: number;
  sy: number;
};

const LABEL_CEILING = 12;

function detectLowPowerHint() {
  if (typeof window === "undefined") return false;
  const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches ?? false;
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

export function GraphCanvas({
  graph,
  selectedNodeId,
  renderMode,
  rootPersonId,
  hiddenEdgeTypes,
  focusNodeId,
  cinematic = false,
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
  const engineFrameRef = useRef<number | null>(null);
  const lowPowerHint = useMemo(() => detectLowPowerHint(), []);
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
    controls.autoRotate = effectiveMode === "3d" && cinematic && !lowPowerHint;
    controls.autoRotateSpeed = 0.24;
    controls.enableDamping = true;
    controls.enablePan = true;
    controls.enableZoom = true;
  }, [cinematic, effectiveMode, lowPowerHint]);

  useEffect(() => {
    return () => {
      if (engineFrameRef.current !== null) window.cancelAnimationFrame(engineFrameRef.current);
    };
  }, []);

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
    return { nodes: (g.nodes ?? []).map((n) => ({ ...n })), links };
  }, [graph, hiddenEdgeTypes]);

  // Camera framing: auto-fit the whole graph as the force layout settles, but
  // ONLY until the user takes the camera (a wheel-zoom, drag, or pan). The
  // moment they do, we stop re-framing — so a manual zoom is never yanked back
  // out ("keeps zooming out after I zoom in"). A genuinely new graph (new
  // focused person / new node count) re-enables auto-fit. Before, a 1.5s timer
  // AND every onEngineStop re-fit on every react-query refetch + engine
  // re-settle, fighting the user; a later one-shot variant fit too EARLY (while
  // the layout was still clustered near origin) and then never re-framed.
  const fitGraph = useCallback((ms = 600, pad = 40) => {
    // Only one renderer is mounted at a time, so the other ref is undefined and
    // its `?.` call is a no-op — calling both keeps each call typed to its own
    // ForceGraph methods (a union call can fail to typecheck).
    try {
      graphRef.current?.zoomToFit(ms, pad);
      graph2dRef.current?.zoomToFit(ms, pad);
    } catch {
      /* ref not ready yet — onEngineStop / the settle timer will catch it */
    }
  }, []);

  const focusOnNode = useCallback(
    (nodeId: string) => {
      const node = data.nodes.find((candidate) => candidate.id === nodeId) as LayoutGraphNode | undefined;
      if (!node || node.x == null || node.y == null) return;
      if (effectiveMode === "2d") {
        graph2dRef.current?.centerAt(node.x, node.y, 720);
        graph2dRef.current?.zoom(2.15, 720);
        return;
      }
      const z = node.z ?? 0;
      const distance = Math.max(95, Math.sqrt(node.val ?? 8) * 18);
      graphRef.current?.cameraPosition(
        { x: node.x + distance * 0.52, y: node.y + distance * 0.36, z: z + distance },
        { x: node.x, y: node.y, z },
        900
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
    fitGraph(700, 50);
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

  const labels = useMemo(() => {
    if (!graph || data.nodes.length === 0) return [];
    const focusIds = new Set<string>();
    if (selectedNodeId) focusIds.add(selectedNodeId);
    if (hoveredNodeId) focusIds.add(hoveredNodeId);
    if (rootPersonId) focusIds.add(rootPersonId);
    for (const link of data.links) {
      const source = resolveNodeId(link.source as string | GraphNode | undefined);
      const target = resolveNodeId(link.target as string | GraphNode | undefined);
      if (source && focusIds.has(source) && target) focusIds.add(target);
      if (target && focusIds.has(target) && source) focusIds.add(source);
    }
    const focusNodes = data.nodes.filter((node) => focusIds.has(node.id));
    const ranked = [...focusNodes].sort(
      (a, b) =>
        nodePriority(a, selectedNodeId, hoveredNodeId, rootPersonId) -
          nodePriority(b, selectedNodeId, hoveredNodeId, rootPersonId) ||
        (b.val ?? 0) - (a.val ?? 0) ||
        a.name.localeCompare(b.name)
    );
    return ranked.slice(0, LABEL_CEILING);
  }, [data.links, data.nodes, graph, hoveredNodeId, rootPersonId, selectedNodeId]);

  const projectedLabels = useMemo<ScreenLabel[]>(() => {
    const instance = graphRef.current;
    if (!instance) return [];
    void engineTick;
    const projected = labels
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
        return {
          id: node.id,
          name: node.name,
          kind: node.kind,
          x: projected.x,
          y: projected.y,
          highlight: node.id === selectedNodeId || node.id === hoveredNodeId,
          primary: node.id === selectedNodeId
        };
      })
      .filter(Boolean) as ScreenLabel[];
    return cullLabels(projected, { maxLabels: LABEL_CEILING, minDistance: 86 }).map((label) => ({
      ...label,
      kind: label.kind ?? "Person",
      highlight: label.id === selectedNodeId || label.id === hoveredNodeId,
      primary: label.id === selectedNodeId
    }));
  }, [engineTick, hoveredNodeId, labels, selectedNodeId, size.height, size.width]);

  const highlightedNodeSet = useMemo(() => {
    const set = new Set<string>();
    if (selectedNodeId) set.add(selectedNodeId);
    if (hoveredNodeId) set.add(hoveredNodeId);
    if (rootPersonId) set.add(rootPersonId);
    for (const id of incidentNodeIds) set.add(id);
    return set;
  }, [incidentNodeIds, hoveredNodeId, rootPersonId, selectedNodeId]);
  const hasInteractionFocus = Boolean(selectedNodeId || hoveredNodeId);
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
      // Colour each edge by its RELATIONSHIP TYPE (works-at = blue, knows =
      // green, reports-to = amber, …) so ties are legible at a glance and match
      // the association-filter chips. Stronger ties read a touch more solid.
      const confidence = Math.max(0.28, Math.min(0.9, (link.strength ?? 0.6) * 0.78));
      const baseColor = link.color?.startsWith("#")
        ? link.color
        : canvasColors.edge(edgeChannel(link.type), confidence);
      const focused = !hasInteractionFocus || linkIsFocused(link);
      return colorWithAlpha(baseColor, focused ? confidence : 0.055);
    },
    [canvasColors, hasInteractionFocus, linkIsFocused]
  );

  const edgeWidth = useCallback((link: GraphLink) => {
    const confidence = Math.max(0.25, Math.min(1.6, (link.strength ?? 0.6) * 1.6));
    return isProposeOnlyRelationship(link.type) ? Math.max(1, confidence * 0.9) : Math.max(1.4, confidence * 1.4);
  }, []);

  const edgeParticles = useCallback(
    (link: GraphLink) => {
      const source = resolveNodeId(link.source as string | GraphNode | undefined);
      const target = resolveNodeId(link.target as string | GraphNode | undefined);
      const active = source === selectedNodeId || target === selectedNodeId || source === hoveredNodeId || target === hoveredNodeId;
      return active ? (isProposeOnlyRelationship(link.type) ? 2 : 1) : 0;
    },
    [selectedNodeId, hoveredNodeId]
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

  const labelCullingRef = useRef({ key: "", ids: new Set<string>() });
  const visible2dLabelIds = useCallback(
    (globalScale: number) => {
      const key = `${globalScale.toFixed(2)}:${selectedNodeId ?? ""}:${hoveredNodeId ?? ""}:${data.nodes.length}`;
      if (labelCullingRef.current.key === key) return labelCullingRef.current.ids;
      const candidates = data.nodes
        .map((node) => {
          const layoutNode = node as LayoutGraphNode;
          return {
            id: node.id,
            name: node.name,
            kind: node.kind,
            x: layoutNode.x ?? 0,
            y: layoutNode.y ?? 0,
            priority: nodePriority(node, selectedNodeId, hoveredNodeId, rootPersonId)
          };
        })
        .filter((candidate) => candidate.x !== 0 || candidate.y !== 0 || candidate.priority < 3);
      const visible = cullLabels(candidates, {
        scale: globalScale,
        maxLabels: globalScale < 0.72 ? 7 : globalScale < 1.15 ? 15 : 28,
        minDistance: 76
      });
      const ids = new Set(visible.map((candidate) => candidate.id));
      labelCullingRef.current = { key, ids };
      return ids;
    },
    [data.nodes, hoveredNodeId, rootPersonId, selectedNodeId]
  );

  // People = circular initials pucks, orgs = rounded-square tiles, coloured by
  // the same deterministic hue as the directory cards. 2D paints into the canvas
  // with zoom LOD; 3D bakes a billboard sprite. Pointer-area paint keeps hit-
  // testing aligned to the custom puck shape.
  const nodeCanvasObject = useCallback(
    (node: GraphNode, ctx: CanvasRenderingContext2D, globalScale: number) =>
      drawAvatarNode2d(node, ctx, globalScale, {
        highlighted: highlightedNodeSet.has(node.id),
        dimmed: hasInteractionFocus && !highlightedNodeSet.has(node.id),
        showLabel: visible2dLabelIds(globalScale).has(node.id),
        ringColor: avatarRing.rest,
        ringColorActive: avatarRing.active
      }),
    [avatarRing, hasInteractionFocus, highlightedNodeSet, visible2dLabelIds]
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
  const linkWidthAccessor = useCallback((link: GraphLink) => edgeWidth(link), [edgeWidth]);
  const linkCurvatureAccessor = useCallback((link: GraphLink) => (isProposeOnlyRelationship(link.type) ? 0.12 : 0.04), []);
  const linkArrowLengthAccessor = useCallback((link: GraphLink) => (isProposeOnlyRelationship(link.type) ? 4 : 0), []);
  const linkArrowColorAccessor = useCallback((link: GraphLink) => edgeColor(link), [edgeColor]);
  const linkOpacityAccessor = useCallback((link: GraphLink) => (!hasInteractionFocus || linkIsFocused(link) ? 0.72 : 0.045), [hasInteractionFocus, linkIsFocused]);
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
        linkColor={linkColorAccessor}
        linkWidth={linkWidthAccessor}
        linkCurvature={linkCurvatureAccessor}
        linkDirectionalArrowLength={linkArrowLengthAccessor}
        linkDirectionalArrowColor={linkArrowColorAccessor}
        linkDirectionalArrowRelPos={0.92}
        linkDirectionalParticles={linkParticlesAccessor}
        linkDirectionalParticleWidth={linkParticleWidthAccessor}
        linkDirectionalParticleColor={linkParticleColorAccessor}
        linkDirectionalParticleSpeed={0.004}
        d3VelocityDecay={forceConfig.velocityDecay}
        d3AlphaDecay={forceConfig.alphaDecay}
        cooldownTicks={forceConfig.cooldownTicks}
        warmupTicks={forceConfig.warmupTicks}
        onEngineStop={handleEngineStop2d}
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
        linkColor={linkColorAccessor}
        linkOpacity={linkOpacityAccessor}
        linkWidth={linkWidthAccessor}
        linkCurvature={linkCurvatureAccessor}
        linkDirectionalArrowLength={linkArrowLengthAccessor}
        linkDirectionalArrowColor={linkArrowColorAccessor}
        linkDirectionalArrowRelPos={0.92}
        linkDirectionalParticles={linkParticlesAccessor}
        linkDirectionalParticleSpeed={0.004}
        linkDirectionalParticleWidth={linkParticleWidthAccessor}
        linkDirectionalParticleColor={linkParticleColorAccessor}
        d3VelocityDecay={forceConfig.velocityDecay}
        d3AlphaDecay={forceConfig.alphaDecay}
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
        {projectedLabels.map((label) => (
          <div
            key={label.id}
            className={cn(
              "absolute inline-flex max-w-44 -translate-x-1/2 -translate-y-1/2 items-center gap-2 rounded-md border px-2 py-1 shadow-[var(--shadow-1)] backdrop-blur-xl",
              nodeKindClass(label.kind),
              label.highlight && "ring-1 ring-primary/25",
              label.primary && "z-20"
            )}
            style={{
              left: label.x,
              top: label.y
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
