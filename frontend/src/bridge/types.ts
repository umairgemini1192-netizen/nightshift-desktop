export type ScenarioName =
  | "idle"
  | "first-run-live"
  | "running"
  | "running-elsewhere"
  | "coding"
  | "coding-stalled"
  | "failure"
  | "empty"
  | "gemini-logged-out"
  | "claude-limit"
  | "gh-logged-out"
  | "handoff"
  | "ci-healing"
  | "finished"
  | "governance"
  | "council-drafting"
  | "council-critique"
  | "council-final-ready"
  | "council-substitution";

export type AppRunState = "idle" | "running" | "paused" | "waiting" | "cooling" | "failed" | "done";

export interface ProjectSummary {
  id: string;
  name: string;
  repo: string;
}

export interface ModuleBadgeState {
  label: string;
  tone: "neutral" | "info" | "success" | "warning" | "danger";
}

export type NeedAttentionActionKind =
  | "approve_task"
  | "approve_combined_governance"
  | "rollback_release"
  | "configure_smoke_test"
  | "open_settings"
  | "open_runs"
  | "resume_run"
  | "fix_login";

export interface NeedAttentionItem {
  phase_id?: string;
  /** Plan that owns a parked phase; "resume" starts this plan. */
  plan_id?: string | null;
  task_id?: string;
  head_sha?: string;
  risk_class?: string;
  pr_number?: number;
  project_id?: string;
  repo?: string;
  release_tag?: string;
  previous_good_tag?: string;
  headline: string;
  detail: string;
  action: string;
  action_kind?: NeedAttentionActionKind;
  /** When the phase was parked (ISO time). Shown as "N days ago" so old cards do not look current. */
  parked_at?: string | null;
  /** Parked cards can be hidden with Dismiss; the record and history are kept. */
  dismissable?: boolean;
  /** Earlier stops with the same cause saved a fix. "seen" counts how often it stopped; nothing proves the fix worked. */
  known_fix?: { seen: number; fix: string };
}

export interface DoneTonightItem {
  phase_id: string;
  title: string;
  status: string;
  runners?: string[];
  pr_number?: number | null;
}

export interface UpcomingPhaseItem {
  phase_id: string;
  title: string;
  status: string;
}

export interface EngineUsageTonight {
  invocations: number;
  tokens: number;
  budgetPct?: number;
}

export interface GuardStatusItem {
  name: string;
  status: "pass" | "warn" | "fail";
  detail: string;
}

export interface DeckPayload {
  project_id: string;
  project_name: string;
  state: "idle" | "working" | "good" | "attention";
  headline: string;
  needs_you: NeedAttentionItem[];
  /** Every attention item, including ones beyond the few listed in needs_you. */
  needs_you_total?: number;
  /** The full list behind needs_you_total, so hidden warnings can still be opened. */
  needs_you_all?: NeedAttentionItem[];
  done_tonight: DoneTonightItem[];
  skipped?: UpcomingPhaseItem[];
  progress?: { done: number; total: number };
  now: {
    phase?: string | null;
    step?: string | null;
    engine?: string | null;
    why?: string | null;
    eta?: string | null;
    risk_class?: string | null;
    /** Id of the phase the hero card shows; Live steps follows the same phase. */
    phase_id?: string | null;
    pipeline_stage?: string | null;
    phase_started_at?: string | null;
    stage_started_at?: string | null;
    learning_eta?: boolean;
  };
  next: UpcomingPhaseItem[];
  usage_tonight: Record<string, EngineUsageTonight>;
  budget_tonight?: {
    freeOnlyMode: boolean;
    spentUsdEst: number;
    capUsdEst: number;
    invocations: number;
    maxInvocations: number;
    wallHours: number;
    maxHours: number;
    displayLine: string;
    isEstimate: boolean;
  };
  handoff_count: number;
  gold_saved_tonight?: {
    jobs_done: number;
    cost_saved_usd: number;
    tokens_saved: number;
    estimate_label: string;
  };
  token_savings_tonight?: TokenSavingsTonight;
  guards?: GuardStatusItem[];
  problems?: string | null;
  updated_at: string;
}

