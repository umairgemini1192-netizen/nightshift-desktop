import { Badge, type BadgeTone, EmptyState, GlassCard, Icon } from "../../design";
import type { PipelineReleaseVerification, PipelineStageSegmentItem, PipelineTaskItem } from "../../bridge/types";
import { circleChecks } from "./liveModel";

type FlowStatus = PipelineStageSegmentItem["status"];

interface FlowNode {
  id: string;
  label: string;
  detail: string;
  status: FlowStatus;
  href?: string;
}

const NODE_TONE: Record<FlowStatus, BadgeTone> = {
  done: "success",
  running: "info",
  failed: "danger",
  blocked: "warning",
  pending: "neutral",
};

const NODE_WORD: Record<FlowStatus, string> = {
  done: "Done",
  running: "In progress",
  failed: "Failed",
  blocked: "Blocked",
  pending: "Not yet",
};

const githubBase = (repo: string) => `https://github.com/${repo}`;

function stageStatus(task: PipelineTaskItem, id: string): FlowStatus {
  return task.stages.find((s) => s.id === id)?.status ?? "pending";
}

/** How the change travels: branch, pull request, CircleCI checks, review, gates, merge and release. */
function buildDeliveryFlow(task: PipelineTaskItem, repo: string | null): FlowNode[] {
  const base = repo ? githubBase(repo) : null;
  const checks = circleChecks(task);
  const codeDone = stageStatus(task, "CODE") === "done";
  const prUrl = base && task.prNumber ? `${base}/pull/${task.prNumber}` : undefined;

  let ciStatus: FlowStatus = "pending";
  let ciDetail = "Starts when the pull request opens";
  if (checks.some((c) => !c.verified)) {
    ciStatus = "failed";
    ciDetail = `${checks.filter((c) => !c.verified).length} of ${checks.length} checks not passing`;
  } else if (checks.length > 0) {
    ciStatus = "done";
    ciDetail = `${checks.length} check${checks.length === 1 ? "" : "s"} passed`;
  } else if (task.prNumber) {
    ciStatus = "running";
    ciDetail = "Waiting for CircleCI";
  }

  return [
    {
      id: "branch",
      label: "GitHub branch",
      detail: task.branch || "Not created yet",
      status: task.branch ? "done" : "pending",
      href: base && task.branch ? `${base}/tree/${encodeURIComponent(task.branch)}` : undefined,
    },
    {
      id: "pr",
      label: "Pull request",
      detail: task.prNumber ? `#${task.prNumber}` : "Opens after the code step",
      status: task.prNumber ? "done" : codeDone ? "running" : "pending",
      href: prUrl,
    },
    {
      id: "ci",
      label: "CircleCI",
      detail: ciDetail,
      status: ciStatus,
      href: prUrl ? `${prUrl}/checks` : undefined,
    },
    {
      id: "review",
      label: "Review",
      detail: task.reviewerProvider ? `Checked by ${task.reviewerProvider}, not the coder` : "Independent reviewer",
      status: stageStatus(task, "REVIEW"),
    },
    { id: "gates", label: "Gates", detail: "Exact-commit checks and guards", status: stageStatus(task, "GATES") },
    { id: "merge", label: "Merge", detail: "Into the main branch", status: stageStatus(task, "MERGE") },
    { id: "release", label: "Release", detail: "Tagged build with the APK", status: stageStatus(task, "RELEASE") },
  ];
}

function FlowStep({ node, last }: { node: FlowNode; last: boolean }) {
  const body = (
    <>
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-semibold text-text-primary">{node.label}</p>
        <Badge tone={NODE_TONE[node.status]}>{NODE_WORD[node.status]}</Badge>
      </div>
      <p className="mt-1 truncate text-xs text-text-muted" title={node.detail}>
        {node.detail}
      </p>
    </>
  );
  return (
    <li className="flex items-stretch gap-2" data-testid="delivery-step" data-status={node.status}>
      <div className="flex flex-col items-center" aria-hidden="true">
        <span
          className={`mt-3 h-3 w-3 rounded-pill ${
            node.status === "done"
              ? "bg-status-success"
              : node.status === "running"
                ? "bg-accent-primary motion-safe:animate-pulse"
                : node.status === "failed"
                  ? "bg-status-danger"
                  : node.status === "blocked"
                    ? "bg-status-warning"
                    : "bg-border-strong"
          }`}
        />
        {!last && <span className="flex-1 border-l border-border-subtle" />}
      </div>
      {node.href ? (
        <a
          href={node.href}
          target="_blank"
          rel="noreferrer"
          className="min-w-0 flex-1 rounded-md border border-border-subtle px-3 py-2 hover:border-border-glow focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
          aria-label={`${node.label}: ${node.detail}, ${NODE_WORD[node.status]}. Opens in your browser.`}
        >
          {body}
        </a>
      ) : (
        <div className="min-w-0 flex-1 rounded-md border border-border-subtle px-3 py-2">{body}</div>
      )}
    </li>
  );
}

