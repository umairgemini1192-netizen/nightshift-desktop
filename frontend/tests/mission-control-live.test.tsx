// ds-allow-hardcode: test fixtures (fake commit SHAs and durations), not styling.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { useAppStore } from "../src/app/store";
import { MockBridge } from "../src/bridge/mockBridge";
import type { PipelineLedgerOverview, PipelineStageSegmentItem, PipelineTaskItem } from "../src/bridge/types";
import MissionControlPage from "../src/modules/mission-control/Page";
import { LivePhaseCard } from "../src/modules/mission-control/LivePhaseCard";
import {
  buildLiveModel,
  circleChecks,
  formatDuration,
  pickLiveTask,
  typicalStageSeconds,
  worktreeActivity,
} from "../src/modules/mission-control/liveModel";

const STAGES = ["PLAN", "CODE", "REVIEW", "MERGE"] as const;

function task(
  id: string,
  statuses: Array<"done" | "running" | "pending" | "failed" | "blocked">,
  attempts: Array<[string, number]> = [],
  extra: Partial<PipelineTaskItem> = {},
): PipelineTaskItem {
  return {
    id,
    phaseId: id,
    title: `Task ${id}`,
    branch: `feat/${id}`,
    status: "running",
    riskClass: "ui_cosmetic",
    prNumber: null,
    headSha: "",
    contractSha256: "",
    contributingProviders: [],
    reviewerProvider: null,
    maturity: "Implemented",
    stages: STAGES.map((s, i) => ({ id: s, label: s.toLowerCase(), role: "r", executor: "AI", status: statuses[i] })),
    evidence: [],
    tokensEstimate: 0,
    ciMinutesEstimate: 0,
    costUsdEstimate: 0,
    wallSeconds: 0,
    attempts: attempts.map(([stage, wallSeconds], i) => ({
      id: i,
      stage,
      role: "r",
      engineId: `eng-${stage.toLowerCase()}`,
      provider: "p",
      outcome: "ok",
      wallSeconds,
      decisionReason: "",
      outputRef: "",
    })),
    ...extra,
  };
}

