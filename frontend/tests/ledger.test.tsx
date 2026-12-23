import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import { SCENARIO_FIXTURES } from "../src/bridge/fixtures";
import LedgerPage from "../src/modules/ledger/Page";

function mount(scenario: "running" | "empty" | "failure" = "running") {
  const bridge = new MockBridge(scenario);
  const spy = vi.spyOn(bridge, "call");
  useAppStore.setState({ bridge, snapshot: SCENARIO_FIXTURES.running });
  render(<LedgerPage />);
  return spy;
}

describe("Time and errors ledger", () => {
  it("shows loading and recorded working and waiting time separately", async () => {
    const spy = mount();
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(await screen.findByText("Working: 120 seconds")).toBeInTheDocument();
    expect(screen.getByText("Waiting: 60 seconds")).toBeInTheDocument();
    expect(screen.getByText("coding: 120 seconds")).toBeInTheDocument();
    expect(screen.getByText("codex: 2")).toBeInTheDocument();
    expect(screen.getByText("timeout: timeout (2 occurrences)")).toBeInTheDocument();
    expect(screen.getAllByText("Tests failed in CI").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(/Proposed fix:/).length).toBe(2);
    expect(screen.getByText("Phase 1: Core engine")).toBeInTheDocument();
    expect(screen.getByText("Phase 2: UI polish")).toBeInTheDocument();
    expect(screen.getByText(/unexpected_failure \(source: event\)/)).toBeInTheDocument();
    expect(spy).toHaveBeenCalledWith("ledger.errors", { scope: "project", id: "nightshift-desktop" });
    expect(spy).toHaveBeenCalledWith("ledger.phase_log", { projectId: "nightshift-desktop" });
    expect(spy).toHaveBeenCalledWith("ledger.weekly_report", { projectId: "nightshift-desktop", days: 7 });
  });
  it("shows an empty state", async () => {
    mount("empty");
    expect(await screen.findByText("No data yet")).toBeInTheDocument();
  });
  it("shows an error and retries", async () => {
    const spy = mount("failure");
    expect(await screen.findByText("Could not load ledger")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(spy.mock.calls.filter(([method]) => method === "ledger.summary")).toHaveLength(2));
  });
  it("switches scope and requests the entered ID", async () => {
    const spy = mount();
    const user = userEvent.setup();
    await screen.findByText("Working: 120 seconds");
    await user.click(screen.getByRole("combobox", { name: "Scope" }));
    await user.click(screen.getByRole("option", { name: "Night" }));
    await user.type(screen.getByRole("textbox", { name: "ID" }), "2026-01-01");
    await user.click(screen.getByRole("button", { name: "Show ledger" }));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("ledger.summary", { scope: "night", id: "2026-01-01" }));
    expect(spy).toHaveBeenCalledWith("ledger.phase_log", { nightDate: "2026-01-01" });
    expect(spy.mock.calls.filter(([method]) => method === "ledger.weekly_report")).toHaveLength(1);
    expect(screen.queryByText("Weekly top halt causes")).not.toBeInTheDocument();

    await user.click(screen.getByRole("combobox", { name: "Scope" }));
    await user.click(screen.getByRole("option", { name: "Phase" }));
    await user.type(screen.getByRole("textbox", { name: "ID" }), "phase-1");
    await user.click(screen.getByRole("button", { name: "Show ledger" }));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("ledger.phase_log", { phaseId: "phase-1" }));
    expect(spy.mock.calls.filter(([method]) => method === "ledger.weekly_report")).toHaveLength(1);
  });
});