/** GitHub and CircleCI working together for the change that is running now. */
export function DeliveryCard({ task, repo }: { task: PipelineTaskItem | null; repo: string | null }) {
  if (!task) {
    return (
      <GlassCard title="Delivery" icon="FolderGit2">
        <EmptyState
          icon="FolderGit2"
          title="Nothing on its way yet"
          description="When a phase runs, its branch, pull request, CircleCI checks, review, merge and release show here."
        />
      </GlassCard>
    );
  }
  const nodes = buildDeliveryFlow(task, repo);
  const checks = circleChecks(task);
  return (
    <GlassCard title="Delivery" icon="FolderGit2">
      <ol className="flex flex-col gap-1" aria-label="Delivery steps">
        {nodes.map((node, i) => (
          <FlowStep key={node.id} node={node} last={i === nodes.length - 1} />
        ))}
      </ol>
      {checks.length > 0 && (
        <div className="mt-3 border-t border-border-subtle pt-3">
          <p className="mb-2 text-xs uppercase tracking-wider text-text-muted">CircleCI checks</p>
          <div className="flex flex-wrap gap-2">
            {checks.map((c) => (
              <span key={c.job} title={c.reason || undefined} data-testid="ci-check-chip">
                <Badge tone={c.verified ? "success" : "danger"}>
                  <Icon name={c.verified ? "CheckCircle2" : "AlertTriangle"} size={16} />
                  <span>{c.job}</span>
                </Badge>
              </span>
            ))}
          </div>
        </div>
      )}
    </GlassCard>
  );
}

const SMOKE_TONE: Record<PipelineReleaseVerification["smokeStatus"], BadgeTone> = {
  pending: "neutral",
  passed: "success",
  failed: "danger",
  rolled_back: "warning",
};

const SMOKE_WORD: Record<PipelineReleaseVerification["smokeStatus"], string> = {
  pending: "Smoke test pending",
  passed: "Smoke test passed",
  failed: "Smoke test failed",
  rolled_back: "Rolled back",
};

const linkClass =
  "inline-flex items-center gap-2 rounded-md border border-border-subtle px-3 py-2 text-sm font-medium text-text-primary hover:border-border-glow focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring";

/** The latest released build (with its APK on GitHub) and this run's CircleCI artifacts. */
export function DownloadsCard({
  releases,
  task,
  repo,
}: {
  releases: PipelineReleaseVerification[];
  task: PipelineTaskItem | null;
  repo: string | null;
}) {
  const latest = releases[0] ?? null;
  const checksUrl = repo && task?.prNumber ? `${githubBase(repo)}/pull/${task.prNumber}/checks` : null;
  return (
    <GlassCard title="Downloads" icon="Upload">
      {latest ? (
        <div className="rounded-md border border-border-subtle bg-surface-raised p-3" data-testid="latest-release">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0">
              <p className="text-xs uppercase tracking-wider text-text-muted">Latest release</p>
              <p className="truncate font-mono text-sm font-semibold text-text-primary">{latest.tag}</p>
            </div>
            <Badge tone={SMOKE_TONE[latest.smokeStatus]}>{SMOKE_WORD[latest.smokeStatus]}</Badge>
          </div>
          <a
            className={`${linkClass} mt-3`}
            href={`${githubBase(latest.repo)}/releases/tag/${encodeURIComponent(latest.tag)}`}
            target="_blank"
            rel="noreferrer"
          >
            <Icon name="ArrowUpRight" size={16} />
            <span>Get the APK from this release</span>
          </a>
        </div>
      ) : (
        <p className="text-sm text-text-secondary">No release yet. The APK appears here after the first release step.</p>
      )}
      <div className="mt-3 border-t border-border-subtle pt-3">
        <p className="text-xs uppercase tracking-wider text-text-muted">This run on CircleCI</p>
        <p className="mt-1 text-xs text-text-secondary">
          Screenshots, the test report and the debug build are kept as CircleCI artifacts for each check.
        </p>
        {checksUrl ? (
          <a className={`${linkClass} mt-2`} href={checksUrl} target="_blank" rel="noreferrer">
            <Icon name="ArrowUpRight" size={16} />
            <span>Open the checks and artifacts</span>
          </a>
        ) : (
          <p className="mt-2 text-xs text-text-muted">Available once the pull request has checks.</p>
        )}
      </div>
    </GlassCard>
  );
}