describe("live model", () => {
  it("uses the median of past tasks per stage and skips the live task itself", () => {
    const history = [
      task("a", ["done", "done", "done", "done"], [["CODE", 100], ["CODE", 20], ["REVIEW", 60]]),
      task("b", ["done", "done", "done", "done"], [["CODE", 300], ["REVIEW", 30]]),
      task("c", ["done", "done", "done", "done"], [["CODE", 60]]),
      task("live", ["done", "running", "pending", "pending"], [["CODE", 9999]]),
    ];
    expect(typicalStageSeconds(history, "live")).toEqual({ CODE: 120, REVIEW: 45 });
  });

  it("works out elapsed, time left and the current step for the running stage", () => {
    const now = Date.parse("2026-12-05T03:00:00Z");
    const live = task("live", ["done", "running", "pending", "pending"], [["PLAN", 40]], {
      stageStartedAt: "2026-12-05T02:59:00Z",
    });
    const history = [task("old", ["done", "done", "done", "done"], [["CODE", 300], ["REVIEW", 120]])];
    const model = buildLiveModel(live, history, now);
    expect(model.currentIndex).toBe(2);
    expect(model.doneCount).toBe(1);
    expect(model.runningSeconds).toBe(60);
    expect(model.steps[0].spentSeconds).toBe(40);
    expect(model.steps[1]).toMatchObject({ spentSeconds: 60, remainingSeconds: 240, engine: "AI" });
    // 240 left on CODE + 120 typical REVIEW; MERGE has no history so the total is a lower bound.
    expect(model.timeLeftSeconds).toBe(360);
    expect(model.timeLeftComplete).toBe(false);
  });

  it("reports no time left estimate until there is any history", () => {
    const model = buildLiveModel(task("x", ["running", "pending", "pending", "pending"]), [], Date.now());
    expect(model.timeLeftSeconds).toBeNull();
    expect(model.currentIndex).toBe(1);
  });

  it("formats durations and picks the running task first", () => {
    expect(formatDuration(45)).toBe("45s"); // ds-allow-hardcode: duration text, not a motion value
    expect(formatDuration(245)).toBe("4m 05s"); // ds-allow-hardcode: duration text, not a motion value
    expect(formatDuration(4320)).toBe("1h 12m"); // ds-allow-hardcode: duration text, not a motion value
    expect(formatDuration(null)).toBe("--");
    const parked = task("p", ["done", "failed", "pending", "pending"]);
    const running = task("r", ["done", "running", "pending", "pending"]);
    expect(pickLiveTask([parked, running])?.id).toBe("r");
    expect(pickLiveTask([])).toBeNull();
  });

  it("follows the phase the hero card shows, so both panels describe the same phase", () => {
    const other = task("other", ["done", "running", "pending", "pending"]);
    const current = task("current", ["done", "done", "pending", "pending"], [], { phaseId: "p-current" });
    expect(pickLiveTask([other, current], "p-current")?.id).toBe("current");
    // No current phase, or no task for it: fall back to the running task.
    expect(pickLiveTask([other, current], null)?.id).toBe("other");
    expect(pickLiveTask([other, current], "p-missing")?.id).toBe("other");
  });

  it("keeps the newest CircleCI result per job", () => {
    const t = task("c", ["done", "done", "running", "pending"], [], {
      evidence: [
        { id: 1, kind: "ci_check", source: "circleci:desktop-frontend", commitSha: "a", durationSeconds: 1, verified: false, rejectionReason: "red" },
        { id: 2, kind: "screenshot", source: "playwright", commitSha: "a", durationSeconds: 1, verified: true, rejectionReason: "" },
        { id: 3, kind: "ci_check", source: "circleci:desktop-frontend", commitSha: "b", durationSeconds: 1, verified: true, rejectionReason: "" },
      ],
    });
    expect(circleChecks(t)).toEqual([{ job: "desktop-frontend", verified: true, reason: "" }]);
  });

  it("keeps a failed summary for its own attempt but drops it after a successful retry", () => {
    const row = (id: number, source: string, verified: boolean, reason = "") => ({
      id, kind: "ci_check", source, commitSha: "a", durationSeconds: 1, verified, rejectionReason: reason,
    });
    const failed = task("s", ["done", "done", "running", "pending"], [], {
      evidence: [row(1, "circleci:desktop-backend", true), row(2, "circleci:summary", false, "missing_required_job")],
    });
    expect(circleChecks(failed)).toEqual([
      { job: "desktop-backend", verified: true, reason: "" },
      { job: "summary", verified: false, reason: "missing_required_job" },
    ]);
    const retried = task("s", ["done", "done", "running", "pending"], [], {
      evidence: [
        row(1, "circleci:desktop-backend", true),
        row(2, "circleci:summary", false, "missing_required_job"),
        row(3, "circleci:desktop-backend", true),
        row(4, "circleci:desktop-frontend", true),
      ],
    });
    expect(circleChecks(retried).every((c) => c.verified)).toBe(true);
    expect(circleChecks(retried).map((c) => c.job)).toEqual(["desktop-backend", "desktop-frontend"]);
  });

  it("only counts CircleCI results for the task's current head", () => {
    const evidence = [
      { id: 1, kind: "ci_check", source: "circleci:desktop-frontend", commitSha: "abc1234", durationSeconds: 1, verified: true, rejectionReason: "" },
    ];
    // Head moved to a new commit: the old pass must not show as done.
    const moved = task("h", ["done", "done", "running", "pending"], [], { headSha: "def5678901234567", evidence });
    expect(circleChecks(moved)).toEqual([]);
    // Same commit, long id on the task and short id in evidence.
    const same = task("h", ["done", "done", "running", "pending"], [], { headSha: "abc1234567890abc", evidence });
    expect(circleChecks(same)).toEqual([{ job: "desktop-frontend", verified: true, reason: "" }]);
  });
});

