import { useId } from "react";
import { Badge, type BadgeTone, EmptyState, GlassCard, Icon } from "../../design";
import type { PipelineReleaseVerification, PipelineStageSegmentItem, PipelineTaskItem } from "../../bridge/types";
import {
  CHECK_WORD,
  CI_STATUS_WORD,
  LIVE_WORD,
  type CheckState,
  type CheckView,
  type CiGroup,
  type CiStatus,
  type LiveReading,
  type LiveState,
  buildCiSummary,
  ciStatusDetail,
  providersLabel,
  recordedReleaseFiles,
} from "./deliveryModel";

type FlowStatus = PipelineStageSegmentItem["status"];

interface FlowNode {
  id: string;
  label: string;
  detail: string;
  status: FlowStatus;
  /** Replaces the generic word for the status when the step needs a more exact one. */
  word?: string;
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

const CHECK_TONE: Record<CheckState, BadgeTone> = {
  passed: "success",
  failed: "danger",
  running: "info",
  ineligible: "warning",
  missing: "warning",
  stale: "warning",
  unavailable: "neutral",
};

const LIVE_TONE: Record<LiveState, BadgeTone> = {
  passed: "success",
  running: "info",
  failed: "danger",
  other: "neutral",
  wrong_commit: "warning",
  unavailable: "neutral",
  head_changed: "warning",
};

const CI_FLOW: Record<CiStatus, FlowStatus> = {
  none_configured: "blocked",
  complete: "done",
  failed: "failed",
  running: "running",
  unavailable: "blocked",
  incomplete: "pending",
  unknown_requirements: "blocked",
  no_head: "pending",
};

const githubBase = (repo: string) => `https://github.com/${repo}`;

function stageStatus(task: PipelineTaskItem, id: string): FlowStatus {
  return task.stages.find((s) => s.id === id)?.status ?? "pending";
}

const shortSha = (sha: string) => sha.slice(0, 7);

/** How the change travels: branch, pull request, CI checks, review, gates, merge and release. */
function buildDeliveryFlow(task: PipelineTaskItem, repo: string | null, offline: boolean): FlowNode[] {
  const base = repo ? githubBase(repo) : null;
  const ci = buildCiSummary(task, offline, repo);
  const codeDone = stageStatus(task, "CODE") === "done";
  const prUrl = base && task.prNumber ? `${base}/pull/${task.prNumber}` : undefined;
  // A configured branch name does not prove the branch exists on GitHub. A pull request or a recorded head
  // commit does, so only those mark the branch as confirmed.
  const branchConfirmed = Boolean(task.branch && (task.prNumber || task.headSha));

  let ciDetail: string;
  if (offline) ciDetail = "Cannot reach the engine, so check results are not current";
  else if (ci.status === "no_head" && task.prNumber) ciDetail = "Waiting for the pull request's first commit";
  else if (ci.status === "no_head") ciDetail = "Starts when the pull request opens";
  else ciDetail = ciStatusDetail(ci);
  const ciStatus: FlowStatus = offline ? "blocked" : CI_FLOW[ci.status];

  return [
    {
      id: "branch",
      label: "GitHub branch",
      detail: !task.branch
        ? "Not created yet"
        : branchConfirmed
          ? task.branch
          : `${task.branch} (configured, not yet confirmed on GitHub)`,
      status: branchConfirmed ? "done" : "pending",
      word: task.branch && !branchConfirmed ? "Not confirmed" : undefined,
      href: base && branchConfirmed ? `${base}/tree/${encodeURIComponent(task.branch)}` : undefined,
    },
    {
      id: "pr",
      label: "Pull request",
      detail: task.prNumber
        ? `#${task.prNumber}${task.headSha ? ` at commit ${shortSha(task.headSha)}` : ""}`
        : "Opens after the code step",
      status: task.prNumber ? "done" : codeDone ? "running" : "pending",
      href: prUrl,
    },
    {
      id: "ci",
      label: `CI: ${providersLabel(ci.providers)}`,
      detail: ciDetail,
      status: ciStatus,
      word: offline ? "Unavailable" : CI_STATUS_WORD[ci.status],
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
    { id: "release", label: "Release", detail: "Tagged build, checked before it is trusted", status: stageStatus(task, "RELEASE") },
  ];
}

function FlowStep({ node, last }: { node: FlowNode; last: boolean }) {
  const word = node.word ?? NODE_WORD[node.status];
  const hintId = `delivery-hint-${node.id}`;
  const body = (
    <>
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-semibold text-text-primary">{node.label}</p>
        <Badge tone={NODE_TONE[node.status]}>{word}</Badge>
      </div>
      <p className="mt-1 truncate text-xs text-text-muted" title={node.detail}>
        {node.detail}
      </p>
    </>
  );
  return (
    <li className="flex items-stretch gap-2" data-testid="delivery-step" data-step={node.id} data-status={node.status}>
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
        <>
          {/* The visible text names the link. The new-tab hint is its description, outside the name. */}
          <a
            href={node.href}
            target="_blank"
            rel="noreferrer"
            className="min-w-0 flex-1 rounded-md border border-border-subtle px-3 py-2 hover:border-border-glow focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
            aria-describedby={hintId}
          >
            {body}
          </a>
          <span id={hintId} className="sr-only">
            Opens in your browser.
          </span>
        </>
      ) : (
        <div className="min-w-0 flex-1 rounded-md border border-border-subtle px-3 py-2">{body}</div>
      )}
    </li>
  );
}

