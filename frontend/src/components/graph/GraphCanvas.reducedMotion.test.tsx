import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GraphCanvas, PREFERS_REDUCED_MOTION_QUERY } from "./GraphCanvas";
import type { EgoGraph } from "@/hooks/useEgoGraph";

const mockState = vi.hoisted(() => ({
  props2d: null as any,
  props3d: null as any,
  controls3d: { autoRotate: undefined as boolean | undefined, autoRotateSpeed: 0 },
  zoomToFit2d: vi.fn(),
  zoomToFit3d: vi.fn(),
  centerAt2d: vi.fn(),
  zoom2d: vi.fn(),
  cameraPosition3d: vi.fn()
}));

vi.mock("react-force-graph-2d", async () => {
  const React = await import("react");
  return {
    default: React.forwardRef((props: any, ref) => {
      React.useImperativeHandle(ref, () => ({
        zoomToFit: mockState.zoomToFit2d,
        centerAt: mockState.centerAt2d,
        zoom: mockState.zoom2d
      }));
      mockState.props2d = props;
      return <div data-testid="renderer-2d" data-auto-pause-redraw={String(props.autoPauseRedraw)} />;
    })
  };
});
vi.mock("react-force-graph-3d", async () => {
  const React = await import("react");
  return {
    default: React.forwardRef((props: any, ref) => {
      React.useImperativeHandle(ref, () => ({
        zoomToFit: mockState.zoomToFit3d,
        cameraPosition: mockState.cameraPosition3d,
        graph2ScreenCoords: vi.fn(() => ({ x: 0, y: 0 })),
        controls: () => mockState.controls3d
      }));
      mockState.props3d = props;
      return <div data-testid="renderer-3d" />;
    })
  };
});
vi.mock("three", () => ({ default: {} }));

const graph: EgoGraph = {
  nodes: [{ id: "person", name: "Synthetic person", kind: "Person", group: "Person" }],
  links: [],
  node_count: 1,
  edge_count: 0,
  truncated: false
};
const props = { graph, selectedNodeId: null, renderMode: "2d" as const, onNodeClick: vi.fn() };

class FakeResizeObserver {
  observe() {}
  disconnect() {}
}

type FakeMediaQuery = {
  mql: MediaQueryList;
  listeners: Set<EventListener>;
};

function stubMatchMedia(reduceMatches: boolean) {
  const registry = new Map<string, FakeMediaQuery>();
  const makeMediaQuery = (query: string, matches: boolean): FakeMediaQuery => {
    const listeners = new Set<EventListener>();
    const mql = {
      matches,
      media: query,
      onchange: null,
      addEventListener: (_type: string, callback: EventListener) => listeners.add(callback),
      removeEventListener: (_type: string, callback: EventListener) => listeners.delete(callback),
      addListener: (callback: EventListener) => listeners.add(callback),
      removeListener: (callback: EventListener) => listeners.delete(callback),
      dispatchEvent: () => true
    };
    const entry = { mql: mql as unknown as MediaQueryList, listeners };
    registry.set(query, entry);
    return entry;
  };
  const reducedMotion = makeMediaQuery(PREFERS_REDUCED_MOTION_QUERY, reduceMatches);
  vi.spyOn(window, "matchMedia").mockImplementation(
    (query: string) => registry.get(query)?.mql ?? makeMediaQuery(query, false).mql
  );
  return reducedMotion;
}

