import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { AppSnapshot, NeedAttentionItem } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";

function seedAttentionItem(item: NeedAttentionItem) {
  const bridge = new MockBridge("review-findings-blocked");
  const base = structuredClone(useAppStore.getState().snapshot);
  const snapshot: AppSnapshot = {
    ...base,
    scenario: "review-findings-blocked",
    runState: "failed",
    activeProjectId: "nightshift-desktop",
    projects: [{ id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/repo" }],
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "attention",
      headline: "1 item(s) need your attention",
      needs_you: [item],
      done_tonight: [],
      now: { phase: null, step: null, engine: null, eta: null },
      next: [],
      usage_tonight: {},
      handoff_count: 0,
      updated_at: "2026-12-18T00:00:00Z",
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
        <Route path="/runs" element={<p>Runs page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Needs-attention review findings retry", () => {
  it("calls pipeline.retryReviewFindings when clicking Retry with review fixes", async () => {
    const bridge = seedAttentionItem({
      phase_id: "jarvis-j2-0",
      plan_id: "plan_default",
      task_id: "task-jarvis-j2-0",
      project_id: "nightshift-desktop",
      headline: "Phase jarvis-j2-0 stopped on review findings",
      detail: "Unresolved P1 review findings: Missing null guard in session restore handler.",
      action: "Retry with review fixes",
      action_kind: "retry_review_findings",
      retry_count: 0,
      max_retries: 3,
    });
    const callSpy = vi.spyOn(bridge, "call");

    renderMissionControl();
    await userEvent.click(screen.getByTestId("attention-indicator"));
    expect(screen.getByText("Phase jarvis-j2-0 stopped on review findings")).toBeInTheDocument();
    const btn = screen.getByRole("button", { name: "Retry with review fixes" });
    await userEvent.click(btn);

    await waitFor(() => {
      expect(callSpy).toHaveBeenCalledWith("pipeline.retryReviewFindings", {
        taskId: "task-jarvis-j2-0",
        projectId: "nightshift-desktop",
      });
    });
  });

  it("shows plain-English capped state after 3 retries and opens Runs", async () => {
    seedAttentionItem({
      phase_id: "jarvis-j2-0",
      plan_id: "plan_default",
      task_id: "task-jarvis-j2-0",
      project_id: "nightshift-desktop",
      headline: "Phase jarvis-j2-0 stayed parked after 3 review retries",
      detail: "All 3 review-fix retries were used and blocking findings remain.",
      action: "Inspect runs",
      action_kind: "open_runs",
      retry_count: 3,
      max_retries: 3,
      dismissable: true,
    });

    renderMissionControl();
    await userEvent.click(screen.getByTestId("attention-indicator"));
    expect(screen.getByText("Phase jarvis-j2-0 stayed parked after 3 review retries")).toBeInTheDocument();
    expect(screen.getByText(/All 3 review-fix retries were used/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Inspect runs" }));
    expect(screen.getByText("Runs page")).toBeInTheDocument();
  });
});
