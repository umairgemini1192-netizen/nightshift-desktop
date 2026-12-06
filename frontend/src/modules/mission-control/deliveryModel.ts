import type { PipelineCiObservation, PipelineEvidenceItem, PipelineReleaseVerification, PipelineTaskItem } from "../../bridge/types";

const FULL_SHA = /^[0-9a-f]{40}$/;

/** True for a full 40-character commit id. Short or prefix ids never establish a delivery claim. */
export function isFullSha(sha: string | undefined | null): boolean {
  return FULL_SHA.test((sha ?? "").toLowerCase());
}

/** True only when both ids are full 40-character commit ids and identical. */
export function sameFullSha(a: string | undefined | null, b: string | undefined | null): boolean {
  return isFullSha(a) && isFullSha(b) && (a ?? "").toLowerCase() === (b ?? "").toLowerCase();
}

/**
 * What the delivery card shows about CI, derived only from recorded evidence and the project's resolved
 * requirements. Mirrors the merge gate (validate_ci_evidence): a job counts only when it passed on the exact
 * head commit; skipped, neutral and compat-mode results never count. Nothing is inferred from which rows
 * happen to exist.
 */

export type CheckState = "passed" | "failed" | "running" | "ineligible" | "missing" | "stale" | "unavailable";

export type ArtifactState =
  | { kind: "verified"; label: string; url: string }
  | { kind: "listed"; label: string }
  | { kind: "none" }
  | { kind: "unverified" };

export interface CheckView {
  job: string;
  state: CheckState;
  reason: string;
  provider: ProviderId;
  /** Provider job page, only for https links on the provider's own hosts. */
  url: string | null;
  artifact: ArtifactState;
}

export type ProviderId = "circleci" | "github_actions" | "unknown";

export type CiStatus = "none_configured" | "unknown_requirements" | "no_head" | "complete" | "failed" | "running" | "unavailable" | "incomplete";

export interface CiGroup {
  /** The exact commit these checks belong to (short id), or "" when none is known. */
  sha: string;
  required: CheckView[];
  extras: CheckView[];
  status: CiStatus;
}

export interface CiSummary extends CiGroup {
  providers: ProviderId[];
  requirementsSource: "project" | "default" | "empty" | "unknown";
  /** Live readings for this head, apart from the verified checks. */
  live: LiveReading;
  /** Checks run after the merge, on the merge commit. Null until any were recorded. */
  postMerge: CiGroup | null;
}

const RUNNING_WORDS = new Set(["running", "queued", "pending", "in_progress", "waiting", "on_hold", "requested", "blocked"]);
const FAILED_WORDS = new Set(["failed", "failure", "canceled", "cancelled", "timed_out", "error", "action_required", "startup_failure"]);
const INELIGIBLE_WORDS = new Set(["skipped", "neutral", "not_run", "stale"]);
const UNAVAILABLE_REASONS = new Set([
  "base_branch_drifted",
  "missing_base_sha",
  "missing_commit_sha",
  "missing_build_id",
  "no_required_jobs_configured",
]);

function jobName(item: PipelineEvidenceItem): string {
  return item.source.startsWith("circleci:") ? item.source.slice("circleci:".length) : item.source;
}

function hostAllowed(host: string): boolean {
  return host === "github.com" || host === "circleci.com" || host.endsWith(".circleci.com");
}

/** A provider link is safe to open only when it is https on GitHub's or CircleCI's own host. */
export function safeProviderUrl(raw: string | undefined): string | null {
  if (!raw) return null;
  try {
    const u = new URL(raw);
    return u.protocol === "https:" && hostAllowed(u.hostname.toLowerCase()) ? u.toString() : null;
  } catch {
    return null;
  }
}

function providerOf(item: PipelineEvidenceItem, fallback: ProviderId): ProviderId {
  return item.provider === "circleci" || item.provider === "github_actions" ? item.provider : fallback;
}

