import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ResizeHandles } from "../src/app/ResizeHandles";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";

function bridgeWithState(state: () => { enabled: boolean; reason?: string }) {
  const bridge = new MockBridge("idle");
  const original = bridge.call.bind(bridge);
  const call = vi.spyOn(bridge, "call").mockImplementation(((method: string, params?: unknown) => {
    if (method === "window.resizeState") return Promise.resolve().then(state);
    return original(method as never, params as never);
  }) as typeof bridge.call);
  useAppStore.setState({ bridge });
  return call;
}

describe("Frameless window resize handles", () => {
  it("puts a handle on every edge and corner and starts a native resize on left press", async () => {
    const call = bridgeWithState(() => ({ enabled: true }));
    render(<ResizeHandles />);

    const strips = await screen.findByTestId("resize-handles");
    const handles = strips.querySelectorAll("[data-edge]");
    expect(Array.from(handles).map((h) => h.getAttribute("data-edge")).sort()).toEqual(
      ["bottom", "bottom-left", "bottom-right", "left", "right", "top", "top-left", "top-right"],
    );

    const corner = strips.querySelector('[data-edge="bottom-right"]')!;
    fireEvent.mouseDown(corner, { button: 0 });
    expect(call).toHaveBeenCalledWith("window.beginResize", { edge: "bottom-right" });

    call.mockClear();
    fireEvent.mouseDown(corner, { button: 2 });
    expect(call).not.toHaveBeenCalledWith("window.beginResize", expect.anything());
  });

  it("sizes every handle with spacing tokens the theme defines, so no strip has a zero hit area", async () => {
    bridgeWithState(() => ({ enabled: true }));
    render(<ResizeHandles />);
    const strips = await screen.findByTestId("resize-handles");
    const theme = await import("../src/design/tailwind.theme.json");
    const spacing = new Set(Object.keys(theme.spacing));
    for (const handle of Array.from(strips.querySelectorAll("[data-edge]"))) {
      const sizes = handle.className.split(/\s+/).filter((c) => /^(h|w|top|bottom|left|right)-/.test(c));
      expect(sizes.length).toBeGreaterThan(0);
      for (const cls of sizes) {
        expect(spacing.has(cls.slice(cls.indexOf("-") + 1))).toBe(true);
      }
    }
  });

  it("draws no strips when resizing cannot work (maximized, fullscreen or not the Windows app)", async () => {
    const call = bridgeWithState(() => ({ enabled: false, reason: "The window is maximized or fullscreen." }));
    render(<ResizeHandles />);
    await waitFor(() => expect(call).toHaveBeenCalledWith("window.resizeState"));
    await act(async () => {});
    expect(screen.queryByTestId("resize-handles")).toBeNull();
  });

  it("draws no strips when the bridge cannot answer", async () => {
    const call = bridgeWithState(() => {
      throw new Error("no native window");
    });
    render(<ResizeHandles />);
    await waitFor(() => expect(call).toHaveBeenCalledWith("window.resizeState"));
    await act(async () => {});
    expect(screen.queryByTestId("resize-handles")).toBeNull();
  });

  it("turns the strips off after maximizing and back on after restoring", async () => {
    let enabled = true;
    bridgeWithState(() => ({ enabled }));
    render(<ResizeHandles />);
    expect(await screen.findByTestId("resize-handles")).toBeInTheDocument();

    enabled = false;
    await act(async () => {
      window.dispatchEvent(new Event("resize"));
    });
    await waitFor(() => expect(screen.queryByTestId("resize-handles")).toBeNull());

    enabled = true;
    await act(async () => {
      window.dispatchEvent(new Event("resize"));
    });
    expect(await screen.findByTestId("resize-handles")).toBeInTheDocument();
  });
});