let raf: import("vitest").MockInstance<typeof window.requestAnimationFrame>;
let caf: import("vitest").MockInstance<typeof window.cancelAnimationFrame>;

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  // A truthy WebGL probe keeps detectLowPowerHint() false in jsdom, so the
  // 3D controls test measures the reduced-motion gate rather than the
  // low-power fallback. 2D consumers still see null and take their fallbacks.
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(
    ((contextId: string) =>
      contextId === "webgl" || contextId === "experimental-webgl"
        ? { getExtension: vi.fn() }
        : null) as unknown as typeof HTMLCanvasElement.prototype.getContext
  );
  raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation(() => 1);
  caf = vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
  // vi.restoreAllMocks() only unwinds spyOn spies; these vi.fn() camera mocks
  // would otherwise carry calls from one test into the next.
  mockState.zoomToFit2d.mockClear();
  mockState.zoomToFit3d.mockClear();
  mockState.centerAt2d.mockClear();
  mockState.zoom2d.mockClear();
  mockState.cameraPosition3d.mockClear();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("graph ambient motion vs prefers-reduced-motion", () => {
  it("does not start the ambient requestAnimationFrame loop when reduce is on", () => {
    stubMatchMedia(true);
    render(<GraphCanvas {...props} ambientMotion />);
    expect(raf).not.toHaveBeenCalled();
    expect(screen.getByTestId("renderer-2d")).toHaveAttribute("data-auto-pause-redraw", "true");
  });

  it("starts the ambient loop when reduce is off", () => {
    stubMatchMedia(false);
    render(<GraphCanvas {...props} ambientMotion />);
    expect(raf).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("renderer-2d")).toHaveAttribute("data-auto-pause-redraw", "false");
  });

  it("stops the loop when the OS setting flips to reduce, and detaches the listener on unmount", () => {
    const reducedMotion = stubMatchMedia(false);
    const view = render(<GraphCanvas {...props} ambientMotion />);
    expect(raf).toHaveBeenCalledTimes(1);
    act(() => {
      (reducedMotion.mql as unknown as { matches: boolean }).matches = true;
      reducedMotion.listeners.forEach((callback) => callback(new Event("change")));
    });
    expect(caf).toHaveBeenCalled();
    expect(screen.getByTestId("renderer-2d")).toHaveAttribute("data-auto-pause-redraw", "true");
    raf.mockClear();
    act(() => {
      (reducedMotion.mql as unknown as { matches: boolean }).matches = false;
      reducedMotion.listeners.forEach((callback) => callback(new Event("change")));
    });
    expect(raf).toHaveBeenCalledTimes(1);
    view.unmount();
    expect(reducedMotion.listeners.size).toBe(0);
  });
});

// "p2:p4:reports_to" is FNV-1a mod 11 == 0, so the sparse cross-community flow
// branch of edgeParticles is genuinely exercised (1 particle without reduce).
const flowGraph = {
  nodes: [
    { id: "p1", name: "Wilma Reyes", kind: "Person", group: "Person", cluster: "Alpha" },
    { id: "p3", name: "Nadia Bloom", kind: "Person", group: "Person", cluster: "Alpha" },
    { id: "p2", name: "Otto Vance", kind: "Person", group: "Person", cluster: "Beta" },
    { id: "p4", name: "Ines Okafor", kind: "Person", group: "Person", cluster: "Gamma" }
  ],
  links: [
    { source: "p1", target: "p3", type: "knows", strength: 0.8 },
    { source: "p2", target: "p4", type: "reports_to", strength: 0.6 }
  ],
  node_count: 4,
  edge_count: 2,
  truncated: false
} as unknown as EgoGraph;
const selectedEdge = { source: "p1", target: "p3", type: "knows", strength: 0.8 };
const crossCommunityEdge = { source: "p2", target: "p4", type: "reports_to", strength: 0.6 };

function particleCounts() {
  const accessor = mockState.props2d.linkDirectionalParticles as (link: unknown) => number;
  return { selected: accessor(selectedEdge), cross: accessor(crossCommunityEdge) };
}

describe("graph flow particles vs prefers-reduced-motion", () => {
  it("passes 0 flow particles for selected and cross-community edges under reduce, and flips back live", () => {
    const reducedMotion = stubMatchMedia(true);
    render(
      <GraphCanvas
        graph={flowGraph}
        selectedNodeId="p1"
        renderMode="2d"
        onNodeClick={vi.fn()}
      />
    );
    expect(particleCounts()).toEqual({ selected: 0, cross: 0 });
    act(() => {
      (reducedMotion.mql as unknown as { matches: boolean }).matches = false;
      reducedMotion.listeners.forEach((callback) => callback(new Event("change")));
    });
    expect(particleCounts()).toEqual({ selected: 1, cross: 1 });
  });
});

describe("graph 3D auto-rotate vs prefers-reduced-motion", () => {
  // Mounts with reduce OFF: detectLowPowerHint() is sampled once at mount and
  // folds reducedMotion into the low-power fallback, so a reduce-first mount
  // pins autoRotate off through the hint, not through the live gate. Off-first
  // is what proves the gate itself flips live in both directions.
  it("flips controls.autoRotate off and on live with the media query", async () => {
    mockState.controls3d.autoRotate = undefined;
    const reducedMotion = stubMatchMedia(false);
    render(
      <GraphCanvas
        graph={flowGraph}
        selectedNodeId={null}
        renderMode="3d"
        cinematic
        onNodeClick={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByTestId("renderer-3d")).toBeInTheDocument());
    expect(mockState.controls3d.autoRotate).toBe(true);
    act(() => {
      (reducedMotion.mql as unknown as { matches: boolean }).matches = true;
      reducedMotion.listeners.forEach((callback) => callback(new Event("change")));
    });
    expect(mockState.controls3d.autoRotate).toBe(false);
    act(() => {
      (reducedMotion.mql as unknown as { matches: boolean }).matches = false;
      reducedMotion.listeners.forEach((callback) => callback(new Event("change")));
    });
    expect(mockState.controls3d.autoRotate).toBe(true);
  });
});