function artifactOf(item: PipelineEvidenceItem): ArtifactState {
  const listed = (item.artifacts ?? []).filter((a) => a.path && a.sizeBytes > 0);
  if (listed.length === 0) return { kind: "none" };
  // Only artifacts bound to this very run count. A job artifact must carry the job's own build id. A
  // workflow-run artifact must carry exactly this job's trusted workflow run id, and that run must not be
  // shared with other jobs (the gate rejects those as ambiguous too).
  const runId = item.workflowRunId ?? "";
  const bound = listed.filter((a) => {
    if (!a.buildId) return false;
    if (a.scope === "workflow_run") {
      return runId !== "" && (item.workflowRunJobCount ?? 1) <= 1 && a.buildId === `workflow-run:${runId}`;
    }
    return item.buildId !== undefined && item.buildId !== "" && a.buildId === item.buildId;
  });
  if (bound.length === 0) return { kind: "unverified" };
  const label = `${bound.length} artifact${bound.length === 1 ? "" : "s"} listed for this run`;
  const link = bound.map((a) => safeProviderUrl(a.url)).find((u): u is string => u !== null);
  return link ? { kind: "verified", label, url: link } : { kind: "listed", label };
}

function stateOf(item: PipelineEvidenceItem): { state: CheckState; reason: string } {
  if (item.verified) return { state: "passed", reason: "" };
  const reason = item.rejectionReason;
  const status = (item.jobStatus ?? "").toLowerCase();
  if (reason === "missing_required_job") return { state: "missing", reason };
  if (reason === "stale_commit_sha") return { state: "stale", reason };
  if (UNAVAILABLE_REASONS.has(reason)) return { state: "unavailable", reason };
  if (INELIGIBLE_WORDS.has(status) || reason === "suspicious_zero_duration_check") return { state: "ineligible", reason };
  if (RUNNING_WORDS.has(status)) return { state: "running", reason };
  if (FAILED_WORDS.has(status) || reason) return { state: "failed", reason };
  // Unverified with no status and no reason: nothing says it failed, so it is not claimed as failed.
  return { state: "unavailable", reason: "no_status_recorded" };
}

function buildGroup(
  rows: PipelineEvidenceItem[],
  sha: string,
  jobs: string[],
  fallback: ProviderId,
  offline: boolean,
  requirementsKnown: boolean,
  unresolved: CiStatus = "unknown_requirements",
): CiGroup {
  const atSha = rows.filter((r) => sameFullSha(r.commitSha, sha));
  const named = (list: PipelineEvidenceItem[]) => list.filter((r) => jobName(r) !== "summary");
  const latest = (list: PipelineEvidenceItem[], job: string) =>
    named(list)
      .filter((r) => jobName(r) === job)
      .sort((a, b) => b.id - a.id)[0];
  const summary = atSha.filter((r) => jobName(r) === "summary").sort((a, b) => b.id - a.id)[0];
  const newestNamed = Math.max(-Infinity, ...named(atSha).map((r) => r.id));
  // A summary describes one failed validation attempt; later per-job rows come from a newer attempt.
  const summaryApplies = summary && summary.id > newestNamed && summary.rejectionReason !== "missing_required_job";

  const view = (job: string): CheckView => {
    const row = latest(atSha, job);
    if (offline) {
      return { job, state: "unavailable", reason: "offline", provider: fallback, url: null, artifact: { kind: "none" } };
    }
    if (!row) {
      const seenElsewhere = named(rows).some((r) => jobName(r) === job);
      if (summaryApplies) {
        return { job, state: "unavailable", reason: summary.rejectionReason, provider: fallback, url: null, artifact: { kind: "none" } };
      }
      return {
        job,
        state: seenElsewhere ? "stale" : "missing",
        reason: seenElsewhere ? "stale_commit_sha" : "missing_required_job",
        provider: fallback,
        url: null,
        artifact: { kind: "none" },
      };
    }
    const { state, reason } = stateOf(row);
    return {
      job,
      state,
      reason,
      provider: providerOf(row, fallback),
      url: safeProviderUrl(row.detailsUrl),
      // A download is only ever offered for a job that passed on this exact commit.
      artifact: state === "passed" ? artifactOf(row) : { kind: "unverified" },
    };
  };

  const required = jobs.map(view);
  const extraNames = [...new Set(named(atSha).map(jobName))].filter((n) => !jobs.includes(n));
  const extras = extraNames.map(view);

  let status: CiStatus;
  if (!requirementsKnown) status = unresolved;
  else if (!isFullSha(sha)) status = "no_head";
  else if (required.some((c) => c.state === "failed" || c.state === "ineligible")) status = "failed";
  else if (required.some((c) => c.state === "running")) status = "running";
  else if (required.some((c) => c.state === "unavailable")) status = "unavailable";
  else if (required.every((c) => c.state === "passed")) status = "complete";
  else status = "incomplete";
  return { sha, required, extras, status };
}

