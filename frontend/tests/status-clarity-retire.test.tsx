import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Sidebar } from "../src/app/Sidebar";
import { TopBar } from "../src/app/TopBar";
import { useAppStore } from "../src/app/store";
import { SCENARIO_FIXTURES } from "../src/bridge/fixtures";
import { MockBridge } from "../src/bridge/mockBridge";
import MissionControlPage from "../src/modules/mission-control/Page";
import PlanBuilderPage from "../src/modules/plan-builder/Page";

afterEach(() => {
  useAppStore.setState({ unsavedPlanChanges: false });
});

function seed(scenario: "running" | "running-elsewhere" | "failure") {
  const bridge = new MockBridge(scenario);
  useAppStore.setState({ bridge, snapshot: structuredClone(SCENARIO_FIXTURES[scenario]), toasts: [] });
  return bridge;
}

describe("Now running view", () => {
  it("names the project, phase, step and elapsed time", () => {
    seed("running");
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);
    const card = screen.getByTestId("now-running");
    expect(within(card).getByText("Night-Shift Desktop")).toBeInTheDocument();
    expect(within(card).getByText("Phase 3: Core shell and design tokens")).toBeInTheDocument();
    expect(within(card).getByText("Waiting for CI checks to finish")).toBeInTheDocument();
    expect(within(card).getByText(/For \d+ m \d+ s/)).toBeInTheDocument();
    expect(within(card).queryByRole("status")).toBeNull();
  });

  it("warns when the run is on a different project than the one selected", async () => {
    const user = userEvent.setup();
    seed("running-elsewhere");
    const select = vi.spyOn(useAppStore.getState(), "selectProject").mockResolvedValue();
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);
    const card = screen.getByTestId("now-running");
    expect(within(card).getByRole("status")).toHaveTextContent(/not the project selected at the top/);
    await user.click(within(card).getByRole("button", { name: /Switch to Night-Shift Desktop/ }));
    expect(select).toHaveBeenCalledWith("nightshift-desktop");
  });

  it("shows the running project in the top bar", () => {
    seed("running-elsewhere");
    render(<MemoryRouter><TopBar /></MemoryRouter>);
    expect(screen.getByTestId("topbar-running")).toHaveTextContent("Running: Night-Shift Desktop");
  });

  it("does not claim to be waiting for a trigger when nothing is running", () => {
    useAppStore.setState({ bridge: new MockBridge("idle"), snapshot: structuredClone(SCENARIO_FIXTURES.idle) });
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);
    expect(screen.queryByText(/Waiting for next phase trigger/)).toBeNull();
    expect(screen.queryByTestId("now-running")).toBeNull();
  });
});

describe("Dismiss stale warnings", () => {
  it("shows how old a parked card is and lets the owner dismiss it", async () => {
    const user = userEvent.setup();
    const bridge = seed("failure");
    const call = vi.spyOn(bridge, "call");
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);
    expect(screen.queryByTestId("needs-attention-age")).toBeNull();
    await user.click(screen.getByTestId("attention-indicator"));
    expect(screen.getByTestId("needs-attention-age")).toHaveTextContent("Parked 2 days ago");
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(call).toHaveBeenCalledWith("mission.dismissParked", { phaseId: "p2" }));
    await waitFor(() => expect(screen.queryByText("Phase 2 is parked")).toBeNull());
  });
});

describe("Plan Builder unsaved changes and Retire", () => {
  it("warns about unsaved edits and clears the warning after Save", async () => {
    const user = userEvent.setup();
    useAppStore.setState({ bridge: new MockBridge("idle") });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);
    expect(screen.queryByTestId("unsaved-changes")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(screen.getByTestId("unsaved-changes")).toHaveTextContent(/only change this screen until you press Save/);
    expect(useAppStore.getState().unsavedPlanChanges).toBe(true);

    await user.click(screen.getAllByRole("button", { name: /^Save/ })[0]);
    await waitFor(() => expect(screen.queryByTestId("unsaved-changes")).toBeNull());
    expect(useAppStore.getState().unsavedPlanChanges).toBe(false);
  });

  it("asks before leaving Plan Builder with unsaved changes", async () => {
    const user = userEvent.setup();
    useAppStore.setState({ bridge: new MockBridge("idle") });
    render(
      <MemoryRouter initialEntries={["/plan-builder"]}>
        <Sidebar />
        <Routes>
          <Route path="/plan-builder" element={<PlanBuilderPage />} />
          <Route path="*" element={<p>Other page</p>} />
        </Routes>
      </MemoryRouter>,
    );
    await screen.findByText(/Foundation & Schema Migrations/i);
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.click(screen.getByRole("link", { name: /Mission Control/ }));
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByText("Leave without saving?")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Stay and keep editing" }));
    expect(screen.queryByText("Other page")).toBeNull();
    expect(screen.getByTestId("unsaved-changes")).toBeInTheDocument();
  });

  it("retires a phase after confirmation, hides it, and can restore it", async () => {
    const user = userEvent.setup();
    const bridge = new MockBridge("idle");
    const call = vi.spyOn(bridge, "call");
    useAppStore.setState({ bridge });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);

    await user.click(screen.getByRole("button", { name: "Retire" }));
    const dialog = screen.getByRole("alertdialog");
    expect(within(dialog).getByText(/skipped when you press Start run/)).toBeInTheDocument();
    expect(call.mock.calls.some(([m]) => m === "plan.retirePhase")).toBe(false);
    await user.click(within(dialog).getByRole("button", { name: "Retire phase" }));

    await waitFor(() => expect(call).toHaveBeenCalledWith("plan.retirePhase", { phaseId: "p1" }));
    await waitFor(() => expect(screen.queryByText(/^Foundation & Schema Migrations$/)).toBeNull());
    expect(screen.queryByTestId("unsaved-changes")).toBeNull(); // retiring is saved on the spot

    await user.click(screen.getByRole("button", { name: /Show retired \(1\)/ }));
    expect(screen.getAllByText("Retired").length).toBeGreaterThan(0);
    await user.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(call).toHaveBeenCalledWith("plan.restorePhase", { phaseId: "p1" }));
  });
});