export interface LoginCheckItem {
  tool: string;
  state: string; // "Ready" | "Logged out" | "Limit reached" | "Not installed" | "Unknown (network)"
  detail: string;
  backAt?: string | null;
}

/** What the engine is doing right now, including the project it runs on (which may not be the one selected). */
export interface RunningNow {
  projectId: string | null;
  projectName: string;
  phaseId?: string | null;
  phaseTitle?: string | null;
  step: string;
  stepStartedAt?: string | null;
  runStartedAt?: string | null;
  isViewedProject: boolean;
}

export interface AppSnapshot {
  scenario: ScenarioName;
  runState: AppRunState;
  pauseReason?: string | null;
  headline: string;
  activeProjectId: string | null;
  projects: ProjectSummary[];
  activePhaseTitle: string | null;
  activeEngineLabel: string | null;
  etaEstimate: string | null;
  moduleBadges: Record<string, ModuleBadgeState>;
  deck?: DeckPayload;
  runningNow?: RunningNow | null;
  stopArmed?: boolean;
  stopFlagPresent?: boolean;
  logins?: Record<string, LoginCheckItem>;
}

export type BridgeEventCallback = (payload: unknown) => void;

export interface PlanPhase {
  id: string;
  title: string;
  branch: string;
  prompt: string;
  depends_on: string[];
  ladder: string;
  timeout_minutes: number;
  auto_merge: boolean;
  release_after_merge: boolean;
  require_codex_review?: boolean;
  force_rerun?: boolean;
  /** Set when the phase was retired: hidden from the list and skipped at Start run, history kept. */
  retired_at?: string | null;
  position?: number;
  implementer?: string;
  overrideImplementer?: string;
}

export interface RunSummary {
  id: string;
  title: string;
  projectId: string;
  status: string;
  phasesCount: number;
  phasesDone: number;
  phasesFailed: number;
  duration: string;
  aiUsed: string[];
  createdAt: string;
  updatedAt: string;
}

export interface RunPhaseItem {
  id: string;
  title: string;
  status: string;
  runner: string;
  reviewer?: string;
  retries?: number;
  minutes?: number;
  halt_cause?: string;
  pr_number?: number | null;
  pr_url?: string | null;
  branch?: string;
  duration?: string;
}

export interface RunArtifact {
  name: string;
  size: string;
  sha256?: string;
}

export interface RunDetail {
  run: RunSummary;
  digest: string;
  phases: RunPhaseItem[];
  artifacts: RunArtifact[];
}

export interface EngineItem {
  id: string;
  runner: string;
  name: string;
  model: string;
  /** Model that really runs; empty when the command passes no model and the CLI picks its own. */
  shownModel?: string;
  effort: "low" | "medium" | "high";
  costTier: "economy" | "standard" | "gold";
  state: "ready" | "cooling" | "no-login" | "unavailable";
  coolingUntil?: string | null;
  quotaUsedPct: number;
  skills: Record<string, number>;
  budget?: Record<string, number>;
  /** Calls the router allows today (max runs today x weekly %); null when there is no daily cap. */
  runsAllowedToday?: number | null;
  /** Calls this engine's runner has made today. */
  runsUsedToday?: number;
  /** A stricter cap from the runner-wide (model-less) row, which the router also enforces; null when none. */
  runnerCapAllowedToday?: number | null;
}

export interface RouterDecision {
  id: number;
  step: string;
  timestamp: string;
  chosen: string;
  reason: string;
  /** Role the decision was for (coder, reviewer, ...); empty for older decisions. */
  role?: string;
  provider?: string;
  model?: string;
}

export type InventoryRole = "planner" | "coder" | "triage" | "fixer" | "reviewer";

