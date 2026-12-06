import { describe, expect, it } from "vitest";
import type { PipelineEvidenceItem, PipelineTaskItem } from "../src/bridge/types";
import { buildCiSummary, safeProviderUrl, recordedReleaseFiles, sameFullSha } from "../src/modules/mission-control/deliveryModel";

const HEAD = "a".repeat(7) + "1".repeat(33);
const OTHER = "b".repeat(40);
const MERGE = "c".repeat(40);
let nextId = 1;

function ev(job: string, over: Partial<PipelineEvidenceItem> = {}): PipelineEvidenceItem {
  return {
    id: nextId++,
    kind: "ci_check",
    source: `circleci:${job}`,
    commitSha: HEAD,
    durationSeconds: 30,
    verified: true,
    rejectionReason: "",
    buildId: "101",
    jobStatus: "success",
    provider: "circleci",
    detailsUrl: `https://app.circleci.com/pipelines/github/o/r/1/workflows/w/jobs/101`,
    artifacts: [],
    ...over,
  };
}

function task(over: Partial<PipelineTaskItem> = {}): PipelineTaskItem {
  return {
    id: "t1",
    phaseId: "p1",
    title: "t",
    branch: "b",
    status: "VERIFYING",
    riskClass: "low",
    prNumber: 5,
    headSha: HEAD,
    contractSha256: "",
    contributingProviders: [],
    maturity: "Implemented",
    stages: [],
    evidence: [],
    ciRequirements: { jobs: ["gates", "backend", "frontend"], source: "project" },
    ciProvider: "circleci",
    tokensEstimate: 0,
    ciMinutesEstimate: 0,
    costUsdEstimate: 0,
    wallSeconds: 0,
    attempts: [],
    ...over,
  };
}