describe("Live steps card with partial timing history", () => {
  it("shows time left as a lower bound and no finish time", () => {
    const live = task("p9", ["done", "running", "pending", "pending"], [], {
      stageStartedAt: new Date(Date.now() - 10000).toISOString(),
    });
    const history = [task("old", ["done", "done", "done", "done"], [["CODE", 600]])];
    render(<LivePhaseCard task={live} history={history} nowMs={Date.now()} />);
    const left = screen.getByText("Time left").parentElement!;
    expect(left).toHaveTextContent(/at least/);
    expect(left).toHaveTextContent("some steps have no timing yet");
    const doneBy = screen.getByText("Done by").parentElement!;
    expect(doneBy).toHaveTextContent("--");
    expect(doneBy).toHaveTextContent("shown once every step has timing");
  });

  it("learns every step's time from status history when only triage records attempts", () => {
    const live = task("p10", ["done", "running", "pending", "pending"], [], {
      stageStartedAt: new Date(Date.now() - 60000).toISOString(),
      stageSeconds: { PLAN: 30 },
    });
    const ids = live.stages.map((s) => s.id);
    const timed = Object.fromEntries(ids.map((id) => [id, 120]));
    const history = [task("old", ["done", "done", "done", "done"], [], { stageSeconds: timed })];
    const model = buildLiveModel(live, history, Date.now());
    expect(model.timeLeftComplete).toBe(true);
    expect(model.steps[0].spentSeconds).toBe(30);
    expect(model.steps[0].typicalSeconds).toBe(120);
    render(<LivePhaseCard task={live} history={history} nowMs={Date.now()} />);
    expect(screen.getByText("Done by").parentElement!).toHaveTextContent(/about \d\d:\d\d/);
  });

  it("counts a stage past tasks skipped (0 seconds) so the estimate can still complete", () => {
    const live = task("p11", ["done", "running", "pending", "pending"], [], {
      stageStartedAt: new Date(Date.now() - 1000).toISOString(),
    });
    const ids = live.stages.map((s) => s.id);
    const timed = Object.fromEntries(ids.map((id, i) => [id, i === ids.length - 1 ? 0 : 60]));
    const model = buildLiveModel(live, [task("old", ["done", "done", "done", "done"], [], { stageSeconds: timed })], Date.now());
    expect(model.steps[ids.length - 1].typicalSeconds).toBe(0);
    expect(model.timeLeftComplete).toBe(true);
  });

  it("keeps review and fix time out of the verifying clock, like the finished-stage history does", () => {
    const now = Date.parse("2026-12-05T03:00:00Z");
    const stage = (id: string, status: PipelineStageSegmentItem["status"]) => ({ id, label: id.toLowerCase(), role: "r", executor: "AI", status });
    const ids = ["MECHANICAL", "REVIEW", "GATES"];
    const live = task("v", [], [], {
      stages: [stage("MECHANICAL", "running"), stage("REVIEW", "pending"), stage("GATES", "pending")],
      stageStartedAt: "2026-12-05T02:52:00Z", // verifying for 8 minutes
      stageSeconds: { REVIEW: 360 }, // of which the review took 6
      openStageOperationSeconds: 360,
    });
    const old = task("old", [], [], {
      stages: ids.map((id) => stage(id, "done")),
      stageSeconds: { MECHANICAL: 240, REVIEW: 360, GATES: 0 },
    });
    const model = buildLiveModel(live, [old], now);
    expect(model.runningSeconds).toBe(120);
    expect(model.steps[0]).toMatchObject({ spentSeconds: 120, remainingSeconds: 120 });
    expect(model.steps[1].spentSeconds).toBe(360);
    // 2 minutes left on the checks; the review already took its usual time.
    expect(model.timeLeftSeconds).toBe(120);
    expect(model.timeLeftComplete).toBe(true);

    // Verifying again (the base moved): the earlier review was already split out of the history, so the
    // fresh checks clock is not reduced by it a second time.
    const again = { ...live, stageSeconds: { MECHANICAL: 240, REVIEW: 360 }, openStageOperationSeconds: 0,
      stageStartedAt: "2026-12-05T02:58:00Z" };
    expect(buildLiveModel(again, [old], now).steps[0].spentSeconds).toBe(360);
  });

  it("counts coding time from before a pause when working out time left", () => {
    const now = Date.parse("2026-12-05T03:00:00Z");
    const live = task("r", ["done", "running", "pending", "pending"], [], {
      stageStartedAt: "2026-12-05T02:58:00Z", // resumed 2 minutes ago
      stageSeconds: { CODE: 600 }, // 10 minutes coded before the pause
    });
    const old = task("old", ["done", "done", "done", "done"], [], { stageSeconds: { CODE: 900 } });
    const model = buildLiveModel(live, [old], now);
    expect(model.steps[1]).toMatchObject({ spentSeconds: 720, remainingSeconds: 180 });
  });

  it("titles the card with a real middle dot, not a mis-encoded one", () => {
    const live = task("p9", ["done", "running", "pending", "pending"]);
    const { container } = render(<LivePhaseCard task={live} history={[]} nowMs={Date.now()} />);
    expect(screen.getByText(`Live steps · ${live.title}`)).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/Â|Ã|â€/);
  });
});