/** One AI engine in the "Who can do what" table (engines.inventory). */
export interface EngineInventoryRow {
  engineId: string;
  runner: string;
  provider: string;
  tier: string;
  /** Model that really runs; empty when the command lets the CLI choose. */
  model: string;
  enabled: boolean;
  installed: boolean;
  signedIn: string;
  signedInOk: boolean;
  limit: string;
  limitOk: boolean;
  ready: boolean;
  /** First thing that stops this engine; empty when ready. */
  blocker: string;
  roles: Record<InventoryRole, { ok: boolean; reason: string }>;
}

export interface ProjectConfigItem {
  id: string;
  name: string;
  repo: string;
  local_path: string;
  build_rules?: string;
  artifact_glob?: string;
  output_dir?: string;
  smoke_command?: string;
}

export interface CouncilRoleState {
  role: "draft" | "critique" | "final";
  engineId: string;
  name: string;
  model: string;
  state: "waiting" | "active" | "done" | "skipped";
  substituted: boolean;
  substitutionReason?: string;
  elapsedSeconds: number;
  tokensEstimate: number;
  costUsdEstimate: number;
  notes: string[];
  issues?: string[];
  tradeoffSummary?: string;
  phases: Array<{
    id: string;
    title: string;
    prompt: string;
    branch: string;
    depends_on: string[];
    size: string;
    timeout_minutes: number;
  }>;
}

export interface CouncilSessionData {
  goal: string;
  planId: string;
  roles: {
    draft: CouncilRoleState;
    critique: CouncilRoleState;
    final: CouncilRoleState;
  };
  diffSummary: string;
  tradeoffSummary: string;
}

export interface PhoneStatusSettings {
  enabled: boolean;
  url: string;
  hasSecret: boolean;
  lastResult: string;
  lastResultAt: string;
}

export interface PhoneStatusTestResult {
  ok: boolean;
  lastResult: string;
  lastResultAt: string;
}

export interface TokenSavingsToolItem {
  tool: string;
  enabled: boolean;
  autoDisabled: boolean;
  tokensSavedTonight: number;
  estimateLabel: string;
  abAction: "keep_enabled" | "auto_disable" | "keep_measuring";
  abReason: string;
  warning: string;
}

export interface TokenSavingsTonight {
  totalTokensSaved: number;
  estimateLabel: string;
  perTool: TokenSavingsToolItem[];
  warnings: string[];
  isEstimate: boolean;
}

export interface TokenOptimizerToolItem {
  name: string;
  displayName: string;
  role: string;
  version: string;
  artifact: string;
  sha256: string;
  license: string;
  runners: string[];
  catalogueOnly: boolean;
  isolationGateRequired: boolean;
  isolationPassed: boolean;
  isolationMethod: string;
  sha256Verified: boolean;
  enabled: boolean;
  autoDisabled: boolean;
  status:
    | "enabled"
    | "disabled"
    | "auto_disabled"
    | "isolation_blocked"
    | "not_installed"
    | "hash_mismatch"
    | "catalogue_only";
  warning: string;
  tokensSavedTonight: number;
  estimateLabel: string;
  abAction: "keep_enabled" | "auto_disable" | "keep_measuring";
  abReason: string;
}

export interface TokenOptimizerState {
  tools: TokenOptimizerToolItem[];
  totalTokensSaved: number;
  estimateLabel: string;
  warnings: string[];
  toolsRoot: string;
  telemetryOff: boolean;
  isEstimate: boolean;
  probeResult?: {
    passed: boolean;
    method: string;
    reason: string;
    globalConfigModified: boolean;
    candidatesTried: string[];
  };
}

export type MaturityLabel = "Implemented" | "Integration-tested" | "Production-proven";

export interface PipelineStageSegmentItem {
  id: string;
  label: string;
  role: string;
  executor: string;
  status: "done" | "running" | "failed" | "blocked" | "pending";
}

