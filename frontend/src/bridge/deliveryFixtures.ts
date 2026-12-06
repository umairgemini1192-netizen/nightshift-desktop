import type { PipelineCiObservation, PipelineEvidenceItem, PipelineLedgerOverview, PipelineReleaseVerification, PipelineTaskItem } from "./types";

/**
 * Delivery states for the Mission Control delivery card, selected with ?delivery=<kind> in the MockBridge.
 * Commit ids are full 40-character ids because delivery claims compare whole ids.
 */
export const DELIVERY_KINDS = [
  "partial",
  "complete",
  "failed",
  "stale",
  "unknown",
  "merged",
  "github-actions",
  "release-verified",
  "release-unverified",
  "empty-requirements",
  "live-failed",
  "live-unavailable",
  "live-wrong-commit",
  "live-new-head",
  "live-other-repo",
] as const;
export type DeliveryKind = (typeof DELIVERY_KINDS)[number];

export const HEAD_SHA = "8c2f41a9e0b14d7a3c5e6f708192a3b4c5d6e7f8";
export const OLD_SHA = "1111111111111111111111111111111111111111";
export const MERGE_SHA = "2c9d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d";
const JOBS = ["desktop-gates", "desktop-backend", "desktop-frontend"];
const CIRCLE_JOB_URL = "https://app.circleci.com/pipelines/github/owner/app/12/workflows/w1/jobs/301";
const GHA_JOB_URL = "https://github.com/owner/app/actions/runs/777/job/9001";

/** The repository the MockBridge's active project reports; live readings must name it exactly. */
export const LIVE_REPO = "owner/nightshift-desktop";

function live(job: string, status: string, over: Partial<PipelineCiObservation> = {}): PipelineCiObservation {
  return {
    repo: LIVE_REPO,
    headSha: HEAD_SHA,
    observedSha: HEAD_SHA,
    provider: "circleci",
    job,
    status,
    detailsUrl: CIRCLE_JOB_URL,
    buildId: "301",
    note: "",
    observedAt: "2026-12-05T04:00:00Z",
    ...over,
  };
}

let nextId = 100;

function row(job: string, over: Partial<PipelineEvidenceItem> = {}, sha: string = HEAD_SHA): PipelineEvidenceItem {
  return {
    id: nextId++,
    kind: "ci_check",
    source: `circleci:${job}`,
    commitSha: sha,
    durationSeconds: 42,
    verified: true,
    rejectionReason: "",
    buildId: "301",
    jobStatus: "success",
    provider: "circleci",
    detailsUrl: CIRCLE_JOB_URL,
    artifacts: [],
    ...over,
  };
}

const running = (job: string) => row(job, { verified: false, jobStatus: "running", rejectionReason: "ci_job_failed" });
const failed = (job: string) => row(job, { verified: false, jobStatus: "failed", rejectionReason: "ci_job_failed" });

function release(over: Partial<PipelineReleaseVerification>): PipelineReleaseVerification {
  return {
    tag: "v1.2.0",
    repo: "owner/app",
    taskId: "p8f-t01",
    mergeSha: MERGE_SHA,
    previousGoodTag: null,
    smokeStatus: "passed",
    smokeDetail: "NightShift.exe --self-test returned OK.",
    verifiedAt: "2026-12-05T04:10:00Z",
    rolledBackAt: null,
    ...over,
  };
}