function artifactNote(check: CheckView): string | null {
  if (check.state !== "passed") return null;
  switch (check.artifact.kind) {
    case "verified":
    case "listed":
      return check.artifact.label;
    case "none":
      return "No artifact listed for this run";
    default:
      return "Artifact not verified for this run";
  }
}

function CheckRow({ check }: { check: CheckView }) {
  const note = artifactNote(check);
  // useId keeps the id unique when the same job appears before and after the merge.
  const hintId = useId();
  const name = (
    <span className="min-w-0 truncate font-mono text-xs text-text-primary" title={check.reason || undefined}>
      {check.job}
    </span>
  );
  return (
    <li className="flex flex-col gap-1 rounded-md border border-border-subtle px-3 py-2" data-testid="ci-check-row" data-state={check.state}>
      <div className="flex items-center justify-between gap-2">
        {check.url ? (
          <a
            href={check.url}
            target="_blank"
            rel="noreferrer"
            className="min-w-0 rounded-sm underline-offset-2 hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
            aria-describedby={hintId}
          >
            {name}
          </a>
        ) : (
          name
        )}
        {check.url && (
          <span id={hintId} className="sr-only">
            Job page. Opens in your browser.
          </span>
        )}
        <Badge tone={CHECK_TONE[check.state]}>
          <Icon name={check.state === "passed" ? "CheckCircle2" : "AlertTriangle"} size={16} />
          <span>{CHECK_WORD[check.state]}</span>
        </Badge>
      </div>
      {note && (
        <p className="text-xs text-text-muted">
          {check.artifact.kind === "verified" ? (
            <a
              href={check.artifact.url}
              target="_blank"
              rel="noreferrer"
              className="rounded-sm underline underline-offset-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
              data-testid="artifact-link"
            >
              {note}
            </a>
          ) : (
            note
          )}
        </p>
      )}
    </li>
  );
}