describe("buildCiSummary", () => {
  it("is not complete when one required job passed and others are missing", () => {
    const s = buildCiSummary(task({ evidence: [ev("gates")] }));
    expect(s.status).toBe("incomplete");
    expect(s.required.map((c) => c.state)).toEqual(["passed", "missing", "missing"]);
  });

  it("is complete only when every required job passed on the exact head", () => {
    const s = buildCiSummary(task({ evidence: [ev("gates"), ev("backend"), ev("frontend")] }));
    expect(s.status).toBe("complete");
  });

  it("separates queued/running, failed, skipped and unavailable", () => {
    const s = buildCiSummary(
      task({
        evidence: [
          ev("gates", { verified: false, jobStatus: "running", rejectionReason: "ci_job_failed" }),
          ev("backend", { verified: false, jobStatus: "failed", rejectionReason: "ci_job_failed" }),
          ev("frontend", { verified: false, jobStatus: "skipped", rejectionReason: "suspicious_zero_duration_check" }),
        ],
      }),
    );
    expect(s.required.map((c) => c.state)).toEqual(["running", "failed", "ineligible"]);
    expect(s.status).toBe("failed");
    expect(buildCiSummary(task({ evidence: [ev("gates")] }), true).status).toBe("unavailable");
  });

  it("treats results from an older commit as stale after the head changes", () => {
    const old = ev("gates", { commitSha: OTHER });
    const s = buildCiSummary(task({ evidence: [old, ev("backend"), ev("frontend")] }));
    expect(s.required[0].state).toBe("stale");
    expect(s.status).toBe("incomplete");
  });

  it("does not infer requirements from the rows that exist", () => {
    const s = buildCiSummary(task({ ciRequirements: { jobs: [], source: "unknown" }, evidence: [ev("gates")] }));
    expect(s.status).toBe("unknown_requirements");
    expect(s.extras.map((c) => c.job)).toEqual(["gates"]);
  });

  it("advertises only the evidence provider, not the project fallback for jobs with no evidence", () => {
    const gha = ev("gates", { provider: "github_actions", detailsUrl: "https://github.com/o/r/actions/runs/9/job/1" });
    // Fallback is circleci and two required jobs have no evidence, but the only evidence is GitHub Actions.
    const s = buildCiSummary(task({ ciProvider: "circleci", evidence: [gha] }));
    expect(s.providers).toEqual(["github_actions"]);
    // Evidence for an older commit does not establish the provider of the current head.
    const old = ev("gates", { provider: "github_actions", commitSha: OTHER });
    expect(buildCiSummary(task({ ciProvider: "circleci", evidence: [old] })).providers).toEqual(["circleci"]);
  });

  it("reports an unresolved provider and identifies GitHub Actions rows", () => {
    expect(buildCiSummary(task({ ciProvider: "unknown", evidence: [] })).providers).toEqual(["unknown"]);
    const gha = ev("gates", { provider: "github_actions", detailsUrl: "https://github.com/o/r/actions/runs/9/job/1" });
    expect(buildCiSummary(task({ evidence: [gha] })).providers).toEqual(["github_actions"]);
  });

  it("keeps post-merge checks apart from head checks", () => {
    const post = [
      ev("gates", { kind: "post_merge_ci", commitSha: MERGE }),
      ev("backend", { kind: "post_merge_ci", commitSha: MERGE }),
      ev("frontend", { kind: "post_merge_ci", commitSha: MERGE }),
    ];
    const s = buildCiSummary(task({ mergeSha: MERGE, evidence: [ev("gates"), ...post] }));
    expect(s.status).toBe("incomplete");
    expect(s.postMerge?.sha).toBe(MERGE);
    expect(s.postMerge?.status).toBe("complete");
  });

  it("scopes post-merge checks to the task's merge commit, not the newest evidence row", () => {
    const post = [
      ev("gates", { kind: "post_merge_ci", commitSha: MERGE }),
      // Newest row, but for another commit: it must not complete or replace the merge commit's results.
      ev("backend", { kind: "post_merge_ci", commitSha: OTHER }),
      ev("frontend", { kind: "post_merge_ci", commitSha: OTHER }),
    ];
    const s = buildCiSummary(task({ mergeSha: MERGE, evidence: post }));
    expect(s.postMerge?.sha).toBe(MERGE);
    expect(s.postMerge?.status).toBe("incomplete");
    expect(s.postMerge?.required.map((c) => c.state)).toEqual(["passed", "stale", "stale"]);
    // Without a recorded merge commit nothing is claimed for post-merge checks.
    const none = buildCiSummary(task({ mergeSha: "", evidence: post }));
    expect(none.postMerge?.status).toBe("no_head");
    expect(none.postMerge?.required.every((c) => c.state !== "passed")).toBe(true);
  });

  it("matches only full 40-character commit ids, never prefixes", () => {
    expect(sameFullSha(HEAD, HEAD.toUpperCase())).toBe(true);
    expect(sameFullSha(HEAD, HEAD.slice(0, 7))).toBe(false);
    expect(sameFullSha(HEAD.slice(0, 7), HEAD.slice(0, 7))).toBe(false);
    // A short evidence id that is a prefix of the head must not count as a pass.
    const s = buildCiSummary(task({ evidence: [ev("gates", { commitSha: HEAD.slice(0, 7) })] }));
    expect(s.required[0].state).toBe("stale");
    // A short head cannot establish anything.
    const shortHead = buildCiSummary(task({ headSha: HEAD.slice(0, 7), evidence: [ev("gates", { commitSha: HEAD.slice(0, 7) })] }));
    expect(shortHead.status).toBe("no_head");
  });

  it("requires the exact workflow run for a workflow-run artifact", () => {
    const art = (runId: string) => ({
      path: "r.zip",
      sizeBytes: 10,
      buildId: `workflow-run:${runId}`,
      url: "https://github.com/o/r/actions/runs/777/artifacts/1",
      scope: "workflow_run" as const,
    });
    const gha = (over: Partial<PipelineEvidenceItem>) =>
      ev("gates", { provider: "github_actions", buildId: "9001", workflowRunId: "777", workflowRunJobCount: 1, ...over });
    const kind = (item: PipelineEvidenceItem) => buildCiSummary(task({ evidence: [item] })).required[0].artifact.kind;
    expect(kind(gha({ artifacts: [art("777")] }))).toBe("verified");
    expect(kind(gha({ artifacts: [art("555")] }))).toBe("unverified");
    // No trusted run id recorded: a bare workflow-run prefix proves nothing.
    expect(kind(gha({ workflowRunId: "", artifacts: [art("777")] }))).toBe("unverified");
    // A run shared by several jobs cannot be tied to this job.
    expect(kind(gha({ workflowRunJobCount: 3, artifacts: [art("777")] }))).toBe("unverified");
  });

  it("lists release files only from recorded evidence and never builds a download link from them", () => {
    const release = {
      tag: "v1.0.0",
      repo: "o/r",
      taskId: "t1",
      mergeSha: MERGE,
      smokeStatus: "passed" as const,
      smokeDetail: "",
      artifactSha256: "f".repeat(64),
      assetNames: ["App-Setup.exe"],
    };
    const t = task({ mergeSha: MERGE });
    expect(recordedReleaseFiles(release, t)).toEqual(["App-Setup.exe"]);
    expect(recordedReleaseFiles({ ...release, smokeStatus: "failed" }, t)).toEqual([]);
    expect(recordedReleaseFiles({ ...release, artifactSha256: "" }, t)).toEqual([]);
    expect(recordedReleaseFiles({ ...release, assetNames: [] }, t)).toEqual([]);
    expect(recordedReleaseFiles({ ...release, mergeSha: MERGE.slice(0, 7) }, t)).toEqual([]);
    expect(recordedReleaseFiles(release, task({ mergeSha: OTHER }))).toEqual([]);
    expect(recordedReleaseFiles({ ...release, assetNames: ["../x.exe"] }, t)).toEqual([]);
  });

  it("offers an artifact link only for a passed job's own run on a trusted host", () => {
    const art = { path: "r.zip", sizeBytes: 10, buildId: "101", url: "https://circleci.com/api/x/r.zip" };
    const ok = buildCiSummary(task({ evidence: [ev("gates", { artifacts: [{ ...art, scope: "job" as const }] })] }));
    expect(ok.required[0].artifact.kind).toBe("verified");
    const other = buildCiSummary(task({ evidence: [ev("gates", { artifacts: [{ ...art, buildId: "999" }] })] }));
    expect(other.required[0].artifact.kind).toBe("unverified");
    const none = buildCiSummary(task({ evidence: [ev("gates")] }));
    expect(none.required[0].artifact.kind).toBe("none");
    const failed = buildCiSummary(
      task({ evidence: [ev("gates", { verified: false, jobStatus: "failed", rejectionReason: "ci_job_failed", artifacts: [art] })] }),
    );
    expect(failed.required[0].artifact.kind).toBe("unverified");
  });

  it("rejects non-https and foreign links", () => {
    expect(safeProviderUrl("http://github.com/x")).toBeNull();
    expect(safeProviderUrl("https://evil.example/x")).toBeNull();
    expect(safeProviderUrl("https://github.com/o/r")).not.toBeNull();
  });
});