export interface PipelineEvidenceItem {
  id: number;
  kind: string;
  source: string;
  commitSha: string;
  durationSeconds: number;
  verified: boolean;
  rejectionReason: string;
  /** The provider's own build id for the job (empty when none was recorded). */
  buildId?: string;
  /** The provider's raw job status such as success, failed, running, skipped. */
  jobStatus?: string;
  /** Which CI service reported the job; empty when it could not be established. */
  provider?: "circleci" | "github_actions" | "";
  /** The provider's page for the job; empty when none was recorded. */
  detailsUrl?: string;
  /** The provider's workflow run id for this job (GitHub Actions); empty when not recorded. */
  workflowRunId?: string;
  /** How many jobs shared that workflow run; artifacts of a shared run cannot be tied to one job. */
  workflowRunJobCount?: number;
  /** Artifacts the provider listed for this job's run. */
  artifacts?: PipelineEvidenceArtifact[];
}

export interface PipelineEvidenceArtifact {
  path: string;
  sizeBytes: number;
  buildId: string;
  url: string;
  /** "job" artifacts belong to one job's build; "workflow_run" artifacts belong to a whole workflow run. */
  scope?: "job" | "workflow_run";
}

export interface PipelineCiRequirements {
  jobs: string[];
  /**
   * "project" a configured list, "default" the gate's built-in list, "empty" an explicitly empty list (the
   * gate fails closed on it), "unknown" could not be resolved.
   */
  source: "project" | "default" | "empty" | "unknown";
}

/**
 * A live reading of one CI job (or, with a blank job, the whole watch) for an exact repository and pull
 * request head. Display only: it is kept apart from the verified evidence the merge gate reads.
 */
export interface PipelineCiObservation {
  repo: string;
  /** The head commit that was being watched. */
  headSha: string;
  /** The commit the provider's result belongs to; differs from headSha when the result is for another commit. */
  observedSha: string;
  provider: "circleci" | "github_actions" | "";
  /** Blank for a whole-watch state. */
  job: string;
  /** The provider's job status, or "unavailable" or "head_changed" for a whole-watch state. */
  status: string;
  detailsUrl: string;
  buildId: string;
  note: string;
  observedAt: string;
}

export interface PipelineAttemptItem {
  id: number;
  stage: string;
  role: string;
  engineId: string;
  provider: string;
  outcome: string;
  wallSeconds: number;
  decisionReason: string;
  outputRef: string;
}

export interface PipelineTaskItem {
  id: string;
  phaseId: string;
  title: string;
  branch: string;
  status: string;
  riskClass: string;
  prNumber?: number | null;
  /** Seconds each finished stage took (from status history; a stage's own attempts win). */
  stageSeconds?: Record<string, number>;
  /** Seconds of triage, fix and review inside the verification still running (0 when not verifying). */
  openStageOperationSeconds?: number;
  /** Running task only: files the agent changed so far in its worktree (null when the folder can't be read). */
  worktreeFilesChanged?: number | null;
  /** Running task only: time of the newest change in the worktree, ISO; null when nothing changed yet. */
  worktreeLastChangeAt?: string | null;
  /** Running task only: how long without activity before the runner's watchdog stops it. */
  idleLimitSeconds?: number;
  /** Full 40-character commit id of the pull request head. */
  headSha: string;
  /** Full 40-character merge commit id recorded for this task; empty before the merge. */
  mergeSha?: string;
  contractSha256: string;
  contributingProviders: string[];
  reviewerProvider?: string | null;
  maturity: MaturityLabel;
  stages: PipelineStageSegmentItem[];
  stageStartedAt?: string | null;
  evidence: PipelineEvidenceItem[];
  ciRequirements?: PipelineCiRequirements;
  /** Live CI readings recorded while the engine watched this task's pull request. Not merge evidence. */
  ciObservations?: PipelineCiObservation[];
  /** The head the CI watcher read most recently (moves past headSha after a fix push). Display only. */
  ciWatchHeadSha?: string;
  ciProvider?: "circleci" | "github_actions" | "unknown";
  tokensEstimate: number;
  ciMinutesEstimate: number;
  costUsdEstimate: number;
  wallSeconds: number;
  attempts: PipelineAttemptItem[];
  blockReason?: string;
  blockDetail?: string;
}

