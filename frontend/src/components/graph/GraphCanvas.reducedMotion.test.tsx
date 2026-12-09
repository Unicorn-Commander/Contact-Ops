import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GraphCanvas } from "./GraphCanvas";
import type { EgoGraph } from "@/hooks/useEgoGraph";

vi.mock("react-force-graph-2d", async () => {
  const React = await import("react");
  return {
    default: React.forwardRef((props: any, ref) => {
      React.useImperativeHandle(ref, () => ({ zoomToFit: vi.fn() }));
      return <div data-testid="renderer-2d" data-auto-pause-redraw={String(props.autoPauseRedraw)} />;
    })
  };
});
vi.mock("react-force-graph-3d", async () => {
  const React = await import("react");
  return { default: React.forwardRef(() => <div data-testid="renderer-3d" />) };
});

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
  const reducedMotion = makeMediaQuery("(prefers-reduced-motion: reduce)", reduceMatches);
  vi.spyOn(window, "matchMedia").mockImplementation(
    (query: string) => registry.get(query)?.mql ?? makeMediaQuery(query, false).mql
  );
  return reducedMotion;
}

let raf: import("vitest").MockInstance<typeof window.requestAnimationFrame>;
let caf: import("vitest").MockInstance<typeof window.cancelAnimationFrame>;

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation(() => 1);
  caf = vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
});

afterEach(() => {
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
