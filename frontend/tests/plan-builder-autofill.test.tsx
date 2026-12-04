import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { PlanPhase } from "../src/bridge/types";
import PlanBuilderPage from "../src/modules/plan-builder/Page";
import {
  guessDependencies,
  guessFromPrompt,
  guessLadder,
  guessTimeout,
  summaryLine,
} from "../src/modules/plan-builder/planAutofill";

function phase(id: string, extra: Partial<PlanPhase> = {}): PlanPhase {
  return {
    id,
    title: `Phase ${id}`,
    branch: `feat/${id}`,
    prompt: "",
    depends_on: [],
    ladder: "backend",
    timeout_minutes: 90,
    auto_merge: true,
    release_after_merge: false,
    ...extra,
  };
}

describe("filling a phase from its prompt", () => {
  it("takes the title from the first line and builds a branch from it", () => {
    const p = phase("p18");
    const guess = guessFromPrompt("## Widget: live battery and KPIs without tapping\nMore detail here.", p, [phase("p17"), p]);
    expect(guess.title).toBe("Phase 18: Widget: live battery and KPIs without tapping");
    expect(guess.branch).toBe("feat/p18-widget-live-battery-kpis-without");
    expect(guess.ladder).toBe("ui");
    expect(guess.depends_on).toEqual(["p17"]);
  });

  it("keeps the placeholders while the prompt is empty", () => {
    const p = phase("p4", { ladder: "docs", timeout_minutes: 30 });
    expect(guessFromPrompt("   ", p, [p])).toMatchObject({
      title: "Phase 4: New Feature",
      branch: "feat/p4",
      ladder: "docs",
      timeout_minutes: 30,
      depends_on: [],
    });
  });

  it("cuts a long first line at a word", () => {
    const line = summaryLine("Rework the whole settings area so that every option is grouped by topic and searchable from one box");
    expect(line.length).toBeLessThanOrEqual(65);
    expect(line.endsWith("…")).toBe(true);
  });

  it("picks the ladder from what the prompt is about", () => {
    expect(guessLadder("CircleCI is failing on the frontend job")).toBe("ci_fix");
    expect(guessLadder("Encrypt the stored sign-in credentials")).toBe("review");
    expect(guessLadder("Update the README with install steps")).toBe("docs");
    expect(guessLadder("Make the dashboard card layout tighter")).toBe("ui");
    expect(guessLadder("Add retry with backoff to the sync worker")).toBe("backend");
  });

  it("gives longer prompts more time", () => {
    expect(guessTimeout("Fix a small typo in the footer")).toBe(45);
    expect(guessTimeout("Add a field")).toBe(60);
    expect(guessTimeout("x".repeat(500))).toBe(90);
    expect(guessTimeout(["Do these:", "- a", "- b", "- c", "- d"].join("\n"))).toBe(120);
    expect(guessTimeout("y".repeat(3000))).toBe(150);
  });

  it("uses phases named in the prompt, else the one before it, and skips retired ones", () => {
    const list = [phase("p1"), phase("p2", { retired_at: "2026-12-01" }), phase("p3")];
    expect(guessDependencies("Build on p1 once it is merged", "p3", list)).toEqual(["p1"]);
    expect(guessDependencies("No mention", "p3", list)).toEqual(["p1"]);
    expect(guessDependencies("Needs p99 and p3", "p3", list)).toEqual(["p1"]);
  });
});

async function addPhase(user: ReturnType<typeof userEvent.setup>) {
  await screen.findByText(/Foundation & Schema Migrations/i);
  await user.click(screen.getByRole("button", { name: "Add phase" }));
  await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Add phase" }));
  return (await screen.findByLabelText("Title")) as HTMLInputElement;
}

describe("Plan Builder fills the details from the prompt", () => {
  it("only needs a prompt; details follow it until the owner edits one", async () => {
    const user = userEvent.setup();
    useAppStore.setState({ bridge: new MockBridge("idle") });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    const title = await addPhase(user);
    const prompt = screen.getByLabelText("What should this phase do?");

    await user.click(prompt);
    await user.paste("Fix the dashboard button spacing");
    await waitFor(() => expect(title.value).toMatch(/^Phase \d+: Fix the dashboard button spacing$/));
    const branch = screen.getByLabelText("Git branch") as HTMLInputElement;
    expect(branch.value).toMatch(/^feat\/p\d+-fix-dashboard-button-spacing$/);
    expect(screen.getByTestId("autofill-summary")).toHaveTextContent("Filled from the prompt:");
    expect(screen.getByTestId("autofill-summary")).toHaveTextContent("ladder: ui");

    // The owner sets the branch by hand: later prompt edits leave it alone but still update the title.
    await user.clear(branch);
    await user.type(branch, "feat/my-branch");
    await user.click(prompt);
    await user.paste(" and the card gaps");
    await waitFor(() => expect(title.value).toMatch(/card gaps$/));
    expect((screen.getByLabelText("Git branch") as HTMLInputElement).value).toBe("feat/my-branch");

    // Fill from prompt makes every detail follow the prompt again.
    await user.click(screen.getByRole("button", { name: "Fill from prompt" }));
    expect((screen.getByLabelText("Git branch") as HTMLInputElement).value).toMatch(/^feat\/p\d+-fix-dashboard-button-spacing/);
  });

  it("does not rewrite a saved phase's details when its prompt is edited", async () => {
    const user = userEvent.setup();
    useAppStore.setState({ bridge: new MockBridge("idle") });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    const title = (await screen.findByLabelText("Title")) as HTMLInputElement;
    const before = title.value;
    await user.click(screen.getByLabelText("What should this phase do?"));
    await user.paste(" Also add an index.");
    expect(title.value).toBe(before);
    expect(screen.getByTestId("autofill-summary")).toHaveTextContent("Details:");
  });
});