export interface PipelineModelScore {
  engineId: string;
  model: string;
  role: string;
  riskClass: string;
  tier: "economy" | "standard" | "gold";
  sampleTasks: number;
  acceptedTasks: number;
  acceptanceRatePct: number;
  avgRetries: number;
  regressionRatePct: number;
  costPerAcceptedUsdEst: number;
  benchmarkGraduated: boolean;
  graduationStatus: "graduated" | "benchmarking" | "demoted";
  graduationLabel: string;
  thresholdPct: number;
  isEstimate: boolean;
}

export interface PipelineStageMaturity {
  stage: string;
  label: string;
  role: string;
  executor: string;
  maturity: MaturityLabel;
  evidence: string;
}

export interface PipelineReleaseVerification {
  tag: string;
  repo: string;
  taskId?: string | null;
  /** Full 40-character merge commit id the release was built from. */
  mergeSha: string;
  /** SHA-256 of the released asset recorded at verification; empty when none was recorded. */
  artifactSha256?: string;
  /** Asset file names recorded by a passed smoke test on this exact merge commit. */
  assetNames?: string[];
  previousGoodTag?: string | null;
  smokeStatus: "pending" | "passed" | "failed" | "rolled_back";
  smokeDetail: string;
  verifiedAt?: string | null;
  rolledBackAt?: string | null;
}

export interface PipelineLedgerOverview {
  summary: {
    acceptedChanges30d: number;
    costPerAcceptedUsdEst: number;
    regressionRatePct: number;
    goldSavedTasks: number;
    freeOnlyMode: boolean;
    monthlyBudget: {
      spentUsdEst: number;
      capUsdEst: number;
      monthLabel: string;
      isEstimate: boolean;
    };
    tonightBudget: {
      freeOnlyMode: boolean;
      spentUsdEst: number;
      capUsdEst: number;
      invocations: number;
      maxInvocations: number;
      wallHours: number;
      maxHours: number;
      displayLine: string;
      isEstimate: boolean;
    };
    isEstimate: boolean;
  };
  activeTasks: PipelineTaskItem[];
  modelScores: PipelineModelScore[];
  taskLedger: PipelineTaskItem[];
  stageMaturity: PipelineStageMaturity[];
  releaseVerifications: PipelineReleaseVerification[];
}

export interface Bridge {
  call<T = unknown>(method: string, args?: Record<string, unknown>): Promise<T>;
  subscribe(event: string, cb: BridgeEventCallback): () => void;
}
export interface Lesson {
  id: string;
  kind: "check" | "lesson";
  text: string;
  tags: Record<string, string[]>;
  replay: Record<string, unknown>;
  created_at: string;
  archived_at: string | null;
}

export interface LessonRepeatRate {
  occurrences: number;
  repeats: number;
  rate: number;
}

export type LedgerScope = "phase" | "night" | "project";
export interface LedgerInterval {
  start: string; end: string; phase: string | null; task: string | null;
  stage: string | null; engine: string | null; attempt_id: number | null;
  kind: string; classification: "working" | "waiting" | "unknown";
}
export interface LedgerError {
  source: string; value: string; error_type: string; record: Record<string, unknown>;
}
export interface LedgerErrors { classified: LedgerError[]; unclassified: LedgerError[]; }
export interface LedgerSummary {
  time_seconds: Record<string, number>; time_by_kind: Record<string, number>;
  errors_by_type: Record<string, number>; errors_by_engine: Record<string, number>;
  repeat_errors: { error_type: string; signature: string; occurrences: number }[];
  unclassified: LedgerError[];
}
export interface PhaseRunRecord {
  phase_id: string;
  phase_title: string;
  plan_id: string;
  project_id: string;
  status: string;
  engine: string;
  reviewer: string;
  retries: number;
  minutes: number;
  halt_cause: string;
  halt_category: string;
  recorded_at: string;
}
export interface WeeklyHaltCause {
  cause: string;
  title: string;
  count: number;
  affected_phases: number;
  summary: string;
  proposed_fix: string;
}
export interface WeeklyHaltReport {
  window_days: number;
  generated_at: string;
  total_halts: number;
  causes: WeeklyHaltCause[];
  plain_text: string;
}