describe("graph camera tweens vs prefers-reduced-motion", () => {
  // autoFit fires on mount from the size effect, so the fit call is observable
  // without waiting on the (mocked) force engine. Under reduce it must still fit
  // but with a 0 ms tween; without reduce it keeps the animated duration.
  it("fits with a 0 ms tween under reduce (repositions without animating)", () => {
    stubMatchMedia(true);
    render(<GraphCanvas {...props} />);
    expect(mockState.zoomToFit2d).toHaveBeenCalled();
    for (const [ms] of mockState.zoomToFit2d.mock.calls) {
      expect(ms).toBe(0);
    }
  });

  it("keeps the animated tween duration without reduce", () => {
    stubMatchMedia(false);
    render(<GraphCanvas {...props} />);
    expect(mockState.zoomToFit2d).toHaveBeenCalledWith(300, 40);
  });

  // A mid-session OS flip must reach the camera through the live subscription,
  // not only the mount-time sample: mount without reduce, flip the query to
  // matches=true, then bump fitNonce ("Recenter"); the re-fit lands at 0 ms.
  it("re-fits with a 0 ms tween when reduce flips on live before the next fit", () => {
    const reducedMotion = stubMatchMedia(false);
    const view = render(<GraphCanvas {...props} />);
    expect(mockState.zoomToFit2d).toHaveBeenCalledWith(300, 40);
    act(() => {
      (reducedMotion.mql as unknown as { matches: boolean }).matches = true;
      reducedMotion.listeners.forEach((callback) => callback(new Event("change")));
    });
    view.rerender(<GraphCanvas {...props} fitNonce={1} />);
    expect(mockState.zoomToFit2d).toHaveBeenCalledWith(0, 40);
  });
});

describe("graph node focus flyover vs prefers-reduced-motion", () => {
  // The renderer mock captures its props, so a node click is driven through
  // the same onNodeClick prop the real force graph receives. Positions come
  // from seedCommunityPositions, so assert finiteness rather than literals.
  it("flies to a clicked node with a 0 ms camera move under reduce (2D)", () => {
    stubMatchMedia(true);
    render(<GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="2d" onNodeClick={vi.fn()} />);
    act(() => {
      mockState.props2d.onNodeClick(flowGraph.nodes[0]);
    });
    expect(mockState.centerAt2d).toHaveBeenCalledTimes(1);
    const [x, y, ms] = mockState.centerAt2d.mock.calls[0];
    expect(Number.isFinite(x)).toBe(true);
    expect(Number.isFinite(y)).toBe(true);
    expect(ms).toBe(0);
    expect(mockState.zoom2d).toHaveBeenCalledWith(2.15, 0);
  });

  it("keeps the 720 ms flyover without reduce (2D)", () => {
    stubMatchMedia(false);
    render(<GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="2d" onNodeClick={vi.fn()} />);
    act(() => {
      mockState.props2d.onNodeClick(flowGraph.nodes[0]);
    });
    expect(mockState.centerAt2d).toHaveBeenCalledTimes(1);
    expect(mockState.centerAt2d).toHaveBeenCalledWith(expect.any(Number), expect.any(Number), 720);
    expect(mockState.zoom2d).toHaveBeenCalledWith(2.15, 720);
  });

  it("flies to a clicked node with a 0 ms camera move under reduce (3D)", async () => {
    stubMatchMedia(true);
    render(<GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="3d" onNodeClick={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("renderer-3d")).toBeInTheDocument());
    act(() => {
      mockState.props3d.onNodeClick(flowGraph.nodes[0]);
    });
    expect(mockState.cameraPosition3d).toHaveBeenCalledTimes(1);
    const [position, target, ms] = mockState.cameraPosition3d.mock.calls[0];
    expect(Number.isFinite(position.x)).toBe(true);
    expect(target).toEqual({ x: expect.any(Number), y: expect.any(Number), z: 0 });
    expect(ms).toBe(0);
  });

  it("keeps the 900 ms flyover without reduce (3D)", async () => {
    stubMatchMedia(false);
    render(<GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="3d" onNodeClick={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("renderer-3d")).toBeInTheDocument());
    act(() => {
      mockState.props3d.onNodeClick(flowGraph.nodes[0]);
    });
    expect(mockState.cameraPosition3d).toHaveBeenCalledTimes(1);
    expect(mockState.cameraPosition3d.mock.calls[0][2]).toBe(900);
  });
});

