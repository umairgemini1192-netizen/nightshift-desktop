import { Badge, type BadgeTone, GlassCard, Icon } from "../../design";
import type { PipelineStageSegmentItem, PipelineTaskItem } from "../../bridge/types";
import {
  buildLiveModel,
  formatClock,
  formatDuration,
  type LiveModel,
  type LiveStep,
  type WorktreeActivity,
  worktreeActivity,
} from "./liveModel";

const SEGMENT_STROKE: Record<PipelineStageSegmentItem["status"], string> = {
  done: "var(--status-success)",
  running: "var(--accent-primary)",
  failed: "var(--status-danger)",
  blocked: "var(--status-warning)",
  pending: "var(--border-subtle)",
};

const STATUS_TONE: Record<PipelineStageSegmentItem["status"], BadgeTone> = {
  done: "success",
  running: "info",
  failed: "danger",
  blocked: "warning",
  pending: "neutral",
};

const STATUS_LABEL: Record<PipelineStageSegmentItem["status"], string> = {
  done: "Done",
  running: "Running",
  failed: "Failed",
  blocked: "Blocked",
  pending: "Waiting",
};

function polar(cx: number, cy: number, r: number, deg: number) {
  const rad = ((deg - 90) * Math.PI) / 180;
  return { x: cx + r * Math.cos(rad), y: cy + r * Math.sin(rad) };
}

function arcPath(cx: number, cy: number, r: number, startDeg: number, endDeg: number) {
  const a = polar(cx, cy, r, startDeg);
  const b = polar(cx, cy, r, endDeg);
  const large = endDeg - startDeg > 180 ? 1 : 0;
  return `M ${a.x.toFixed(2)} ${a.y.toFixed(2)} A ${r} ${r} 0 ${large} 1 ${b.x.toFixed(2)} ${b.y.toFixed(2)}`;
}

/** The phase's steps as one ring: a segment per step, coloured by status, the running one pulsing. */
export function PhaseStepRing({ model, size = 184 }: { model: LiveModel; size?: number }) {
  const total = model.steps.length;
  const stroke = 12;
  const r = (size - stroke) / 2;
  const c = size / 2;
  const gap = total > 1 ? 4 : 0;
  const current = model.steps[model.currentIndex - 1];
  const allDone = model.doneCount === total && total > 0;
  return (
    <div
      role="progressbar"
      aria-label="Phase steps"
      aria-valuemin={0}
      aria-valuemax={total}
      aria-valuenow={model.doneCount}
      aria-valuetext={allDone ? `All ${total} steps done` : `Step ${model.currentIndex} of ${total}: ${current?.label ?? ""}`}
      className="relative inline-flex items-center justify-center"
      data-testid="phase-step-ring"
    >
      <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} aria-hidden="true">
        {model.steps.map((step, i) => {
          const span = 360 / total;
          const start = i * span + gap / 2;
          const end = (i + 1) * span - gap / 2;
          return (
            <path
              key={step.id}
              d={arcPath(c, c, r, start, end)}
              fill="none"
              stroke={SEGMENT_STROKE[step.status]}
              strokeWidth={stroke}
              strokeLinecap="butt"
              className={step.status === "running" ? "motion-safe:animate-pulse" : undefined}
              data-status={step.status}
            />
          );
        })}
      </svg>
      <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center text-center px-6">
        <span className="text-xs uppercase tracking-wider text-text-muted">
          {allDone ? "All steps done" : `Step ${model.currentIndex} of ${total}`}
        </span>
        <span className="mt-1 text-sm font-semibold text-text-primary">{allDone ? "Finished" : current?.label}</span>
        <span className="mt-1 font-mono text-xl font-semibold text-text-primary ns-tabular">
          {formatDuration(current?.status === "running" ? model.runningSeconds : null)}
        </span>
      </div>
    </div>
  );
}

