import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { AppSnapshot, NeedAttentionItem } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";

function seedAttention(item: NeedAttentionItem) {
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

describe("Review-findings retry button loading state", () => {
  it("disables the retry button while pipeline.retryReviewFindings is in flight and passes repo", async () => {
    const bridge = seedAttention({
      phase_id: "jarvis-j2-0",
      plan_id: "plan_default",
      task_id: "task-jarvis-j2-0",
      project_id: "nightshift-desktop",
      repo: "owner/repo",
      headline: "Phase jarvis-j2-0 stopped on review findings",
      detail: "Unresolved P1 review findings: Missing null guard.",
      action: "Retry with review fixes",
      action_kind: "retry_review_findings",
      retry_count: 0,
      max_retries: 3,
    });

    let resolveCall!: (val: unknown) => void;
    const origCall = bridge.call.bind(bridge);
    const callSpy = vi.spyOn(bridge, "call").mockImplementation((method, params) => {
      if (method === "pipeline.retryReviewFindings") {
        return new Promise((resolve) => {
          resolveCall = resolve;
        });
      }
      return origCall(method, params);
    });

    render(
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/" element={<MissionControlPage />} />
        </Routes>
      </MemoryRouter>,
    );

    await userEvent.click(screen.getByTestId("attention-indicator"));
    const btn = screen.getByRole("button", { name: /Retry with review fixes/i });
    await userEvent.click(btn);

    await waitFor(() => {
      expect(btn).toBeDisabled();
      expect(btn).toHaveAttribute("aria-busy", "true");
    });

    // Second click while disabled does not trigger another bridge call.
    await userEvent.click(btn);
    const retryCalls = callSpy.mock.calls.filter(([m]) => m === "pipeline.retryReviewFindings");
    expect(retryCalls).toHaveLength(1);
    expect(retryCalls[0][1]).toEqual({
      taskId: "task-jarvis-j2-0",
      projectId: "nightshift-desktop",
      repo: "owner/repo",
    });

    resolveCall({ id: "task-jarvis-j2-0", status: "QUEUED", review_fix_rounds: 0, retry_count: 1, max_retries: 3 });
    await waitFor(() => {
      expect(btn).not.toBeDisabled();
    });
  });
});