export function buildCiSummary(task: PipelineTaskItem, offline = false, repo: string | null = null): CiSummary {
  const fallback: ProviderId = task.ciProvider ?? "unknown";
  const req = task.ciRequirements;
  const requirementsSource = req?.source ?? "unknown";
  const jobs = req?.jobs ?? [];
  const requirementsKnown = (requirementsSource === "project" || requirementsSource === "default") && jobs.length > 0;
  // An explicitly empty list is not "unknown": the gate reads it and fails closed, so say exactly that.
  const unresolved: CiStatus = requirementsSource === "empty" ? "none_configured" : "unknown_requirements";
  const evidence = task.evidence ?? [];
  const preMerge = evidence.filter((e) => e.kind === "ci_check");
  const head = task.headSha ?? "";

  const group = buildGroup(preMerge, head, jobs, fallback, offline, requirementsKnown, unresolved);

  // Post-merge checks are scoped to the task's recorded merge commit, never to whichever evidence row is
  // newest. Without a merge commit nothing is claimed for them.
  const post = evidence.filter((e) => e.kind === "post_merge_ci");
  const mergeSha = task.mergeSha ?? "";
  let postMerge: CiGroup | null = null;
  if (post.length > 0 || (mergeSha !== "" && fallback === "circleci")) {
    postMerge = buildGroup(post, mergeSha, jobs, fallback, offline, requirementsKnown, unresolved);
  }

  // Providers come only from evidence recorded for the head or merge commit. A check with no evidence carries
  // the project fallback, which must not be advertised next to an authoritative provider.
  const seen = new Set<ProviderId>();
  for (const e of evidence) {
    if (e.kind !== "ci_check" && e.kind !== "post_merge_ci") continue;
    if (e.provider !== "circleci" && e.provider !== "github_actions") continue;
    if (sameFullSha(e.commitSha, head) || sameFullSha(e.commitSha, mergeSha)) seen.add(e.provider);
  }
  const providers: ProviderId[] = seen.size > 0 ? [...seen] : [fallback];
  return { ...group, providers, requirementsSource, live: buildLiveReading(task, repo, offline), postMerge };
}

/**
 * File names a passed smoke test recorded for a release on its exact merge commit (with a checksum, and the
 * task's own merge commit when the release belongs to the task on screen). These are local build file names.
 * Nothing recorded proves a file of that name was published on the GitHub release, so they are never turned
 * into direct download links; the card links to the release page instead.
 */
export function recordedReleaseFiles(release: PipelineReleaseVerification, task: PipelineTaskItem | null): string[] {
  if (release.smokeStatus !== "passed") return [];
  if (!isFullSha(release.mergeSha) || !release.artifactSha256) return [];
  if (release.taskId && task && release.taskId === task.id && !sameFullSha(task.mergeSha, release.mergeSha)) return [];
  return (release.assetNames ?? []).filter((n) => n && !n.includes("/") && !n.includes("\\"));
}

export type LiveState = "passed" | "running" | "failed" | "other" | "wrong_commit" | "unavailable" | "head_changed";

export interface LiveRow {
  /** Blank for a whole-watch note. */
  job: string;
  state: LiveState;
  provider: ProviderId;
  url: string | null;
  note: string;
}

