import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { AppSnapshot } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";

const LONG = `Diff guard blocked: ${"src/some/very/long/path.ts changed outside the allowed globs; ".repeat(40)}END`;

function seed(detail: string) {
  const bridge = new MockBridge("failure");
  const base = structuredClone(useAppStore.getState().snapshot);
  const snapshot: AppSnapshot = {
    ...base,
    scenario: "failure",
    runState: "failed",
    activeProjectId: "proj-x",
    projects: [{ id: "proj-x", name: "NightShift", repo: "owner/repo" }],
    deck: {
      project_id: "proj-x",
      project_name: "NightShift",
      state: "attention",
      headline: "1 phase needs your attention",
      needs_you: [
        {
          phase_id: "p1",
          project_id: "proj-x",
          headline: "Diff guard blocked a phase",
          detail,
          action: "Configure smoke test",
          action_kind: "configure_smoke_test",
        },
      ],
      done_tonight: [],
      now: { phase: null, step: null, engine: null, eta: null },
      next: [],
      usage_tonight: {},
      handoff_count: 0,
      updated_at: "2026-11-28T03:00:00Z",
    },
  };
  useAppStore.setState({ bridge, snapshot, toasts: [] });
}

function renderPage() {
  render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<MissionControlPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Needs your attention folded behind the header indicator", () => {
  it("starts folded, shows a count, and opens and closes on tap", async () => {
    const user = userEvent.setup();
    seed("Short and sweet.");
    renderPage();
    const indicator = screen.getByTestId("attention-indicator");
    expect(indicator).toHaveTextContent("1 warning");
    expect(indicator).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("needs-attention-detail")).toBeNull();
    await user.click(indicator);
    expect(indicator).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("needs-attention-detail")).toBeInTheDocument();
    await user.click(indicator);
    expect(screen.queryByTestId("needs-attention-detail")).toBeNull();
  });

  it("counts every warning, not just the ones listed, and says how many are hidden", async () => {
    const user = userEvent.setup();
    seed("Short and sweet.");
    const snap = useAppStore.getState().snapshot;
    useAppStore.setState({ snapshot: { ...snap, deck: { ...snap.deck!, needs_you_total: 7 } } });
    renderPage();
    const indicator = screen.getByTestId("attention-indicator");
    expect(indicator).toHaveTextContent("7 warnings");
    await user.click(indicator);
    expect(screen.getByTestId("attention-more")).toHaveTextContent("6 more not shown here");
  });

  it("opens every hidden warning, including ones that cannot be dismissed", async () => {
    const user = userEvent.setup();
    seed("Short and sweet.");
    const snap = useAppStore.getState().snapshot;
    const all = Array.from({ length: 5 }, (_, i) => ({
      phase_id: `w${i + 1}`,
      project_id: "proj-x",
      headline: `Warning number ${i + 1}`,
      detail: "Needs a decision.",
      action: "Open runs",
      action_kind: "open_runs" as const,
    }));
    useAppStore.setState({
      snapshot: { ...snap, deck: { ...snap.deck!, needs_you: all.slice(0, 3), needs_you_total: 5, needs_you_all: all } },
    });
    renderPage();
    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.getAllByTestId("needs-attention-detail")).toHaveLength(3);
    expect(screen.queryByText("Warning number 5")).toBeNull();
    expect(screen.getByTestId("attention-more")).toHaveTextContent("2 more not shown here");

    const showAll = screen.getByTestId("attention-show-all");
    expect(showAll).toHaveTextContent("Show all 5");
    expect(showAll).toHaveAttribute("aria-expanded", "false");
    await user.click(showAll);
    expect(screen.getAllByTestId("needs-attention-detail")).toHaveLength(5);
    expect(screen.getByText("Warning number 4")).toBeInTheDocument();
    expect(screen.getByText("Warning number 5")).toBeInTheDocument();
    expect(screen.getByTestId("attention-show-all")).toHaveAttribute("aria-expanded", "true");

    await user.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(screen.getAllByTestId("needs-attention-detail")).toHaveLength(3);
  });
});

describe("Needs your attention long detail", () => {
  it("shows a short preview and expands on request", async () => {
    const user = userEvent.setup();
    seed(LONG);
    renderPage();
    await user.click(screen.getByTestId("attention-indicator"));
    const detail = screen.getByTestId("needs-attention-detail");
    expect(detail.textContent!.length).toBeLessThan(400);
    expect(detail.textContent).not.toContain("END");
    expect(detail.textContent!.endsWith("…")).toBe(true);
    expect(detail.textContent).not.toMatch(/Ã|â€/);
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(screen.getByTestId("needs-attention-detail").textContent).toContain("END");
    await user.click(screen.getByRole("button", { name: "Show less" }));
    expect(screen.getByTestId("needs-attention-detail").textContent).not.toContain("END");
  });

  it("short detail has no expand control", async () => {
    const user = userEvent.setup();
    seed("Short and sweet.");
    renderPage();
    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(screen.getByTestId("needs-attention-detail").textContent).toBe("Short and sweet.");
  });
});

describe("Parked card that says 'then resume'", () => {
  it("resumes the run instead of opening Runs & History", async () => {
    const user = userEvent.setup();
    seed("Could not publish screenshot evidence.");
    const snap = useAppStore.getState().snapshot;
    const item = {
      phase_id: "p18",
      project_id: "proj-x",
      headline: "Phase p18 is parked",
      detail: "Could not publish screenshot evidence.",
      action: "Check GitHub access, then resume",
      action_kind: "resume_run" as const,
      plan_id: "plan-new",
    };
    useAppStore.setState({ snapshot: { ...snap, logins: {}, deck: { ...snap.deck!, needs_you: [item] } } });
    const bridge = useAppStore.getState().bridge;
    const calls: Array<[string, unknown]> = [];
    const original = bridge.call.bind(bridge);
    bridge.call = (async (method: string, params?: unknown) => {
      calls.push([method, params]);
      return original(method as never, params as never);
    }) as typeof bridge.call;
    render(
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/" element={<MissionControlPage />} />
          <Route path="/runs" element={<p>Runs page</p>} />
        </Routes>
      </MemoryRouter>,
    );
    await user.click(screen.getByTestId("attention-indicator"));
    await user.click(screen.getByRole("button", { name: "Check GitHub access, then resume" }));
    expect(calls).toContainEqual(["engine.start", { projectId: "proj-x", planId: "plan-new" }]);
    expect(screen.queryByText("Runs page")).toBeNull();
  });
});