function CheckList({ title, group, testId }: { title: string; group: CiGroup; testId: string }) {
  return (
    <div className="mt-3 border-t border-border-subtle pt-3" data-testid={testId} data-status={group.status}>
      <p className="mb-2 text-xs uppercase tracking-wider text-text-muted">{title}</p>
      {group.required.length > 0 ? (
        <ul className="flex flex-col gap-2" aria-label={title}>
          {group.required.map((c) => (
            <CheckRow key={c.job} check={c} />
          ))}
        </ul>
      ) : (
        <p className="text-xs text-text-secondary">
          {group.status === "unknown_requirements"
            ? "NightShift could not work out which checks this project requires, so it will not call CI complete."
            : group.status === "none_configured"
              ? "This project lists no required checks. The merge check stops until some are set."
              : "No required checks listed."}
        </p>
      )}
      {group.extras.length > 0 && (
        <>
          <p className="mb-2 mt-3 text-xs uppercase tracking-wider text-text-muted">Also reported, not required</p>
          <ul className="flex flex-col gap-2" aria-label="Other reported checks">
            {group.extras.map((c) => (
              <CheckRow key={c.job} check={c} />
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

/**
 * What the CI watcher last read from the provider for this exact repository and head. It is information only:
 * it never makes CI complete, and merging relies on the verified checks above it.
 */
function LiveReadingPanel({ live }: { live: LiveReading }) {
  const hintId = useId();
  if (live.status === "none") return null;
  const notice =
    live.status === "older_head"
      ? "The latest readings are for an earlier commit, so none are shown for this one."
      : live.status === "other_repo"
        ? "Readings from a different repository were ignored."
        : null;
  return (
    <div className="mt-3 border-t border-border-subtle pt-3" data-testid="ci-live" data-status={live.status}>
      <p className="text-xs uppercase tracking-wider text-text-muted">Latest CI reading</p>
      <p className="mb-2 mt-1 text-xs text-text-muted">Read from the provider while NightShift watched. For information only: merging relies on the verified checks.</p>
      {notice && <p className="text-xs text-text-secondary">{notice}</p>}
      {live.rows.length > 0 && (
        <ul className="flex flex-col gap-2" aria-label="Latest CI reading">
          {live.rows.map((r) => (
            <li
              key={r.job || "watch"}
              className="flex flex-col gap-1 rounded-md border border-border-subtle px-3 py-2"
              data-testid="ci-live-row"
              data-state={r.state}
            >
              <div className="flex items-center justify-between gap-2">
                {r.url ? (
                  <a
                    href={r.url}
                    target="_blank"
                    rel="noreferrer"
                    className="min-w-0 truncate rounded-sm font-mono text-xs text-text-primary underline-offset-2 hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
                    aria-describedby={hintId}
                  >
                    {r.job || "CI watch"}
                  </a>
                ) : (
                  <span className="min-w-0 truncate font-mono text-xs text-text-primary">{r.job || "CI watch"}</span>
                )}
                <Badge tone={LIVE_TONE[r.state]}>{LIVE_WORD[r.state]}</Badge>
              </div>
              {r.note && <p className="text-xs text-text-muted">{r.note}</p>}
            </li>
          ))}
        </ul>
      )}
      <span id={hintId} className="sr-only">
        Job page. Opens in your browser.
      </span>
    </div>
  );
}

/** GitHub and CI working together for the change that is running now. */
export function DeliveryCard({
  task,
  repo,
  offline = false,
}: {
  task: PipelineTaskItem | null;
  repo: string | null;
  offline?: boolean;
}) {
  if (!task) {
    return (
      <GlassCard title="Delivery" icon="FolderGit2">
        <EmptyState
          icon="FolderGit2"
          title="Nothing on its way yet"
          description="When a phase runs, its branch, pull request, CI checks, review, merge and release show here."
        />
      </GlassCard>
    );
  }
  const nodes = buildDeliveryFlow(task, repo, offline);
  const ci = buildCiSummary(task, offline, repo);
  const repoLabel = repo ?? "Repository not set";
  const sourceNote =
    ci.requirementsSource === "default"
      ? "Required checks come from NightShift's built-in list, not a project setting."
      : ci.requirementsSource === "empty"
        ? "This project's list of required checks is empty."
        : ci.requirementsSource === "unknown"
          ? "Required checks are unknown for this project."
          : null;
  return (
    <GlassCard title="Delivery" icon="FolderGit2">
      <p className="mb-2 truncate text-xs text-text-muted" data-testid="delivery-repo">
        {repoLabel}
        {task.headSha ? ` · head ${shortSha(task.headSha)}` : " · no head commit yet"}
      </p>
      {offline && (
        <p role="status" className="mb-2 text-xs text-status-warning" data-testid="delivery-offline">
          Cannot reach the engine. The results below may be out of date and are not counted as passed.
        </p>
      )}
      <ol className="flex flex-col gap-1" aria-label="Delivery steps">
        {nodes.map((node, i) => (
          <FlowStep key={node.id} node={node} last={i === nodes.length - 1} />
        ))}
      </ol>
      <CheckList title={`Required checks on commit ${ci.sha ? shortSha(ci.sha) : "(none yet)"}`} group={ci} testId="ci-pre-merge" />
      {sourceNote && <p className="mt-2 text-xs text-text-muted">{sourceNote}</p>}
      <LiveReadingPanel live={ci.live} />
      {ci.postMerge && (
        <CheckList
          title={ci.postMerge.sha ? `After merge, on commit ${shortSha(ci.postMerge.sha)}` : "After merge (merge commit not recorded)"}
          group={ci.postMerge}
          testId="ci-post-merge"
        />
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

/** The latest release on GitHub and the artifacts this run's CI listed, shown only when verified. */
export function DownloadsCard({
  releases,
  task,
  repo,
  offline = false,
}: {
  releases: PipelineReleaseVerification[];
  task: PipelineTaskItem | null;
  repo: string | null;
  offline?: boolean;
}) {
  const latest = releases[0] ?? null;
  const recordedFiles = latest ? recordedReleaseFiles(latest, task) : [];
  const ci = task ? buildCiSummary(task, offline, repo) : null;
  const checksUrl = repo && task?.prNumber ? `${githubBase(repo)}/pull/${task.prNumber}/checks` : null;
  const withArtifacts = (ci?.required ?? []).filter((c) => c.artifact.kind === "verified" || c.artifact.kind === "listed");
  const missingArtifacts = (ci?.required ?? []).filter((c) => c.state === "passed" && c.artifact.kind === "none");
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
            <span>Open this release on GitHub</span>
          </a>
          {recordedFiles.length > 0 ? (
            <p className="mt-2 text-xs text-text-muted" data-testid="release-file-recorded">
              Smoke test passed on {recordedFiles.join(", ")} (checksum recorded). NightShift has not confirmed this file
              is attached to the GitHub release, so open the release page to see what was published.
            </p>
          ) : (
            <p className="mt-2 text-xs text-text-muted" data-testid="release-asset-unverified">
              {latest.smokeStatus === "passed"
                ? "No release file is recorded for this build. Open the release page to see what was published."
                : "This build is not verified until its smoke test passes."}
            </p>
          )}
        </div>
      ) : (
        <p className="text-sm text-text-secondary">No release yet. Release files appear here after the first release step.</p>
      )}
      <div className="mt-3 border-t border-border-subtle pt-3" data-testid="run-artifacts">
        <p className="text-xs uppercase tracking-wider text-text-muted">This run's CI artifacts</p>
        {offline ? (
          <p className="mt-1 text-xs text-text-secondary">Cannot reach the engine, so artifacts are not confirmed.</p>
        ) : withArtifacts.length > 0 ? (
          <ul className="mt-2 flex flex-col gap-2">
            {withArtifacts.map((c) => (
              <li key={c.job} className="text-xs text-text-secondary" data-testid="run-artifact">
                <span className="font-mono text-text-primary">{c.job}</span>
                {": "}
                {c.artifact.kind === "verified" ? (
                  <a
                    className="rounded-sm underline underline-offset-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-focus-ring"
                    href={c.artifact.url}
                    target="_blank"
                    rel="noreferrer"
                  >
                    {c.artifact.label}
                  </a>
                ) : (
                  c.artifact.kind === "listed" && <span>{c.artifact.label}. Open the job page to browse them.</span>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-1 text-xs text-text-secondary">
            No verified artifact for this run
            {missingArtifacts.length > 0 ? `: ${missingArtifacts.map((c) => c.job).join(", ")} listed none` : ""}.
          </p>
        )}
        {checksUrl && (
          <a className={`${linkClass} mt-2`} href={checksUrl} target="_blank" rel="noreferrer">
            <Icon name="ArrowUpRight" size={16} />
            <span>Open the checks on GitHub</span>
          </a>
        )}
      </div>
    </GlassCard>
  );
}