describe("Plan Builder shows that a run is going", () => {
  it("swaps Start run for the run status, Pause and Open Mission Control after starting", async () => {
    const user = userEvent.setup();
    const bridge = new MockBridge("idle");
    useAppStore.setState({ bridge, snapshot: { ...useAppStore.getState().snapshot, runState: "idle" } });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);

    await user.click(screen.getByRole("button", { name: /Start run/i }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Start run" }));

    const status = await screen.findByTestId("run-in-progress");
    expect(status).toHaveTextContent("Run in progress");
    expect(screen.queryByRole("button", { name: /^Start run$/ })).toBeNull();
    expect(within(status).getByRole("button", { name: "Open Mission Control" })).toBeInTheDocument();

    await user.click(within(status).getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(screen.getByTestId("run-in-progress")).toHaveTextContent("Run paused"));
    expect(within(screen.getByTestId("run-in-progress")).getByRole("button", { name: "Resume" })).toBeInTheDocument();
  });

  it("resumes the plan that was started, and asks before leaving with unsaved edits", async () => {
    const user = userEvent.setup();
    const bridge = new MockBridge("idle");
    const calls: Array<[string, unknown]> = [];
    const original = bridge.call.bind(bridge);
    bridge.call = (async (method: string, payload?: unknown) => {
      calls.push([method, payload]);
      return original(method as never, payload as never);
    }) as typeof bridge.call;
    useAppStore.setState({ bridge, snapshot: { ...useAppStore.getState().snapshot, runState: "idle" } });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);

    await user.click(screen.getByRole("button", { name: /Start run/i }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Start run" }));
    const status = await screen.findByTestId("run-in-progress");
    await user.click(within(status).getByRole("button", { name: "Pause" }));
    await user.click(await within(screen.getByTestId("run-in-progress")).findByRole("button", { name: "Resume" }));

    const resume = calls.find(([method]) => method === "engine.resume");
    expect(resume).toBeDefined();
    expect((resume?.[1] as { planId?: string }).planId).toBeTruthy();

    // An unsaved edit makes Open Mission Control ask first; staying keeps the page.
    await user.click(screen.getByLabelText("What should this phase do?"));
    await user.paste(" Also add an index.");
    await user.click(within(screen.getByTestId("run-in-progress")).getByRole("button", { name: "Open Mission Control" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("Leave without saving?");
    await user.click(within(dialog).getByRole("button", { name: "Stay and keep editing" }));
    expect(screen.getByTestId("run-in-progress")).toBeInTheDocument();
  });

  it("saves unsaved edits before resuming, so the run uses what the owner sees", async () => {
    const user = userEvent.setup();
    const bridge = new MockBridge("idle");
    const calls: string[] = [];
    const original = bridge.call.bind(bridge);
    bridge.call = (async (method: string, payload?: unknown) => {
      calls.push(method);
      return original(method as never, payload as never);
    }) as typeof bridge.call;
    useAppStore.setState({ bridge, snapshot: { ...useAppStore.getState().snapshot, runState: "idle" } });
    render(<MemoryRouter><PlanBuilderPage /></MemoryRouter>);
    await screen.findByText(/Foundation & Schema Migrations/i);

    await user.click(screen.getByRole("button", { name: /Start run/i }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Start run" }));
    await user.click(within(await screen.findByTestId("run-in-progress")).getByRole("button", { name: "Pause" }));
    const resumeButton = await within(screen.getByTestId("run-in-progress")).findByRole("button", { name: "Resume" });

    await user.click(screen.getByLabelText("What should this phase do?"));
    await user.paste(" Also add an index.");
    calls.length = 0;
    await user.click(resumeButton);
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("Save your edits and resume?");
    expect(calls).not.toContain("engine.resume");

    await user.click(within(dialog).getByRole("button", { name: "Save and resume" }));
    await waitFor(() => expect(calls).toContain("engine.resume"));
    expect(calls.indexOf("plan.save")).toBeGreaterThanOrEqual(0);
    expect(calls.indexOf("plan.save")).toBeLessThan(calls.indexOf("engine.resume"));
  });
});