function StepRow({ step, index, activity }: { step: LiveStep; index: number; activity?: WorktreeActivity | null }) {
  let timing: string;
  if (step.status === "running") {
    timing =
      step.remainingSeconds !== null
        ? `${formatDuration(step.spentSeconds)} so far, about ${formatDuration(step.remainingSeconds)} left`
        : `${formatDuration(step.spentSeconds)} so far, still learning how long this takes`;
  } else if (step.status === "done") {
    timing = step.spentSeconds !== null ? `Took ${formatDuration(step.spentSeconds)}` : "Done";
  } else if (step.typicalSeconds !== null) {
    timing = `Usually ${formatDuration(step.typicalSeconds)}`;
  } else {
    timing = "No timing history yet";
  }
  const isRunning = step.status === "running";
  return (
    <li
      className={`flex items-center gap-3 rounded-md border px-3 py-2 ${
        isRunning ? "border-border-glow bg-surface-raised" : "border-border-subtle"
      }`}
      data-testid="live-step"
      data-status={step.status}
      aria-current={isRunning ? "step" : undefined}
    >
      <span className="w-5 shrink-0 text-right font-mono text-xs text-text-muted ns-tabular">{index + 1}</span>
      <div className="min-w-0 flex-1">
        <p className={`text-sm ${isRunning ? "font-semibold text-text-primary" : "text-text-secondary"}`}>{step.label}</p>
        <p className="text-xs text-text-muted ns-tabular">{timing}</p>
        {isRunning && activity && (
          <p
            className={`text-xs ns-tabular ${activity.stale ? "text-status-warning" : "text-text-muted"}`}
            data-testid="worktree-activity"
            data-stale={activity.stale ? "true" : "false"}
          >
            {activity.text}
          </p>
        )}
      </div>
      <span className="hidden sm:inline truncate max-w-xs text-xs text-text-muted" title={step.engine}>
        {step.engine}
      </span>
      <Badge tone={STATUS_TONE[step.status]}>{STATUS_LABEL[step.status]}</Badge>
    </li>
  );
}

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-md border border-border-subtle bg-surface-raised px-3 py-2">
      <p className="text-xs uppercase tracking-wider text-text-muted">{label}</p>
      <p className="mt-1 font-mono text-lg font-semibold text-text-primary ns-tabular">{value}</p>
      {hint && <p className="text-xs text-text-muted">{hint}</p>}
    </div>
  );
}

/** Live view of the phase that is running: step ring, time tiles and the per-step list with elapsed and ETA. */
export function LivePhaseCard({
  task,
  history,
  nowMs,
  phaseStartedAt,
}: {
  task: PipelineTaskItem;
  history: PipelineTaskItem[];
  nowMs: number;
  phaseStartedAt?: string | null;
}) {
  const model = buildLiveModel(task, history, nowMs);
  const activity = worktreeActivity(task, nowMs);
  const total = model.steps.length;
  const phaseStartMs = phaseStartedAt ? Date.parse(phaseStartedAt) : Number.NaN;
  const phaseSeconds = Number.isFinite(phaseStartMs)
    ? Math.max(0, Math.floor((nowMs - phaseStartMs) / 1000))
    : model.steps.reduce((sum, s) => sum + (s.spentSeconds ?? 0), 0);
  const left = model.timeLeftSeconds;
  const leftValue = left === null ? "Learning" : `${model.timeLeftComplete ? "" : "at least "}${formatDuration(left)}`;
  const leftHint = left === null ? "No timing history yet" : model.timeLeftComplete ? "estimate from past runs" : "estimate; some steps have no timing yet";
  const pct = total > 0 ? Math.round((model.doneCount / total) * 100) : 0;

  return (
    <GlassCard
      title={`Live steps · ${task.title}`}
      icon="ListChecks"
      live={model.steps.some((s) => s.status === "running")}
    >
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
        <div className="lg:col-span-5 flex flex-col items-center gap-4">
          <PhaseStepRing model={model} />
          <div className="grid w-full grid-cols-2 gap-3">
            <Tile label="Phase time" value={formatDuration(phaseSeconds)} />
            <Tile label="Time left" value={leftValue} hint={leftHint} />
            <Tile
              label="Done by"
              value={left !== null && model.timeLeftComplete ? `about ${formatClock(nowMs + left * 1000)}` : "--"}
              hint={left !== null && model.timeLeftComplete ? "estimate, local time" : "shown once every step has timing"}
            />
            <Tile label="Phase progress" value={`${pct}%`} hint={`${model.doneCount} of ${total} steps`} />
          </div>
        </div>
        <div className="lg:col-span-7">
          <div className="mb-2 flex items-center gap-2 text-xs text-text-muted">
            <Icon name="GitBranch" size={16} />
            <span className="truncate font-mono">{task.branch}</span>
          </div>
          <ol className="flex flex-col gap-2" aria-label="Phase steps with timing">
            {model.steps.map((step, i) => (
              <StepRow key={step.id} step={step} index={i} activity={activity} />
            ))}
          </ol>
        </div>
      </div>
    </GlassCard>
  );
}
