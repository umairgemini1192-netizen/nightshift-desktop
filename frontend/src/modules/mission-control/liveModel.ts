import type { PipelineAttemptItem, PipelineStageSegmentItem, PipelineTaskItem } from "../../bridge/types";

/** One row of the live step list: how long the step took (or is taking) and how long it usually takes. */
export interface LiveStep {
  id: string;
  label: string;
  status: PipelineStageSegmentItem["status"];
  /** Seconds spent so far (recorded attempts, plus the live clock for the running step). Null when unknown. */
  spentSeconds: number | null;
  /** Median seconds this step took on earlier tasks. Null until there is history. */
  typicalSeconds: number | null;
  /** Seconds the running step probably still needs. Null when not running or no history. */
  remainingSeconds: number | null;
  /** The engine of the latest attempt at this step, or the executor kind when no AI ran it. */
  engine: string;
}

export interface LiveModel {
  steps: LiveStep[];
  /** 1-based index of the running (or next pending) step. Equals steps.length + 1 when all are done. */
  currentIndex: number;
  doneCount: number;
  /** Seconds left for the running and pending steps that have history. */
  timeLeftSeconds: number | null;
  /** False when at least one unfinished step has no history yet, so timeLeftSeconds is a lower bound. */
  timeLeftComplete: boolean;
  /** Seconds the running step has been going. */
  runningSeconds: number | null;
}

function median(values: number[]): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function attemptSeconds(attempts: PipelineAttemptItem[]): Record<string, number> {
  const perStage: Record<string, number> = {};
  for (const attempt of attempts) {
    if (!(attempt.wallSeconds > 0)) continue;
    perStage[attempt.stage] = (perStage[attempt.stage] ?? 0) + attempt.wallSeconds;
  }
  return perStage;
}

/**
 * Seconds each finished stage of a task took. The backend derives these from the task's status history
 * (every task has one); older payloads without it fall back to the recorded attempts.
 */
function stageSecondsOf(task: PipelineTaskItem): Record<string, number> {
  const fromAttempts = attemptSeconds(task.attempts ?? []);
  // 0 is a real value: the task moved past that stage without spending time in it (for example no fix needed).
  const fromHistory = Object.fromEntries(Object.entries(task.stageSeconds ?? {}).filter(([, s]) => s >= 0));
  return { ...fromHistory, ...fromAttempts };
}

/** Median per-stage seconds across past tasks (each task's time at one stage is summed first). */
export function typicalStageSeconds(history: PipelineTaskItem[], excludeTaskId?: string): Record<string, number> {
  const samples: Record<string, number[]> = {};
  for (const task of history) {
    if (task.id === excludeTaskId) continue;
    for (const [stage, seconds] of Object.entries(stageSecondsOf(task))) {
      (samples[stage] ??= []).push(seconds);
    }
  }
  const out: Record<string, number> = {};
  for (const [stage, values] of Object.entries(samples)) {
    const m = median(values);
    if (m !== null) out[stage] = m;
  }
  return out;
}

/**
 * Steps the engine runs while the task is still verifying (CI is being watched): their own recorded time is
 * kept apart from MECHANICAL, the same way the backend splits the finished-stage history.
 */
const INSIDE_MECHANICAL = ["TRIAGE", "FIX", "REVIEW"];

export function buildLiveModel(task: PipelineTaskItem, history: PipelineTaskItem[], nowMs: number): LiveModel {
  const typical = typicalStageSeconds(history, task.id);
  const startedMs = task.stageStartedAt ? Date.parse(task.stageStartedAt) : Number.NaN;
  const statusSeconds = Number.isFinite(startedMs) ? Math.max(0, Math.floor((nowMs - startedMs) / 1000)) : null;
  let timeLeft = 0;
  let anyKnown = false;
  let complete = true;

  const spent = stageSecondsOf(task);
  const runningId = task.stages.find((s) => s.status === "running")?.id;
  const verifying = runningId === "MECHANICAL";
  // While verifying, the status clock also covers triage, fixes and the review that already ran inside this
  // verification. Only those come off; earlier verifications were already split in the stage history.
  const insideSpent = verifying ? Math.max(0, task.openStageOperationSeconds ?? 0) : 0;
  const runningSeconds = statusSeconds === null ? null : Math.max(0, statusSeconds - insideSpent);
  const steps: LiveStep[] = task.stages.map((stage) => {
    const recorded = spent[stage.id] ?? null;
    const typicalSeconds = typical[stage.id] ?? null;
    const latest = [...(task.attempts ?? [])].reverse().find((a) => a.stage === stage.id);
    const engine = latest?.engineId || stage.executor;
    let spentSeconds = recorded;
    let remainingSeconds: number | null = null;
    if (stage.status === "running") {
      if (runningSeconds !== null) spentSeconds = (recorded ?? 0) + runningSeconds;
      if (typicalSeconds !== null) {
        // Count time this step already spent before a pause too, not only the current status clock.
        remainingSeconds = Math.max(0, typicalSeconds - (spentSeconds ?? 0));
        timeLeft += remainingSeconds;
        anyKnown = true;
      } else {
        complete = false;
      }
    } else if (stage.status === "pending" || stage.status === "blocked") {
      if (typicalSeconds !== null) {
        // A step that already spent time inside this verification only needs what it usually takes beyond that.
        const already = verifying && INSIDE_MECHANICAL.includes(stage.id) ? (recorded ?? 0) : 0;
        timeLeft += Math.max(0, typicalSeconds - already);
        anyKnown = true;
      } else {
        complete = false;
      }
    }
    return { id: stage.id, label: stage.label, status: stage.status, spentSeconds, typicalSeconds, remainingSeconds, engine };
  });

  const doneCount = steps.filter((s) => s.status === "done").length;
  const live = steps.findIndex((s) => s.status === "running" || s.status === "failed" || s.status === "blocked");
  const nextPending = steps.findIndex((s) => s.status === "pending");
  const currentIndex = (live >= 0 ? live : nextPending >= 0 ? nextPending : steps.length) + 1;
  const unfinished = steps.some((s) => s.status !== "done");

  return {
    steps,
    currentIndex,
    doneCount,
    timeLeftSeconds: unfinished ? (anyKnown ? timeLeft : null) : 0,
    timeLeftComplete: complete,
    runningSeconds,
  };
}