describe("Files changed so far on the running step", () => {
  const now = Date.parse("2026-12-05T13:00:00Z");
  const running = (extra: Partial<PipelineTaskItem>) =>
    task("live", ["done", "running", "pending", "pending"], [], { status: "RUNNING", idleLimitSeconds: 1200, ...extra });

  it("shows the file count and when the last change happened", () => {
    const live = running({ worktreeFilesChanged: 6, worktreeLastChangeAt: "2026-12-05T12:55:00Z" });
    expect(worktreeActivity(live, now)).toEqual({
      text: expect.stringMatching(/^6 files changed · last change \d\d:\d\d, 5m 00s ago$/), // ds-allow-hardcode: duration text, not a motion value
      stale: false,
    });
    render(<LivePhaseCard task={live} history={[]} nowMs={now} />);
    const line = screen.getByTestId("worktree-activity");
    expect(line).toHaveAttribute("data-stale", "false");
    const step = line.closest("li");
    expect(step).toHaveAttribute("data-status", "running");
  });

  it("warns when nothing changed for the watchdog's idle limit, whatever the CPU does", () => {
    const live = running({ worktreeFilesChanged: 7, worktreeLastChangeAt: "2026-12-05T12:11:00Z" });
    expect(worktreeActivity(live, now)).toEqual({ text: "7 files changed · no changes for 49m 00s", stale: true }); // ds-allow-hardcode: duration text, not a motion value
    render(<LivePhaseCard task={live} history={[]} nowMs={now} />);
    expect(screen.getByTestId("worktree-activity")).toHaveAttribute("data-stale", "true");
  });

  it("says no files changed yet, and shows nothing when the folder can't be read or the task isn't coding", () => {
    expect(worktreeActivity(running({ worktreeFilesChanged: 0, worktreeLastChangeAt: null }), now)).toEqual({
      text: "No files changed yet",
      stale: false,
    });
    expect(worktreeActivity(running({ worktreeFilesChanged: 1, worktreeLastChangeAt: null }), now)?.text).toBe("1 file changed");
    expect(worktreeActivity(running({ worktreeFilesChanged: null }), now)).toBeNull();
    expect(worktreeActivity(running({ status: "REVIEWING", worktreeFilesChanged: 3 }), now)).toBeNull();
    render(<LivePhaseCard task={running({ worktreeFilesChanged: null })} history={[]} nowMs={now} />);
    expect(screen.queryByTestId("worktree-activity")).toBeNull();
  });
});

