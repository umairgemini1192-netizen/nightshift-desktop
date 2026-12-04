import { type MouseEvent, useEffect, useState } from "react";
import { useAppStore } from "./store";

/** Window edges the native frameless window can be resized from. */
export type ResizeEdge =
  | "top"
  | "bottom"
  | "left"
  | "right"
  | "top-left"
  | "top-right"
  | "bottom-left"
  | "bottom-right";

// The window is frameless, so Windows draws no resize border. These thin invisible strips sit on the
// window edges and hand a left-button press to the native resize loop. They exist only while resizing
// can work: in the Windows app, with the window neither maximized, minimized nor fullscreen. Otherwise
// nothing is drawn, so edge clicks and scrollbars at the screen edge are never intercepted.
// Keyboard users can maximize, restore and snap the window with Win+arrow keys; resizing to an
// arbitrary size is mouse-only, so the strips are hidden from assistive technology.
const HANDLES: { edge: ResizeEdge; className: string }[] = [
  { edge: "top", className: "left-3 right-3 top-0 h-1.5 cursor-ns-resize" },
  { edge: "bottom", className: "bottom-0 left-3 right-3 h-1.5 cursor-ns-resize" },
  { edge: "left", className: "bottom-3 left-0 top-3 w-1.5 cursor-ew-resize" },
  { edge: "right", className: "bottom-3 right-0 top-3 w-1.5 cursor-ew-resize" },
  { edge: "top-left", className: "left-0 top-0 h-3 w-3 cursor-nwse-resize" },
  { edge: "top-right", className: "right-0 top-0 h-3 w-3 cursor-nesw-resize" },
  { edge: "bottom-left", className: "bottom-0 left-0 h-3 w-3 cursor-nesw-resize" },
  { edge: "bottom-right", className: "bottom-0 right-0 h-3 w-3 cursor-nwse-resize" },
];

export function ResizeHandles() {
  const bridge = useAppStore((s) => s.bridge);
  const [enabled, setEnabled] = useState(false);

  useEffect(() => {
    let active = true;
    const check = () => {
      void bridge
        .call<{ enabled?: boolean }>("window.resizeState")
        .then((res) => {
          if (active) setEnabled(Boolean(res?.enabled));
        })
        .catch(() => {
          if (active) setEnabled(false);
        });
    };
    check();
    // Maximize, restore and fullscreen all change the web view's size, so re-check then.
    window.addEventListener("resize", check);
    return () => {
      active = false;
      window.removeEventListener("resize", check);
    };
  }, [bridge]);

  if (!enabled) return null;

  const begin = (edge: ResizeEdge) => (event: MouseEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    void bridge.call("window.beginResize", { edge }).catch(() => {});
  };

  return (
    <div aria-hidden="true" data-testid="resize-handles">
      {HANDLES.map(({ edge, className }) => (
        <div
          key={edge}
          data-edge={edge}
          onMouseDown={begin(edge)}
          className={`fixed z-50 select-none ${className}`}
        />
      ))}
    </div>
  );
}