describe("graph community tour vs prefers-reduced-motion", () => {
  // Tour stop i is scheduled at i * 2500 ms, so advancing 1 ms lands exactly
  // on the first stop and nothing after it.
  it("moves the camera to a tour stop with a 0 ms tween under reduce", () => {
    vi.useFakeTimers();
    stubMatchMedia(true);
    const view = render(
      <GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="2d" tourNonce={0} onNodeClick={vi.fn()} />
    );
    view.rerender(
      <GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="2d" tourNonce={1} onNodeClick={vi.fn()} />
    );
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(mockState.centerAt2d).toHaveBeenCalledTimes(1);
    const [x, y, ms] = mockState.centerAt2d.mock.calls[0];
    expect(Number.isFinite(x)).toBe(true);
    expect(Number.isFinite(y)).toBe(true);
    expect(ms).toBe(0);
    expect(mockState.zoom2d).toHaveBeenCalledWith(1.42, 0);
    view.unmount();
  });

  // The 3D renderer arrives through a dynamic import, so mount on real timers,
  // wait for renderer-3d, then swap to fake timers and bump tourNonce. The
  // mount-time autoFit is cleared so only the tour's own fit is observable.
  async function mount3dTour() {
    const view = render(
      <GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="3d" tourNonce={0} onNodeClick={vi.fn()} />
    );
    await waitFor(() => expect(screen.getByTestId("renderer-3d")).toBeInTheDocument());
    mockState.zoomToFit3d.mockClear();
    vi.useFakeTimers();
    view.rerender(
      <GraphCanvas graph={flowGraph} selectedNodeId={null} renderMode="3d" tourNonce={1} onNodeClick={vi.fn()} />
    );
    return view;
  }

  // flowGraph has three communities, so tour stops land at 0, 2500 and
  // 5000 ms, and the final return fit lands at 3 * 2500 ms.
  const RETURN_FIT_AT = 3 * 2500;

  it("moves the 3D camera to a tour stop with a 0 ms tween under reduce", async () => {
    stubMatchMedia(true);
    const view = await mount3dTour();
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(mockState.cameraPosition3d).toHaveBeenCalledTimes(1);
    const [position, target, ms] = mockState.cameraPosition3d.mock.calls[0];
    expect(Number.isFinite(position.x)).toBe(true);
    expect(target).toEqual({ x: expect.any(Number), y: expect.any(Number), z: 0 });
    expect(ms).toBe(0);
    view.unmount();
  });

  it("keeps the 2100 ms 3D tour move without reduce", async () => {
    stubMatchMedia(false);
    const view = await mount3dTour();
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(mockState.cameraPosition3d).toHaveBeenCalledTimes(1);
    expect(mockState.cameraPosition3d.mock.calls[0][2]).toBe(2100);
    view.unmount();
  });

  it("returns the 3D tour with a 0 ms fit tween under reduce", async () => {
    stubMatchMedia(true);
    const view = await mount3dTour();
    act(() => {
      vi.advanceTimersByTime(RETURN_FIT_AT);
    });
    expect(mockState.zoomToFit3d).toHaveBeenCalledWith(0, 40);
    view.unmount();
  });

  it("keeps the 1200 ms final fit of the 3D tour without reduce", async () => {
    stubMatchMedia(false);
    const view = await mount3dTour();
    act(() => {
      vi.advanceTimersByTime(RETURN_FIT_AT);
    });
    expect(mockState.zoomToFit3d).toHaveBeenCalledWith(1200, 40);
    view.unmount();
  });
});

describe("reduced-motion media listener subscription", () => {
  it("falls back to legacy addListener/removeListener, retires live, and unsubscribes on unmount", () => {
    const listeners = new Set<EventListener>();
    const legacyMql = {
      matches: false,
      media: PREFERS_REDUCED_MOTION_QUERY,
      onchange: null,
      addListener: (callback: EventListener) => listeners.add(callback),
      removeListener: (callback: EventListener) => listeners.delete(callback),
      dispatchEvent: () => true
    };
    vi.spyOn(window, "matchMedia").mockImplementation(
      (query: string) =>
        (query === PREFERS_REDUCED_MOTION_QUERY ? legacyMql : undefined) as unknown as MediaQueryList
    );
    const view = render(<GraphCanvas {...props} />);
    expect(listeners.size).toBe(1);
    // The legacy callback must update the live ref just like the modern
    // addEventListener path: fire it with matches=true, then recenter.
    act(() => {
      legacyMql.matches = true;
      listeners.forEach((callback) => callback(new Event("change")));
    });
    view.rerender(<GraphCanvas {...props} fitNonce={1} />);
    expect(mockState.zoomToFit2d).toHaveBeenCalledWith(0, 40);
    view.unmount();
    expect(listeners.size).toBe(0);
  });
});