/** "45s", "4m 05s", "1h 12m". */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "--";
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const minutes = Math.floor(s / 60);
  if (minutes < 60) return `${minutes}m ${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

/** Local clock time such as "03:42". */
export function formatClock(ms: number): string {
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/**
 * Pick the task the dashboard should follow. The phase the engine reports as current (the hero card) wins,
 * so both panels always describe the same phase; otherwise a running task, then a blocked or failed one,
 * then the first.
 */
export function pickLiveTask(tasks: PipelineTaskItem[], currentPhaseId?: string | null): PipelineTaskItem | null {
  const current = currentPhaseId ? tasks.find((t) => t.phaseId === currentPhaseId) : undefined;
  if (current) return current;
  return (
    tasks.find((t) => t.stages.some((s) => s.status === "running")) ??
    tasks.find((t) => t.stages.some((s) => s.status === "failed" || s.status === "blocked")) ??
    tasks[0] ??
    null
  );
}

export interface CiCheck {
  job: string;
  verified: boolean;
  reason: string;
}

/** True when two commit ids name the same commit; the backend stores short (7 character) ids in evidence. */
export function sameCommit(a: string, b: string): boolean {
  if (!a || !b) return false;
  const x = a.toLowerCase();
  const y = b.toLowerCase();
  return x.startsWith(y) || y.startsWith(x);
}

/** CircleCI checks recorded as evidence for the task's current head, newest per job. */
export function circleChecks(task: PipelineTaskItem): CiCheck[] {
  const head = task.headSha ?? "";
  const rows = (task.evidence ?? [])
    .filter((item) => item.kind === "ci_check")
    // A new head has not been checked yet: older commits' results must not count for it.
    .filter((item) => !head || sameCommit(item.commitSha ?? "", head))
    .sort((a, b) => a.id - b.id);
  const byJob = new Map<string, CiCheck>();
  let summary: { id: number; check: CiCheck } | null = null;
  let lastJobId = -Infinity;
  for (const item of rows) {
    const job = item.source.startsWith("circleci:") ? item.source.slice("circleci:".length) : item.source;
    const check = { job, verified: item.verified, reason: item.rejectionReason };
    if (job === "summary") {
      // A summary row is written at the end of a failed validation attempt (for example a required job
      // was missing). It describes that attempt, not a job.
      summary = { id: item.id, check };
    } else {
      byJob.set(job, check);
      lastJobId = Math.max(lastJobId, item.id);
    }
  }
  // Job results recorded after the summary come from a newer attempt, so the old summary no longer applies.
  if (summary && summary.id > lastJobId) byJob.set("summary", summary.check);
  return [...byJob.values()];
}

/** The running step's "files changed so far" line, from the agent's worktree. */
export interface WorktreeActivity {
  text: string;
  /** True when nothing changed for at least the watchdog's idle limit: the step may be stuck. */
  stale: boolean;
}

/**
 * Files changed so far and the time of the last change, so a stalled step shows even while its process
 * keeps using a little CPU. Null when the task is not running or its worktree could not be read.
 */
export function worktreeActivity(task: PipelineTaskItem, nowMs: number): WorktreeActivity | null {
  const files = task.worktreeFilesChanged;
  if (task.status !== "RUNNING" || files === null || files === undefined) return null;
  const lastMs = task.worktreeLastChangeAt ? Date.parse(task.worktreeLastChangeAt) : Number.NaN;
  if (files === 0 || !Number.isFinite(lastMs)) {
    return { text: files === 0 ? "No files changed yet" : `${files} ${files === 1 ? "file" : "files"} changed`, stale: false };
  }
  const agoSeconds = Math.max(0, Math.floor((nowMs - lastMs) / 1000));
  const limit = task.idleLimitSeconds ?? null;
  const stale = limit !== null && limit > 0 && agoSeconds >= limit;
  const fileWord = files === 1 ? "file" : "files";
  const when = `last change ${formatClock(lastMs)}, ${formatDuration(agoSeconds)} ago`;
  return {
    text: stale ? `${files} ${fileWord} changed · no changes for ${formatDuration(agoSeconds)}` : `${files} ${fileWord} changed · ${when}`,
    stale,
  };
}