export interface LiveReading {
  /**
   * "current": readings for this repository and head. "older_head": readings exist but only for an earlier
   * head. "other_repo": readings exist but none for this repository. "none": nothing recorded.
   */
  status: "current" | "older_head" | "other_repo" | "none";
  rows: LiveRow[];
}

function liveStateOf(o: PipelineCiObservation, head: string): LiveState {
  const status = o.status.toLowerCase();
  if (status === "head_changed") return "head_changed";
  if (o.job === "" || status === "unavailable") return "unavailable";
  // A result for another commit never stands in for this head.
  if (!sameFullSha(o.observedSha, head)) return "wrong_commit";
  if (status === "success") return "passed";
  if (RUNNING_WORDS.has(status)) return "running";
  if (FAILED_WORDS.has(status)) return "failed";
  return "other";
}

/**
 * Live CI readings for the exact repository and head on screen. They come from the engine's CI watcher,
 * never count toward "complete", and are ignored when they belong to another repository or an older head.
 */
export function buildLiveReading(task: PipelineTaskItem, repo: string | null, offline: boolean): LiveReading {
  const all = task.ciObservations ?? [];
  if (offline || all.length === 0) return { status: "none", rows: [] };
  const inRepo = repo ? all.filter((o) => o.repo.toLowerCase() === repo.toLowerCase()) : [];
  if (inRepo.length === 0) return { status: "other_repo", rows: [] };
  // Follow the commit the watcher is on now: after a CI fix push it is newer than the task's head.
  const head = task.ciWatchHeadSha || task.headSha || "";
  const current = inRepo.filter((o) => sameFullSha(o.headSha, head));
  if (current.length === 0) return { status: "older_head", rows: [] };
  const rows = [...current]
    .sort((a, b) => a.job.localeCompare(b.job))
    .map(
      (o): LiveRow => ({
        job: o.job,
        state: liveStateOf(o, head),
        provider: o.provider === "circleci" || o.provider === "github_actions" ? o.provider : "unknown",
        url: safeProviderUrl(o.detailsUrl),
        note: o.note,
      }),
    );
  return { status: "current", rows };
}

export const LIVE_WORD: Record<LiveState, string> = {
  passed: "Reported passing",
  running: "Queued or running",
  failed: "Reported failing",
  other: "Status not recognised",
  wrong_commit: "Different commit",
  unavailable: "Unavailable",
  head_changed: "Commit changed",
};

export const PROVIDER_LABEL: Record<ProviderId, string> = {
  circleci: "CircleCI",
  github_actions: "GitHub Actions",
  unknown: "Provider not identified",
};

export function providersLabel(providers: ProviderId[]): string {
  return providers.map((p) => PROVIDER_LABEL[p]).join(" and ");
}

export const CHECK_WORD: Record<CheckState, string> = {
  passed: "Passed",
  failed: "Failed",
  running: "Queued or running",
  ineligible: "Skipped, does not count",
  missing: "Missing",
  stale: "Old commit only",
  unavailable: "Unavailable",
};

export const CI_STATUS_WORD: Record<CiStatus, string> = {
  none_configured: "No required checks set",
  unknown_requirements: "Required checks unknown",
  no_head: "No commit to check yet",
  complete: "All required checks passed",
  failed: "A required check did not pass",
  running: "Checks still running",
  unavailable: "Check results unavailable",
  incomplete: "Required checks missing",
};

export function ciStatusDetail(s: CiGroup): string {
  const n = s.required.length;
  const passed = s.required.filter((c) => c.state === "passed").length;
  switch (s.status) {
    case "none_configured":
      return "This project lists no required checks, so the merge check stops";
    case "unknown_requirements":
      return "NightShift could not work out which checks are required";
    case "no_head":
      return "Waiting for the first commit on the branch";
    case "complete":
      return `${passed} of ${n} required checks passed`;
    default:
      return `${passed} of ${n} required checks passed`;
  }
}
