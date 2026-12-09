import { useMemo, useState, type CSSProperties, type KeyboardEvent } from "react";
import {
  Activity,
  Box,
  Building2,
  CircleDot,
  Focus,
  Layers3,
  Link2,
  Network,
  Orbit,
  Play,
  Search,
  Sparkles,
  UserRound,
  X
} from "lucide-react";
import { GraphCanvas, type GraphRenderMode } from "@/components/graph/GraphCanvas";
import { graphShowcasePalette, labelForEdge, showcaseEdgeColors } from "@/lib/graph/colorScheme";
import {
  SHOWCASE_RELATIONSHIP_TYPES,
  createShowcaseGraph,
  nodeKindLabel,
  type ShowcaseGraph,
  type ShowcaseNode
} from "@/lib/graph/showcaseData";
import type { GraphNode } from "@/hooks/useEgoGraph";
import "@/components/graph/graph-showcase.css";

const NODE_KINDS = ["Person", "Organization", "Topic"] as const;

type Endpoint = string | { id: string };

function endpointId(endpoint: Endpoint) {
  return typeof endpoint === "string" ? endpoint : endpoint.id;
}

function countKind(graph: ShowcaseGraph, kind: string) {
  return graph.nodes.filter((node) => node.kind === kind).length;
}

function humanNodeKind(kind: string) {
  if (kind === "Organization") return "Organisation";
  return kind;
}

function ShowcaseStat({ label, value, color }: { label: string; value: number; color: string }) {
  return (
    <div className="co-showcase-stat" style={{ "--stat-color": color } as CSSProperties}>
      <span className="co-showcase-stat-label">{label}</span>
      <span className="co-showcase-stat-value">{value.toLocaleString("en-US")}</span>
    </div>
  );
}

