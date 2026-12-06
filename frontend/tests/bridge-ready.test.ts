import { afterEach, describe, expect, it, vi } from "vitest";
import { createBridge, MockBridge, onNativeBridgeReady, PyWebviewBridge } from "../src/bridge";

type PyWindow = Window & { pywebview?: { api?: Record<string, unknown> } };

afterEach(() => {
  delete (window as PyWindow).pywebview;
  vi.useRealTimers();
});

describe("native bridge arriving after the page loads", () => {
  it("starts on demo data, then reports the real bridge on pywebviewready", () => {
    expect(createBridge("")).toBeInstanceOf(MockBridge);
    const onReady = vi.fn();
    const cleanup = onNativeBridgeReady("", onReady);

    (window as PyWindow).pywebview = { api: { call: vi.fn() } };
    window.dispatchEvent(new Event("pywebviewready"));
    window.dispatchEvent(new Event("pywebviewready"));

    expect(onReady).toHaveBeenCalledTimes(1);
    expect(createBridge("")).toBeInstanceOf(PyWebviewBridge);
    cleanup();
  });

  it("notices the bridge by polling when the event is missed", () => {
    vi.useFakeTimers();
    const onReady = vi.fn();
    onNativeBridgeReady("", onReady);
    vi.advanceTimersByTime(1000);
    expect(onReady).not.toHaveBeenCalled();
    (window as PyWindow).pywebview = { api: { call: vi.fn() } };
    vi.advanceTimersByTime(600);
    expect(onReady).toHaveBeenCalledTimes(1);
  });

  it("waits for the api's functions, not just the api object", () => {
    vi.useFakeTimers();
    (window as PyWindow).pywebview = { api: {} as never };
    expect(createBridge("")).toBeInstanceOf(MockBridge);
    const onReady = vi.fn();
    onNativeBridgeReady("", onReady);
    vi.advanceTimersByTime(1000);
    expect(onReady).not.toHaveBeenCalled();
    (window as PyWindow).pywebview!.api!.call = vi.fn();
    vi.advanceTimersByTime(600);
    expect(onReady).toHaveBeenCalledTimes(1);
    expect(createBridge("")).toBeInstanceOf(PyWebviewBridge);
  });

  it("does nothing for scenario previews or when the bridge is already there", () => {
    const onReady = vi.fn();
    onNativeBridgeReady("?scenario=idle", onReady)();
    (window as PyWindow).pywebview = { api: { call: vi.fn() } };
    onNativeBridgeReady("", onReady)();
    window.dispatchEvent(new Event("pywebviewready"));
    expect(onReady).not.toHaveBeenCalled();
  });
});
