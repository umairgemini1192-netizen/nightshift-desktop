import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { AppSnapshot } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";

function seedReviewFixCard(overrides: Partial<NonNullable<AppSnapshot["deck"]>["needs_you"][number]> = {}) {
  const bridge = new MockBridge("review-fix-blocked");
  const base = structuredClone(useAppStore.getState().snapshot);
  const snapshot: AppSnapshot = {
    ...base,
    scenario: "review-fix-blocked",
    runState: "failed",
    activeProjectId: "proj-x",
    projects: [{ id: "proj-x", name: "NightShift", repo: "owner/repo" }],
    deck: {
      project_id: "proj-x",
      project_name: "NightShift",
      state: "attention",
      headline: "1 phase stopped after review findings",
      needs_you: [
        {
          phase_id: "jarvis-j2-0",
          task_id: "task-jarvis-j2-0",
          plan_id: "plan-jarvis",
          project_id: "proj-x",
          headline: "Phase jarvis-j2-0 stopped after review findings",
          detail: "Unresolved P1 review findings: Fix null check before dereferencing session.",
          action: "Retry review fixes",
          action_kind: "retry_review_fix",
          retry_count: 0,
          max_retries: 3,
          ...overrides,
        },
      ],
      done_tonight: [],
      now: { phase: null, step: null, engine: null, eta: null },
      next: [],
      usage_tonight: {},
      handoff_count: 0,
      updated_at: "2026-12-17T03:00:00Z",
    },
  };
  useAppStore.setState({ bridge, snapshot, toasts: [] });
  return bridge;
}

function renderMissionControl() {
  render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<MissionControlPage />} />
        <Route path="/settings" element={<div data-testid="settings-page">Settings</div>} />
        <Route path="/runs" element={<div data-testid="runs-page">Runs</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Needs your attention review-fix retry", () => {
  it("calls pipeline.retryReviewFix and starts the run instead of navigating to Settings", async () => {
    const user = userEvent.setup();
    const bridge = seedReviewFixCard();
    const callSpy = vi.spyOn(bridge, "call");

    renderMissionControl();

    await user.click(screen.getByTestId("attention-indicator"));
    const retryBtn = screen.getByRole("button", { name: "Retry review fixes" });
    await user.click(retryBtn);

    expect(callSpy).toHaveBeenCalledWith("pipeline.retryReviewFix", {
      taskId: "task-jarvis-j2-0",
      phaseId: "jarvis-j2-0",
      projectId: "proj-x",
    });
    expect(callSpy).toHaveBeenCalledWith("engine.start", {
      projectId: "proj-x",
      planId: "plan-jarvis",
    });
    expect(screen.queryByTestId("settings-page")).toBeNull();
  });

  it("shows plain-English retry limit state and opens Runs when 3 retries are exhausted", async () => {
    const user = userEvent.setup();
    seedReviewFixCard({
      headline: "Phase jarvis-j2-0 reached the retry limit (3 of 3)",
      detail: "All 3 review-fix retries have been used, so this phase stays parked.",
      action: "Inspect runs",
      action_kind: "open_runs",
      retry_count: 3,
      max_retries: 3,
    });

    renderMissionControl();

    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.getByText(/reached the retry limit \(3 of 3\)/)).toBeInTheDocument();
    expect(screen.getByText(/stays parked/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Inspect runs" }));
    expect(screen.getByTestId("runs-page")).toBeInTheDocument();
  });

  it("does not call engine.start when a run is already active and tells the user the active run will pick it up", async () => {
    const user = userEvent.setup();
    const bridge = seedReviewFixCard();
    (bridge as unknown as { snapshot: AppSnapshot }).snapshot.runState = "running";
    useAppStore.setState((state) => ({
      snapshot: { ...state.snapshot, runState: "running" },
    }));
    const callSpy = vi.spyOn(bridge, "call");

    renderMissionControl();

    await user.click(screen.getByTestId("attention-indicator"));
    await user.click(screen.getByRole("button", { name: "Retry review fixes" }));

    expect(callSpy).toHaveBeenCalledWith("pipeline.retryReviewFix", {
      taskId: "task-jarvis-j2-0",
      phaseId: "jarvis-j2-0",
      projectId: "proj-x",
    });
    expect(callSpy).not.toHaveBeenCalledWith("engine.start", expect.anything());
    expect(useAppStore.getState().toasts).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          title: "Review fixes queued",
          description: "The active run will pick up this phase.",
        }),
      ]),
    );
  });
});