function ShowcaseNodeDetail({ node, graph, onClose }: { node: ShowcaseNode; graph: ShowcaseGraph; onClose: () => void }) {
  const links = graph.links
    .filter((link) => endpointId(link.source) === node.id || endpointId(link.target) === node.id)
    .slice(0, 5);
  const byId = new Map(graph.nodes.map((candidate) => [candidate.id, candidate]));
  return (
    <div className="co-showcase-inspector-section">
      <div className="co-showcase-section-heading">
        <span>Selected signal</span>
        <button type="button" className="co-showcase-icon-button" onClick={onClose} aria-label="Close node details">
          <X size={14} />
        </button>
      </div>
      <div
        className="co-showcase-node-card"
        style={{ "--node-color": node.color ?? graphShowcasePalette.purple } as CSSProperties}
      >
        <div className="co-showcase-node-title">
          <div>
            <h2>{node.name}</h2>
            <small>{node.subtitle}</small>
          </div>
          <span className="co-showcase-node-mark" data-kind={node.kind} aria-hidden="true" />
        </div>
        <p className="co-showcase-node-description">{node.description}</p>
        <div className="co-showcase-connection-list">
          {links.map((link) => {
            const otherId = endpointId(link.source) === node.id ? endpointId(link.target) : endpointId(link.source);
            const other = byId.get(otherId);
            const color = link.color ?? graphShowcasePalette.purple;
            return (
              <div
                className="co-showcase-connection"
                key={`${link.type}-${link.source}-${link.target}`}
                style={{ "--link-color": color } as CSSProperties}
              >
                <i aria-hidden="true" />
                <strong>{other?.name ?? otherId}</strong>
                <span>{labelForEdge(link.type)}</span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

export function GraphShowcaseRoute() {
  const graph = useMemo(() => createShowcaseGraph(), []);
  const [renderMode, setRenderMode] = useState<GraphRenderMode>("2d");
  const [cinematic, setCinematic] = useState(false);
  const [hiddenKinds, setHiddenKinds] = useState<Set<string>>(() => new Set());
  const [hiddenRelationships, setHiddenRelationships] = useState<Set<string>>(() => new Set());
  const [search, setSearch] = useState("");
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [focusNodeId, setFocusNodeId] = useState<string | null>(null);
  const [fitNonce, setFitNonce] = useState(0);
  const [tourNonce, setTourNonce] = useState(0);

  const relationshipCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const link of graph.links) counts.set(link.type, (counts.get(link.type) ?? 0) + 1);
    return counts;
  }, [graph.links]);

  const filteredGraph = useMemo<ShowcaseGraph>(() => {
    const nodes = graph.nodes.filter((node) => !hiddenKinds.has(node.kind));
    const ids = new Set(nodes.map((node) => node.id));
    const links = graph.links.filter(
      (link) =>
        !hiddenRelationships.has(link.type) &&
        ids.has(endpointId(link.source)) &&
        ids.has(endpointId(link.target))
    );
    return { ...graph, nodes, links, node_count: nodes.length, edge_count: links.length };
  }, [graph, hiddenKinds, hiddenRelationships]);

  const selectedNode = graph.nodes.find((node) => node.id === selectedNodeId) ?? null;
  const searchMatches = useMemo(() => {
    const term = search.trim().toLowerCase();
    if (!term) return [];
    return graph.nodes
      .filter((node) => `${node.name} ${node.subtitle}`.toLowerCase().includes(term))
      .sort((left, right) => {
        const leftStarts = left.name.toLowerCase().startsWith(term) ? 0 : 1;
        const rightStarts = right.name.toLowerCase().startsWith(term) ? 0 : 1;
        return leftStarts - rightStarts || left.name.localeCompare(right.name);
      })
      .slice(0, 6);
  }, [graph.nodes, search]);

  function focusNode(node: GraphNode) {
    setSelectedNodeId(node.id);
    setFocusNodeId(node.id);
    setSearch("");
  }

  function handleSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Enter" && searchMatches[0]) focusNode(searchMatches[0]);
    if (event.key === "Escape") setSearch("");
  }

  function toggleSet(setter: (value: Set<string>) => void, current: Set<string>, value: string) {
    const next = new Set(current);
    if (next.has(value)) next.delete(value);
    else next.add(value);
    setter(next);
  }

  const visibleClusters = new Set(filteredGraph.nodes.map((node) => node.cluster)).size;
  const kindColor: Record<string, string> = {
    Person: graphShowcasePalette.purple,
    Organization: graphShowcasePalette.cyan,
    Topic: graphShowcasePalette.orange
  };

  return (
    <main className="co-graph-showcase">
      <div className="co-showcase-shell">
        <header className="co-showcase-header">
          <div className="co-showcase-headline">
            <div className="co-showcase-brand">
              <span className="co-showcase-brand-mark"><Network size={15} /></span>
              CONTACT-OPS <span style={{ color: graphShowcasePalette.muted }}>/ GRAPH STUDIO</span>
            </div>
            <div className="co-showcase-eyebrow">Synthetic workspace · deterministic film corpus</div>
            <h1 className="co-showcase-title">The network, <em>in motion.</em></h1>
            <p className="co-showcase-subtitle">
              A living map of fictional people, teams, and ideas. Hover to illuminate a community, select to inspect the signal, and switch lenses when the story needs another dimension.
            </p>
          </div>
          <div className="co-showcase-tools">
            <span className="co-showcase-status">Offline showcase · no account required</span>
            <div className="co-showcase-search">
              <Search className="co-showcase-search-icon" size={16} aria-hidden="true" />
              <input
                aria-label="Search showcase graph"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                onKeyDown={handleSearchKeyDown}
                placeholder="Find a person, organisation, or topic…"
              />
              <span className="co-showcase-search-hint">↵</span>
              {searchMatches.length > 0 ? (
                <div className="co-showcase-search-results">
                  {searchMatches.map((node) => (
                    <button type="button" className="co-showcase-search-result" key={node.id} onClick={() => focusNode(node)}>
                      <span>{node.name}</span>
                      <small>{humanNodeKind(node.kind)}</small>
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
          </div>
        </header>

        <section className="co-showcase-stats" aria-label="Graph statistics">
          <ShowcaseStat label="People" value={countKind(filteredGraph, "Person")} color={graphShowcasePalette.purple} />
          <ShowcaseStat label="Organisations" value={countKind(filteredGraph, "Organization")} color={graphShowcasePalette.cyan} />
          <ShowcaseStat label="Links in view" value={filteredGraph.links.length} color={graphShowcasePalette.green} />
          <ShowcaseStat label="Communities" value={visibleClusters} color={graphShowcasePalette.orange} />
        </section>

        <section className="co-showcase-workspace">
          <div className="co-showcase-stage">
            <div className="co-showcase-stage-header">
              <div className="co-showcase-stage-tag"><Activity size={12} color={graphShowcasePalette.green} /><strong>{filteredGraph.nodes.length}</strong> nodes / <strong>{filteredGraph.links.length}</strong> links</div>
              <div className="co-showcase-stage-actions">
                <button type="button" className="co-showcase-tour-button" onClick={() => setTourNonce((value) => value + 1)}><Play size={11} /> Tour</button>
                <div className="co-showcase-mode-group" aria-label="Graph render mode">
                  <button type="button" className="co-showcase-mode-button" data-active={renderMode === "2d"} onClick={() => setRenderMode("2d")}><Layers3 size={12} /> 2D map</button>
                  <button type="button" className="co-showcase-mode-button" data-active={renderMode === "3d"} onClick={() => setRenderMode("3d")}><Box size={12} /> 3D orbit</button>
                  {renderMode === "3d" ? (
                    <button type="button" className="co-showcase-icon-button" data-active={cinematic} onClick={() => setCinematic((value) => !value)} title="Toggle cinematic auto-orbit" aria-label="Toggle cinematic auto-orbit"><Orbit size={13} /></button>
                  ) : null}
                </div>
              </div>
            </div>

            <GraphCanvas
              className="co-showcase-canvas"
              graph={filteredGraph}
              selectedNodeId={selectedNodeId}
              focusNodeId={focusNodeId}
              renderMode={renderMode}
              cinematic={cinematic}
              tourNonce={tourNonce}
              ambientMotion
              fitNonce={fitNonce}
              onNodeClick={focusNode}
              onBackgroundClick={() => {
                setSelectedNodeId(null);
                setFocusNodeId(null);
              }}
            />
            <div className="co-showcase-stage-footer">
              <span><Sparkles size={11} style={{ display: "inline", marginRight: 6, verticalAlign: "-2px" }} />Hover to reveal the neighbourhood</span>
              <span><Focus size={11} style={{ display: "inline", marginRight: 6, verticalAlign: "-2px" }} />Click to focus · scroll to explore</span>
            </div>
          </div>

          <aside className="co-showcase-inspector" aria-label="Graph inspector">
            {selectedNode ? <ShowcaseNodeDetail node={selectedNode} graph={graph} onClose={() => setSelectedNodeId(null)} /> : null}

            <section className="co-showcase-inspector-section">
              <div className="co-showcase-section-heading"><span>Layers</span><span>{filteredGraph.nodes.length} visible</span></div>
              <div className="co-showcase-filter-row">
                {NODE_KINDS.map((kind) => {
                  const active = !hiddenKinds.has(kind);
                  return (
                    <button
                      type="button"
                      className="co-showcase-filter-chip"
                      style={{ "--chip-color": kindColor[kind] } as CSSProperties}
                      data-active={active}
                      aria-pressed={active}
                      key={kind}
                      onClick={() => toggleSet(setHiddenKinds, hiddenKinds, kind)}
                    >
                      <i aria-hidden="true" />
                      {kind === "Person" ? <UserRound size={11} /> : kind === "Organization" ? <Building2 size={11} /> : <CircleDot size={11} />}
                      {nodeKindLabel(kind)} <b>{countKind(graph, kind)}</b>
                    </button>
                  );
                })}
              </div>
            </section>

            <section className="co-showcase-inspector-section">
              <div className="co-showcase-section-heading"><span>Relationship filters</span><span>{SHOWCASE_RELATIONSHIP_TYPES.length} types</span></div>
              <div className="co-showcase-filter-row">
                {SHOWCASE_RELATIONSHIP_TYPES.map((type) => {
                  const active = !hiddenRelationships.has(type);
                  return (
                    <button
                      type="button"
                      className="co-showcase-filter-chip"
                      style={{ "--chip-color": showcaseEdgeColors[type] } as CSSProperties}
                      data-active={active}
                      aria-pressed={active}
                      key={type}
                      onClick={() => toggleSet(setHiddenRelationships, hiddenRelationships, type)}
                    >
                      <i aria-hidden="true" />
                      {labelForEdge(type)} <b>{relationshipCounts.get(type) ?? 0}</b>
                    </button>
                  );
                })}
              </div>
              <div className="co-showcase-orbit-row">
                <span><Orbit size={12} style={{ display: "inline", marginRight: 6, verticalAlign: "-2px" }} />Cinematic auto-orbit</span>
                <button type="button" data-active={cinematic} onClick={() => setCinematic((value) => !value)} disabled={renderMode !== "3d"}>{renderMode === "3d" ? (cinematic ? "On" : "Off") : "3D only"}</button>
              </div>
            </section>

            {!selectedNode ? (
              <section className="co-showcase-inspector-section">
                <div className="co-showcase-section-heading"><span>Inspector</span><span>Ready</span></div>
                <div className="co-showcase-empty-inspector">
                  <div><Link2 size={20} style={{ marginBottom: 8, color: graphShowcasePalette.purple }} /><br />Select any node to open its signal trail, relationship types, and fictional provenance.</div>
                </div>
              </section>
            ) : null}

            <section className="co-showcase-inspector-section">
              <div className="co-showcase-section-heading"><span>Legend</span><span>Visual grammar</span></div>
              <div className="co-showcase-legend">
                <div className="co-showcase-legend-row"><i className="co-showcase-legend-symbol person" style={{ "--legend-color": graphShowcasePalette.purple } as CSSProperties} /><span>Person · initials + degree size</span></div>
                <div className="co-showcase-legend-row"><i className="co-showcase-legend-symbol org" style={{ "--legend-color": graphShowcasePalette.cyan } as CSSProperties} /><span>Organisation · rounded square</span></div>
                <div className="co-showcase-legend-row"><i className="co-showcase-legend-symbol topic" style={{ "--legend-color": graphShowcasePalette.orange } as CSSProperties} /><span>Topic · diamond</span></div>
                <div className="co-showcase-legend-row"><i className="co-showcase-legend-line" style={{ "--legend-color": showcaseEdgeColors.KNOWS } as CSSProperties} /><span>Directional link · particles on hover</span></div>
              </div>
            </section>

            <button type="button" className="co-showcase-mode-button" style={{ width: "100%", border: "1px solid rgba(129,144,163,0.2)", marginTop: "auto" }} onClick={() => setFitNonce((value) => value + 1)}>
              <Focus size={13} /> Recenter settled layout
            </button>
          </aside>
        </section>

        <footer className="co-showcase-footer-note">
          <span>FICTIONAL DATASET / SEEDED 017 / ZERO NETWORK REQUESTS</span>
          <span>Graph Studio · public product film surface</span>
        </footer>
      </div>
    </main>
  );
}
