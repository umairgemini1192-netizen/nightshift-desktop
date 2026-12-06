import { parseScenarioParam } from "./fixtures";
import { MockBridge } from "./mockBridge";
import { PyWebviewBridge } from "./pywebviewBridge";
import type { Bridge } from "./types";

export * from "./types";
export * from "./fixtures";
export * from "./eventMapper";
export { MockBridge, REALISTIC_STREAMS, type StreamEvent } from "./mockBridge";
export { PyWebviewBridge } from "./pywebviewBridge";

/**
 * True once the desktop app's bridge can take calls. pywebview creates `window.pywebview.api` first and
 * attaches its functions a moment later, so the object alone does not mean the bridge is ready.
 */
export function hasNativeBridge(): boolean {
  return typeof window !== "undefined" && typeof window.pywebview?.api?.call === "function";
}

export function createBridge(search: string = window.location.search): Bridge {
  const params = new URLSearchParams(search);
  const hasScenarioOverride = params.has("scenario");
  if (!hasScenarioOverride && hasNativeBridge()) {
    return new PyWebviewBridge();
  }
  return new MockBridge(parseScenarioParam(search));
}

/**
 * Calls `onReady` once the desktop app's native bridge appears, if the page loaded before it did.
 *
 * pywebview injects `window.pywebview.api` after the page starts and then fires `pywebviewready`.
 * A page that checks too early would otherwise stay on demo data for the whole session.
 * Returns a cleanup function. Does nothing for `?scenario=` previews or when the bridge is already there.
 */
export function onNativeBridgeReady(search: string, onReady: () => void): () => void {
  if (typeof window === "undefined" || new URLSearchParams(search).has("scenario") || hasNativeBridge()) {
    return () => {};
  }
  let done = false;
  const fire = () => {
    if (done || !hasNativeBridge()) return;
    done = true;
    cleanup();
    onReady();
  };
  // Some pywebview builds inject the API without the event reaching late listeners, so also poll briefly.
  const timer = window.setInterval(fire, 500);
  const stopPolling = window.setTimeout(() => window.clearInterval(timer), 60_000);
  window.addEventListener("pywebviewready", fire);
  function cleanup() {
    window.clearInterval(timer);
    window.clearTimeout(stopPolling);
    window.removeEventListener("pywebviewready", fire);
  }
  return cleanup;
}
