import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { AppSnapshot, NeedAttentionItem } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";

function seed(item: NeedAttentionItem) {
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
      needs_you: [item],
      done_tonight: [],
      now: { phase: null, step: null, engine: null, eta: null },
      next: [],
      usage_tonight: {},
      handoff_count: 0,
      updated_at: "2026-12-16T03:00:00Z",
    },
  };
  useAppStore.setState({ bridge: new MockBridge("failure"), snapshot, toasts: [] });
}

function renderPage() {
  render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<MissionControlPage />} />
        <Route path="/runs" element={<p>Runs page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

const base: NeedAttentionItem = {
  phase_id: "p18",
  project_id: "proj-x",
  headline: "Parked: Widget",
  detail: "Local checkout does not match the PR head.",
  action: "Inspect logs and resume",
  action_kind: "open_runs",
  dismissable: true,
};

describe("Known fix on a parked card", () => {
  it("offers Apply known fix and says how often it stopped, in words", async () => {
    const user = userEvent.setup();
    seed({ ...base, known_fix: { seen: 3, fix: "Check GitHub access, then resume" } });
    renderPage();
    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.getByTestId("needs-attention-known-fix")).toHaveTextContent("Stopped like this 3 times before");
    expect(screen.getByRole("button", { name: "Apply known fix" })).toBeInTheDocument();
  });

  it("shows no Apply button when nothing is known", async () => {
    const user = userEvent.setup();
    seed(base);
    renderPage();
    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.queryByRole("button", { name: "Apply known fix" })).toBeNull();
    expect(screen.queryByTestId("needs-attention-known-fix")).toBeNull();
  });

  it("a fix that is not a resume opens Runs instead of changing anything", async () => {
    const user = userEvent.setup();
    seed({ ...base, known_fix: { seen: 2, fix: "Inspect the phase and retire it" } });
    renderPage();
    await user.click(screen.getByTestId("attention-indicator"));
    await user.click(screen.getByRole("button", { name: "Apply known fix" }));
    expect(screen.getByText("Runs page")).toBeInTheDocument();
  });
});
