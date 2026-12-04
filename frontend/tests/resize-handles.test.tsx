import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ResizeHandles } from "../src/app/ResizeHandles";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";

describe("Frameless window resize handles", () => {
  it("puts a handle on every edge and corner and starts a native resize on left press", () => {
    const bridge = new MockBridge("idle");
    const call = vi.spyOn(bridge, "call");
    useAppStore.setState({ bridge });
    render(<ResizeHandles />);

    const handles = screen.getByTestId("resize-handles").querySelectorAll("[data-edge]");
    expect(Array.from(handles).map((h) => h.getAttribute("data-edge")).sort()).toEqual(
      ["bottom", "bottom-left", "bottom-right", "left", "right", "top", "top-left", "top-right"],
    );

    const corner = screen.getByTestId("resize-handles").querySelector('[data-edge="bottom-right"]')!;
    fireEvent.mouseDown(corner, { button: 0 });
    expect(call).toHaveBeenCalledWith("window.beginResize", { edge: "bottom-right" });

    call.mockClear();
    fireEvent.mouseDown(corner, { button: 2 });
    expect(call).not.toHaveBeenCalled();
  });
});
