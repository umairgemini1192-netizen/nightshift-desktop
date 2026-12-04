import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { PipelineTaskItem } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";

function task(id: string, title: string, running: boolean): PipelineTaskItem {
  return {
    id,
    phaseId: id,
    title,
    branch: `feat/${id}`,
    status: running ? "running" : "parked",
    riskClass: "low",
    headSha: "",
    contractSha256: "abc",
    contributingProviders: [],
    reviewerProvider: null,
    maturity: "Learning - first run",
    stages: [
      { id: "s1", label: "Plan", executor: "agy", status: "done" },
      { id: "s2", label: "Build", executor: "agy", status: running ? "running" : "failed" },
      { id: "s3", label: "Test", executor: "agy", status: "pending" },
    ],
    evidence: [],
    tokensEstimate: 0,
    ciMinutesEstimate: 0,
    costUsdEstimate: 0,
    wallSeconds: 0,
    attempts: [],
  } as unknown as PipelineTaskItem;
}

describe("Active Pipeline shows only the running task open", () => {
  it("folds parked tasks to one line and opens them on tap", async () => {
    const user = userEvent.setup();
    const bridge = new MockBridge("idle");
    const original = bridge.call.bind(bridge);
    vi.spyOn(bridge, "call").mockImplementation(((method: string, params?: unknown) => {
      if (method === "pipeline_ledger.getOverview") {
        return Promise.resolve({ activeTasks: [task("p18", "Live widget", true), task("p19", "Old duplicate", false)] });
      }
      return original(method as never, params as never);
    }) as typeof bridge.call);
    useAppStore.setState({ bridge, toasts: [] });
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);

    const rows = await screen.findAllByTestId("pipeline-task");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByRole("progressbar", { name: /p18/ })).toBeInTheDocument();
    expect(within(rows[1]).queryByRole("progressbar")).toBeNull();
    expect(within(rows[1]).getByText("1/3")).toBeInTheDocument();

    const toggle = within(rows[1]).getByRole("button", { name: /Old duplicate/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    expect(within(rows[1]).getByRole("progressbar", { name: /p19/ })).toBeInTheDocument();
    await user.click(within(rows[0]).getByRole("button", { name: /Live widget/ }));
    expect(within(rows[0]).queryByRole("progressbar")).toBeNull();
  });
});