export function applyDeliveryFixture(overview: PipelineLedgerOverview, kind: string): void {
  const task: PipelineTaskItem | undefined = overview.activeTasks[0];
  if (!task || !(DELIVERY_KINDS as readonly string[]).includes(kind)) return;
  task.headSha = HEAD_SHA;
  task.mergeSha = "";
  task.status = "VERIFYING";
  task.ciProvider = "circleci";
  task.ciRequirements = { jobs: JOBS, source: "project" };
  task.evidence = [];
  task.ciObservations = [];
  const k = kind as DeliveryKind;

  if (k === "partial") {
    task.evidence = [row("desktop-gates"), running("desktop-backend")];
  } else if (k === "complete") {
    task.evidence = [
      row("desktop-gates"),
      row("desktop-backend"),
      row("desktop-frontend", {
        artifacts: [{ path: "screenshots.zip", sizeBytes: 2048, buildId: "301", url: "https://circleci.com/api/v1.1/project/x/301/artifacts/0/screenshots.zip", scope: "job" }],
      }),
    ];
  } else if (k === "failed") {
    task.evidence = [row("desktop-gates"), failed("desktop-backend"), running("desktop-frontend")];
  } else if (k === "stale") {
    task.evidence = JOBS.map((job) => row(job, {}, OLD_SHA));
  } else if (k === "unknown") {
    task.ciProvider = "unknown";
    task.ciRequirements = { jobs: [], source: "unknown" };
    // Evidence that does not name its provider: the card must say the provider is not identified.
    task.evidence = [row("desktop-gates", { provider: "", detailsUrl: "" })];
  } else if (k === "merged") {
    task.status = "MERGED";
    task.mergeSha = MERGE_SHA;
    task.evidence = [
      ...JOBS.map((job) => row(job)),
      row("desktop-gates", { kind: "post_merge_ci", buildId: "410", detailsUrl: CIRCLE_JOB_URL }, MERGE_SHA),
      row("desktop-backend", { kind: "post_merge_ci", buildId: "411" }, MERGE_SHA),
      // A newer row for another commit must not be taken as this task's merge result.
      row("desktop-frontend", { kind: "post_merge_ci", buildId: "412" }, OLD_SHA),
    ];
  } else if (k === "github-actions") {
    task.ciProvider = "github_actions";
    const gha = (job: string, over: Partial<PipelineEvidenceItem> = {}) =>
      row(job, { provider: "github_actions", detailsUrl: GHA_JOB_URL, buildId: "9001", workflowRunId: "777", workflowRunJobCount: 1, ...over });
    task.evidence = [
      gha("desktop-gates", {
        artifacts: [{ path: "report.zip", sizeBytes: 512, buildId: "workflow-run:777", url: "https://github.com/owner/app/actions/runs/777/artifacts/1", scope: "workflow_run" }],
      }),
      gha("desktop-backend", {
        // The artifact belongs to a different workflow run, so no link is offered.
        artifacts: [{ path: "report.zip", sizeBytes: 512, buildId: "workflow-run:555", url: "https://github.com/owner/app/actions/runs/555/artifacts/1", scope: "workflow_run" }],
      }),
      gha("desktop-frontend"),
    ];
  } else if (k === "release-verified") {
    task.status = "RELEASED";
    task.mergeSha = MERGE_SHA;
    task.evidence = JOBS.map((job) => row(job));
    overview.releaseVerifications = [release({ artifactSha256: "a".repeat(64), assetNames: ["NightShift-Setup.exe"] })];
  } else if (k === "empty-requirements") {
    // An explicitly empty list: the gate fails closed, so nothing may read as complete.
    task.ciRequirements = { jobs: [], source: "empty" };
    task.evidence = [row("desktop-gates")];
  } else if (k === "live-failed") {
    // Failed CI: the engine records no gate evidence yet, but the watcher's readings reach the card.
    task.ciObservations = [
      live("desktop-gates", "success"),
      live("desktop-backend", "failed"),
      live("desktop-frontend", "queued"),
    ];
  } else if (k === "live-unavailable") {
    task.ciObservations = [live("", "unavailable", { provider: "", detailsUrl: "", note: "Could not read CI results: RuntimeError" })];
  } else if (k === "live-wrong-commit") {
    task.ciObservations = [live("desktop-gates", "success", { observedSha: OLD_SHA }), live("desktop-backend", "running")];
  } else if (k === "live-new-head") {
    // Readings exist only for an earlier head, and the watch noted the head moving.
    task.ciObservations = [
      live("desktop-gates", "success", { headSha: OLD_SHA, observedSha: OLD_SHA }),
      live("", "head_changed", { headSha: OLD_SHA, observedSha: HEAD_SHA, provider: "", detailsUrl: "", note: "The pull request head changed while CI and review were running." }),
    ];
  } else if (k === "live-other-repo") {
    task.ciObservations = [live("desktop-gates", "success", { repo: "owner/other-repo" })];
  } else if (k === "release-unverified") {
    task.status = "MERGED";
    task.mergeSha = MERGE_SHA;
    task.evidence = JOBS.map((job) => row(job));
    overview.releaseVerifications = [release({ artifactSha256: "", assetNames: [] })];
  }
}