describe("Mission Control project switching", () => {
  const SUMMARY = {
    acceptedChanges30d: 0,
    costPerAcceptedUsdEst: 0,
    regressionRatePct: 0,
    goldSavedTasks: 0,
    freeOnlyMode: true,
    monthlyBudget: { spentUsdEst: 0, capUsdEst: 0, monthLabel: "", isEstimate: true },
    tonightBudget: {
      freeOnlyMode: true, spentUsdEst: 0, capUsdEst: 0, invocations: 0, maxInvocations: 0,
      wallHours: 0, maxHours: 0, displayLine: "", isEstimate: true,
    },
    isEstimate: true,
  };
  const overviewWith = (id: string, pr: number): PipelineLedgerOverview =>
    ({
      summary: SUMMARY,
      activeTasks: [task(id, ["done", "done", "running", "pending"], [], { prNumber: pr, title: `Task ${id}` })],
      taskLedger: [],
      modelScores: [],
      stageMaturity: [],
      releaseVerifications: [],
    }) as unknown as PipelineLedgerOverview;

  function deferred<T>() {
    let resolve!: (v: T) => void;
    let reject!: (e: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  function setup(overviewFor: (projectId: string | undefined, call: number) => Promise<PipelineLedgerOverview>) {
    const bridge = new MockBridge("idle");
    const original = bridge.call.bind(bridge);
    const calls: Record<string, number> = {};
    vi.spyOn(bridge, "call").mockImplementation(((method: string, params?: { projectId?: string }) => {
      if (method === "pipeline_ledger.getOverview") {
        const key = params?.projectId ?? "";
        calls[key] = (calls[key] ?? 0) + 1;
        return overviewFor(params?.projectId, calls[key]);
      }
      return original(method as never, params as never);
    }) as typeof bridge.call);
    const projects = [
      { id: "a", name: "A", repo: "owner/a" },
      { id: "b", name: "B", repo: "owner/b" },
    ];
    const select = (activeProjectId: string) =>
      useAppStore.setState({ bridge, toasts: [], snapshot: { ...useAppStore.getState().snapshot, activeProjectId, projects } });
    select("a");
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);
    return { select };
  }

  const prLink = (n: number) => screen.queryByRole("link", { name: new RegExp(`Pull request.*#${n}`) });

  it("shows nothing from the first project while a slow second project loads, then the second project's own data", async () => {
    const slow = deferred<PipelineLedgerOverview>();
    const { select } = setup((id) => (id === "b" ? slow.promise : Promise.resolve(overviewWith("ta", 11))));
    expect(await screen.findByRole("link", { name: /Pull request.*#11/ })).toHaveAttribute("href", "https://github.com/owner/a/pull/11");

    act(() => select("b"));
    await waitFor(() => expect(prLink(11)).toBeNull());
    expect(screen.queryByTestId("delivery-repo")).toBeNull();

    await act(async () => slow.resolve(overviewWith("tb", 22)));
    expect(await screen.findByRole("link", { name: /Pull request.*#22/ })).toHaveAttribute("href", "https://github.com/owner/b/pull/22");
    expect(prLink(11)).toBeNull();
  });

  it("shows nothing from the first project when the second project fails to load", async () => {
    const { select } = setup((id) => (id === "b" ? Promise.reject(new Error("offline")) : Promise.resolve(overviewWith("ta", 11))));
    expect(await screen.findByRole("link", { name: /Pull request.*#11/ })).toBeInTheDocument();

    act(() => select("b"));
    await waitFor(() => expect(prLink(11)).toBeNull());
    expect(screen.queryByTestId("delivery-repo")).toBeNull();
    expect(screen.queryByRole("link", { name: /owner\/a/ })).toBeNull();
  });

  it("ignores a late answer for the project that is no longer selected", async () => {
    const lateA = deferred<PipelineLedgerOverview>();
    const { select } = setup((id, call) => {
      if (id === "a") return call === 1 ? lateA.promise : Promise.resolve(overviewWith("ta", 11));
      return Promise.resolve(overviewWith("tb", 22));
    });
    act(() => select("b"));
    expect(await screen.findByRole("link", { name: /Pull request.*#22/ })).toHaveAttribute("href", "https://github.com/owner/b/pull/22");

    await act(async () => lateA.resolve(overviewWith("ta", 11)));
    expect(screen.getByRole("link", { name: /Pull request.*#22/ })).toBeInTheDocument();
    expect(prLink(11)).toBeNull();
  });
});

describe("Mission Control live dashboard", () => {
  it("shows live steps, the step ring, the council, delivery links, downloads and scores", async () => {
    const bridge = new MockBridge("idle");
    const original = bridge.call.bind(bridge);
    const live = task("p18", ["done", "done", "running", "pending"], [["CODE", 290]], {
      title: "Widget: live battery and KPIs",
      prNumber: 41,
      reviewerProvider: "openai",
      stageStartedAt: new Date(Date.now() - 30000).toISOString(),
      headSha: "d".repeat(40),
      // No resolved requirements: the passing job is shown as reported, but CI is never called complete.
      evidence: [
        { id: 1, kind: "ci_check", source: "circleci:desktop-backend", commitSha: "d".repeat(40), durationSeconds: 1, verified: true, rejectionReason: "" },
      ],
      // What the engine's CI watcher recorded for this exact repository and head while CI was failing.
      ciObservations: [
        {
          repo: "owner/app", headSha: "d".repeat(40), observedSha: "d".repeat(40), provider: "circleci",
          job: "desktop-frontend", status: "failed", detailsUrl: "https://app.circleci.com/pipelines/github/owner/app/9/workflows/w/jobs/5",
          buildId: "5", note: "", observedAt: "2026-12-05T04:00:00Z",
        },
      ],
    });
    const overview: Partial<PipelineLedgerOverview> = {
      summary: {
        acceptedChanges30d: 14,
        costPerAcceptedUsdEst: 0.14,
        regressionRatePct: 3.2,
        goldSavedTasks: 9,
        freeOnlyMode: true,
        monthlyBudget: { spentUsdEst: 0, capUsdEst: 0, monthLabel: "", isEstimate: true },
        tonightBudget: {
          freeOnlyMode: true, spentUsdEst: 0, capUsdEst: 0, invocations: 0, maxInvocations: 0,
          wallHours: 0, maxHours: 0, displayLine: "", isEstimate: true,
        },
        isEstimate: true,
      },
      activeTasks: [live],
      taskLedger: [task("old", ["done", "done", "done", "done"], [["REVIEW", 120], ["MERGE", 30]])],
      releaseVerifications: [
        { tag: "v1.2.0", repo: "owner/app", mergeSha: "abc", smokeStatus: "passed", smokeDetail: "" },
      ],
    };
    vi.spyOn(bridge, "call").mockImplementation(((method: string, params?: unknown) => {
      if (method === "pipeline_ledger.getOverview") return Promise.resolve(overview);
      return original(method as never, params as never);
    }) as typeof bridge.call);
    useAppStore.setState({
      bridge,
      toasts: [],
      snapshot: {
        ...useAppStore.getState().snapshot,
        activeProjectId: "proj",
        projects: [{ id: "proj", name: "Proj", repo: "owner/app" }],
      },
    });
    render(<MemoryRouter><MissionControlPage /></MemoryRouter>);

    const ring = await screen.findByRole("progressbar", { name: "Phase steps" });
    expect(ring).toHaveAttribute("aria-valuenow", "2");
    expect(ring).toHaveAttribute("aria-valuetext", "Step 3 of 4: review");

    const steps = screen.getAllByTestId("live-step");
    expect(steps).toHaveLength(4);
    expect(steps[1]).toHaveTextContent("Took 4m 50s"); // ds-allow-hardcode: duration text, not a motion value
    expect(steps[2]).toHaveAttribute("aria-current", "step");
    expect(steps[2]).toHaveTextContent(/so far, about .* left/);
    expect(steps[3]).toHaveTextContent("Usually 30s"); // ds-allow-hardcode: duration text, not a motion value
    // Every unfinished step has history, so a finish time is shown, labelled as an estimate.
    const doneBy = screen.getByText("Done by").parentElement!;
    expect(doneBy).toHaveTextContent(/about \d\d:\d\d/);
    expect(doneBy).toHaveTextContent("estimate, local time");

    expect(await screen.findAllByTestId("council-role")).toHaveLength(3);

    const pr = screen.getByRole("link", { name: /Pull request.*#41/ });
    expect(pr).toHaveAttribute("href", "https://github.com/owner/app/pull/41");
    expect(pr).toHaveAttribute("target", "_blank");
    // This fixture carries no resolved requirements, so CI must not be called complete from the rows alone.
    expect(screen.getByRole("link", { name: /CI: .*Required checks unknown/ })).toHaveAttribute(
      "href",
      "https://github.com/owner/app/pull/41/checks",
    );
    expect(screen.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "unknown_requirements");
    expect(screen.getAllByTestId("ci-check-row")[0]).toHaveTextContent("desktop-backend");
    // The watcher's reading of the failing job reaches the card, apart from the verified checks.
    const liveRow = within(screen.getByTestId("ci-live")).getByTestId("ci-live-row");
    expect(liveRow).toHaveAttribute("data-state", "failed");
    expect(liveRow).toHaveTextContent("desktop-frontend");
    expect(liveRow).toHaveTextContent("Reported failing");
    expect(screen.getByTestId("ci-pre-merge")).toHaveAttribute("data-status", "unknown_requirements");

    const release = screen.getByTestId("latest-release");
    expect(within(release).getByText("v1.2.0")).toBeInTheDocument();
    expect(within(release).getByRole("link", { name: /Open this release on GitHub/ })).toHaveAttribute(
      "href",
      "https://github.com/owner/app/releases/tag/v1.2.0",
    );
    expect(screen.getByRole("link", { name: /Open the checks on GitHub/ })).toBeInTheDocument();

    const scores = screen.getByTestId("scores-row");
    expect(within(scores).getByText("14")).toBeInTheDocument();
    expect(within(scores).getByText("3.2%")).toBeInTheDocument();
  });
});
