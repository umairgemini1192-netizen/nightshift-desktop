import type { AppSnapshot, LoginCheckItem, ScenarioName } from "./types";

export const SCENARIO_NAMES: readonly ScenarioName[] = [
  "idle",
  "running",
  "first-run-live",
  "failure",
  "empty",
  "gemini-logged-out",
  "claude-limit",
  "gh-logged-out",
  "handoff",
  "ci-healing",
  "finished",
  "governance",
  "review-fix-blocked",
  "council-drafting",
  "council-critique",
  "council-final-ready",
  "council-substitution",
] as const;

const DEFAULT_READY_LOGINS: Record<string, LoginCheckItem> = {
  git: { tool: "git", state: "Ready", detail: "git ls-remote verified" },
  gh: { tool: "gh", state: "Ready", detail: "gh auth status verified" },
  agy: { tool: "agy", state: "Ready", detail: "Antigravity CLI ready" },
  gemini: { tool: "gemini", state: "Ready", detail: "Gemini CLI ready" },
  codex: { tool: "codex", state: "Ready", detail: "Codex CLI ready" },
  claude: { tool: "claude", state: "Ready", detail: "Claude Code ready" },
};

export const SCENARIO_FIXTURES = {
  idle: {
    scenario: "idle",
    runState: "idle",
    headline: "Night-Shift Desktop is ready for tonight.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
      { id: "drivelift-android", name: "DriveLift Android", repo: "owner/drivelift-android" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: null,
    etaEstimate: null,
    moduleBadges: {
      "mission-control": { label: "Idle", tone: "neutral" },
      "plan-builder": { label: "5 phases", tone: "neutral" },
      "engines-quota": { label: "4 ready", tone: "success" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "idle",
      headline: "Night-Shift Desktop is ready for tonight.",
      needs_you: [],
      done_tonight: [],
      now: { phase: null, step: null, engine: null, why: null, eta: null },
      next: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "pending" },
        { phase_id: "p2", title: "Phase 2: Database schema migrations", status: "pending" },
        { phase_id: "p3", title: "Phase 3: Core shell and design tokens", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 0, tokens: 0, budgetPct: 0 },
        gemini: { invocations: 0, tokens: 0, budgetPct: 0 },
        codex: { invocations: 0, tokens: 0, budgetPct: 0 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 0,
      gold_saved_tonight: {
        jobs_done: 3,
        cost_saved_usd: 0.9,
        tokens_saved: 45000,
        estimate_label: "$0.90 gold saved tonight (estimate)",
      },
      token_savings_tonight: {
        totalTokensSaved: 18400,
        estimateLabel: "~18,400 tokens saved tonight (estimate)",
        perTool: [
          {
            tool: "repomix",
            enabled: true,
            autoDisabled: false,
            tokensSavedTonight: 14200,
            estimateLabel: "~14,200 tokens saved (estimate)",
            abAction: "keep_enabled",
            abReason: "repomix cut ~7,100 tokens per backend phase (estimate) with no extra retries.",
            warning: "",
          },
          {
            tool: "rtk-oss",
            enabled: true,
            autoDisabled: false,
            tokensSavedTonight: 4200,
            estimateLabel: "~4,200 tokens saved (estimate)",
            abAction: "keep_enabled",
            abReason: "rtk-oss cut ~2,100 tokens per backend phase (estimate) on test output.",
            warning: "",
          },
        ],
        warnings: [
          "agy-fast stayed disabled because Antigravity could not load it per run without modifying ~/.gemini/config.",
        ],
        isEstimate: true,
      },
      guards: [
        { name: "Branch protection", status: "pass", detail: "Required checks active on main" },
        { name: "Diff guards", status: "pass", detail: "Zero test deletions or weakened checks" },
        { name: "Secrets check", status: "pass", detail: "High-entropy secrets scan ready" },
      ],
      updated_at: new Date().toISOString(),
    },
  },

  running: {
    scenario: "running",
    runState: "running",
    headline: "All good - 2 of 5 phases merged, 1 running, finishing ~04:15 (estimate from past runs).",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
      { id: "drivelift-android", name: "DriveLift Android", repo: "owner/drivelift-android" },
    ],
    activePhaseTitle: "Phase 3: Core shell and design tokens",
    activeEngineLabel: "Antigravity (medium effort)",
    etaEstimate: "~1 h 25 m left (estimate from past runs)",
    moduleBadges: {
      "mission-control": { label: "Running", tone: "info" },
      "plan-builder": { label: "2 / 5", tone: "info" },
      "engines-quota": { label: "4 ready", tone: "success" },
    },
    runningNow: {
      projectId: "nightshift-desktop",
      projectName: "Night-Shift Desktop",
      phaseId: "p3",
      phaseTitle: "Phase 3: Core shell and design tokens",
      step: "Waiting for CI checks to finish",
      stepStartedAt: new Date(Date.now() - 125000).toISOString(),
      runStartedAt: new Date(Date.now() - 1800000).toISOString(),
      isViewedProject: true,
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "working",
      headline: "All good - 2 of 5 phases merged, 1 running, finishing ~04:15 (estimate from past runs).",
      needs_you: [],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "merged", runners: ["agy"], pr_number: 10 },
        { phase_id: "p2", title: "Phase 2: Database schema migrations", status: "merged", runners: ["gemini"], pr_number: 11 },
      ],
      skipped: [{ phase_id: "prior", title: "Previously merged phase", status: "merged" }],
      progress: { done: 2, total: 5 },
      now: {
        phase_started_at: new Date(Date.now() - 240000).toISOString(),
        stage_started_at: new Date(Date.now() - 125000).toISOString(),
        phase: "Phase 3: Core shell and design tokens",
        step: "Antigravity is writing implementation code",
        engine: "Antigravity (medium effort)",
        why: "Assigned by plan as primary implementer for UI components",
        eta: "~1 h 25 m left (estimate from past runs)",
      },
      next: [
        { phase_id: "p4", title: "Phase 4: Mission control live status deck", status: "pending" },
        { phase_id: "p5", title: "Phase 5: Release packaging and verification", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 4, tokens: 32000, budgetPct: 35 },
        gemini: { invocations: 3, tokens: 28000, budgetPct: 20 },
        codex: { invocations: 1, tokens: 12000, budgetPct: 15 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 0,
      gold_saved_tonight: {
        jobs_done: 3,
        cost_saved_usd: 0.9,
        tokens_saved: 45000,
        estimate_label: "$0.90 gold saved tonight (estimate)",
      },
      token_savings_tonight: {
        totalTokensSaved: 18400,
        estimateLabel: "~18,400 tokens saved tonight (estimate)",
        perTool: [
          {
            tool: "repomix",
            enabled: true,
            autoDisabled: false,
            tokensSavedTonight: 14200,
            estimateLabel: "~14,200 tokens saved (estimate)",
            abAction: "keep_enabled",
            abReason: "repomix cut ~7,100 tokens per backend phase (estimate) with no extra retries.",
            warning: "",
          },
          {
            tool: "rtk-oss",
            enabled: true,
            autoDisabled: false,
            tokensSavedTonight: 4200,
            estimateLabel: "~4,200 tokens saved (estimate)",
            abAction: "keep_enabled",
            abReason: "rtk-oss cut ~2,100 tokens per backend phase (estimate) on test output.",
            warning: "",
          },
        ],
        warnings: [
          "agy-fast stayed disabled because Antigravity could not load it per run without modifying ~/.gemini/config.",
        ],
        isEstimate: true,
      },
      guards: [
        { name: "Branch protection", status: "pass", detail: "Required checks active on main" },
        { name: "Diff guards", status: "pass", detail: "Zero test deletions or weakened checks" },
        { name: "Tests verified", status: "pass", detail: "Automated deliverable check verified" },
      ],
      updated_at: new Date().toISOString(),
    },
  },

  failure: {
    scenario: "failure",
    runState: "failed",
    headline: "Needs you - 1 phase parked: login change failed review twice. Stacked phases continue.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
      { id: "drivelift-android", name: "DriveLift Android", repo: "owner/drivelift-android" },
    ],
    activePhaseTitle: "Phase 3: Stacked UI fixes",
    activeEngineLabel: "Codex (continuing on stacked branch)",
    etaEstimate: "Paused on parked phase",
    moduleBadges: {
      "mission-control": { label: "1 parked", tone: "danger" },
      "runs-history": { label: "Attention", tone: "warning" },
      "engines-quota": { label: "4 ready", tone: "success" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "attention",
      headline: "Needs you - 1 phase parked: login change failed review twice. Stacked phases continue.",
      needs_you: [
        {
          phase_id: "p2",
          headline: "Phase 2 is parked",
          detail: "Login change failed review twice on P1 security gate.",
          action: "Inspect logs and resume",
          parked_at: new Date(Date.now() - 2 * 86400000).toISOString(),
          dismissable: true,
          known_fix: { seen: 3, fix: "Check GitHub access, then resume" },
        },
      ],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "merged", runners: ["agy"], pr_number: 10 },
        { phase_id: "p2", title: "Phase 2: Login health checks", status: "parked", runners: ["gemini", "codex"], pr_number: 12 },
      ],
      now: {
        phase: "Phase 3: Stacked UI fixes",
        step: "Codex implementing on stacked branch",
        engine: "Codex (medium effort)",
        why: "Independent stacked child continuing from Phase 2 branch",
        eta: "Paused on parked phase",
      },
      next: [
        { phase_id: "p4", title: "Phase 4: Mission control live status deck", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 3, tokens: 24000, budgetPct: 25 },
        gemini: { invocations: 4, tokens: 41000, budgetPct: 40 },
        codex: { invocations: 3, tokens: 35000, budgetPct: 30 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 1,
      token_savings_tonight: {
        totalTokensSaved: 9200,
        estimateLabel: "~9,200 tokens saved tonight (estimate)",
        perTool: [
          {
            tool: "repomix",
            enabled: true,
            autoDisabled: false,
            tokensSavedTonight: 9200,
            estimateLabel: "~9,200 tokens saved (estimate)",
            abAction: "keep_enabled",
            abReason: "repomix cut ~4,600 tokens per backend phase (estimate).",
            warning: "",
          },
          {
            tool: "rtk-oss",
            enabled: false,
            autoDisabled: true,
            tokensSavedTonight: 0,
            estimateLabel: "~0 tokens saved (estimate)",
            abAction: "auto_disable",
            abReason: "rtk-oss was switched off automatically: retry turns rose from 0.3 to 1.0.",
            warning: "rtk-oss was switched off automatically: retry turns rose from 0.3 to 1.0.",
          },
        ],
        warnings: [
          "ccusage did not report Antigravity usage; falling back to CLI JSON usage and run counts for Antigravity.",
          "rtk-oss was switched off automatically: retry turns rose from 0.3 to 1.0.",
        ],
        isEstimate: true,
      },
      guards: [
        { name: "Diff guards", status: "warn", detail: "Phase 2 open P1 review finding pending" },
        { name: "Branch protection", status: "pass", detail: "main branch protection verified" },
      ],
      problems: "Phase 2 parked after two P1 review findings. Stacked child branches remain resumable.",
      updated_at: new Date().toISOString(),
    },
  },

  empty: {
    scenario: "empty",
    runState: "idle",
    headline: "No project connected yet. Add a repository in Settings to begin.",
    activeProjectId: null,
    projects: [],
    activePhaseTitle: null,
    activeEngineLabel: null,
    etaEstimate: null,
    moduleBadges: {
      "mission-control": { label: "Empty", tone: "neutral" },
    },
    stopArmed: false,
    logins: {},
    deck: undefined,
  },

  "gemini-logged-out": {
    scenario: "gemini-logged-out",
    runState: "idle",
    headline: "Readiness note: Gemini is logged out. The night will continue with Antigravity, GPT, and Claude.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: null,
    etaEstimate: null,
    moduleBadges: {
      "mission-control": { label: "1 logged out", tone: "warning" },
      "engines-quota": { label: "1 logged out", tone: "warning" },
    },
    stopArmed: false,
    logins: {
      ...structuredClone(DEFAULT_READY_LOGINS),
      gemini: {
        tool: "gemini",
        state: "Logged out",
        detail: "Run 'gemini' in terminal to log in",
      },
    },
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "attention",
      headline: "Readiness note: Gemini is logged out. The night will continue with Antigravity, GPT, and Claude.",
      needs_you: [
        {
          headline: "Gemini CLI logged out",
          detail: "Gemini is not logged in. Priority list will bypass Gemini tonight.",
          action: "Fix now",
        },
      ],
      done_tonight: [],
      now: { phase: null, step: null, engine: null, why: null, eta: null },
      next: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 0, tokens: 0, budgetPct: 0 },
        gemini: { invocations: 0, tokens: 0, budgetPct: 0 },
        codex: { invocations: 0, tokens: 0, budgetPct: 0 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 0,
      updated_at: new Date().toISOString(),
    },
  },

  "claude-limit": {
    scenario: "claude-limit",
    runState: "running",
    headline: "All good - Claude reached quota limit, cooling down until 03:10. Fallback engines active.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: "Phase 2: Database schema migrations",
    activeEngineLabel: "Antigravity (medium effort)",
    etaEstimate: "~50 m left (estimate from past runs)",
    moduleBadges: {
      "mission-control": { label: "Running", tone: "info" },
      "engines-quota": { label: "1 cooling", tone: "warning" },
    },
    stopArmed: false,
    logins: {
      ...structuredClone(DEFAULT_READY_LOGINS),
      claude: {
        tool: "claude",
        state: "Limit reached",
        detail: "Weekly limit threshold reached",
        backAt: "03:10",
      },
    },
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "working",
      headline: "All good - Claude reached quota limit, cooling down until 03:10. Fallback engines active.",
      needs_you: [],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Environment setup", status: "merged", runners: ["agy"], pr_number: 10 },
      ],
      now: {
        phase: "Phase 2: Database schema migrations",
        step: "Antigravity implementing migration scripts",
        engine: "Antigravity (medium effort)",
        why: "Claude cooling down until 03:10; Antigravity took over from priority list",
        eta: "~50 m left (estimate from past runs)",
      },
      next: [
        { phase_id: "p3", title: "Phase 3: Core shell and design tokens", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 3, tokens: 22000, budgetPct: 25 },
        gemini: { invocations: 0, tokens: 0, budgetPct: 0 },
        codex: { invocations: 0, tokens: 0, budgetPct: 0 },
        claude: { invocations: 2, tokens: 48000, budgetPct: 95 },
      },
      handoff_count: 1,
      problems: "Claude cooling down until 03:10. Fast switch-back armed.",
      updated_at: new Date().toISOString(),
    },
  },

  "gh-logged-out": {
    scenario: "gh-logged-out",
    runState: "failed",
    headline: "Needs you - GitHub CLI is logged out. Pausing run until auth returns.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: "Phase 1: Environment & auth verification",
    activeEngineLabel: "Paused for GitHub auth",
    etaEstimate: "Paused on GitHub CLI auth",
    moduleBadges: {
      "mission-control": { label: "gh logged out", tone: "danger" },
      "engines-quota": { label: "gh logged out", tone: "danger" },
    },
    stopArmed: false,
    logins: {
      ...structuredClone(DEFAULT_READY_LOGINS),
      gh: {
        tool: "gh",
        state: "Logged out",
        detail: "Run 'gh auth login' to authenticate GitHub CLI",
      },
    },
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "attention",
      headline: "Needs you - GitHub CLI is logged out. Pausing run until auth returns.",
      needs_you: [
        {
          headline: "GitHub CLI logged out",
          detail: "Cannot push branches or watch CI while GitHub CLI is logged out.",
          action: "Fix now",
        },
      ],
      done_tonight: [],
      now: {
        phase: "Phase 1: Environment & auth verification",
        step: "Paused waiting for GitHub CLI authentication",
        engine: "Paused",
        why: "GitHub auth token expired during pre-flight check",
        eta: "Paused",
      },
      next: [],
      usage_tonight: {
        agy: { invocations: 0, tokens: 0, budgetPct: 0 },
        gemini: { invocations: 0, tokens: 0, budgetPct: 0 },
        codex: { invocations: 0, tokens: 0, budgetPct: 0 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 0,
      problems: "GitHub CLI authentication required before any PR can be created.",
      updated_at: new Date().toISOString(),
    },
  },

  handoff: {
    scenario: "handoff",
    runState: "running",
    headline: "Working on Phase 2 - Claude exhausted mid-phase. Antigravity continuing from Claude checkpoint.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: "Phase 2: Database schema migrations",
    activeEngineLabel: "Antigravity (continuing from Claude checkpoint)",
    etaEstimate: "~45 m left (estimate from past runs)",
    moduleBadges: {
      "mission-control": { label: "Handoff", tone: "info" },
      "plan-builder": { label: "1 / 4", tone: "info" },
      "engines-quota": { label: "1 cooling", tone: "warning" },
    },
    stopArmed: false,
    logins: {
      ...structuredClone(DEFAULT_READY_LOGINS),
      claude: {
        tool: "claude",
        state: "Limit reached",
        detail: "Cooling down until 04:00",
        backAt: "04:00",
      },
    },
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "working",
      headline: "Working on Phase 2 - Claude exhausted mid-phase. Antigravity continuing from Claude checkpoint.",
      needs_you: [],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "merged", runners: ["agy"], pr_number: 10 },
      ],
      now: {
        phase: "Phase 2: Database schema migrations",
        step: "Antigravity continuing from Claude checkpoint",
        engine: "Antigravity (medium effort)",
        why: "Claude Code hit limit at 01:42; checkpoint created and pushed. Fast switch-back armed.",
        eta: "~45 m left (estimate from past runs)",
      },
      next: [
        { phase_id: "p3", title: "Phase 3: Core shell and design tokens", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 2, tokens: 16000, budgetPct: 18 },
        gemini: { invocations: 0, tokens: 0, budgetPct: 0 },
        codex: { invocations: 0, tokens: 0, budgetPct: 0 },
        claude: { invocations: 3, tokens: 55000, budgetPct: 90 },
      },
      handoff_count: 1,
      problems: "Claude Code exhausted mid-phase. Antigravity continuing from checkpoint; switch-back ready at 04:00.",
      updated_at: new Date().toISOString(),
    },
  },

  "ci-healing": {
    scenario: "ci-healing",
    runState: "running",
    headline: "Self-healing CI failure - Round 1 of 4. Fresh eyes rotated to Codex.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: "Phase 3: Core shell and design tokens",
    activeEngineLabel: "Codex (fixing failing tests)",
    etaEstimate: "~20 m left (estimate from past runs)",
    moduleBadges: {
      "mission-control": { label: "CI Fixing", tone: "info" },
      "plan-builder": { label: "2 / 5", tone: "info" },
      "engines-quota": { label: "4 ready", tone: "success" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "working",
      headline: "Self-healing CI failure - Round 1 of 4. Fresh eyes rotated to Codex.",
      needs_you: [],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Setup", status: "merged", runners: ["agy"], pr_number: 10 },
        { phase_id: "p2", title: "Phase 2: Database", status: "merged", runners: ["gemini"], pr_number: 11 },
      ],
      now: {
        phase: "Phase 3: Core shell and design tokens",
        step: "Codex fixing failing tests from CI log",
        engine: "Codex (medium effort)",
        why: "CI failed on unit tests; fresh eyes rotation chose Codex for fix round 1 of 4",
        eta: "~20 m left (estimate from past runs)",
      },
      next: [
        { phase_id: "p4", title: "Phase 4: Mission control live status deck", status: "pending" },
      ],
      usage_tonight: {
        agy: { invocations: 4, tokens: 32000, budgetPct: 35 },
        gemini: { invocations: 2, tokens: 19000, budgetPct: 15 },
        codex: { invocations: 2, tokens: 21000, budgetPct: 20 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 0,
      problems: "Self-healing CI failure: 1 failing test in test_bridge_events.py. Fix commit underway.",
      updated_at: new Date().toISOString(),
    },
  },

  finished: {
    scenario: "finished",
    runState: "done",
    headline: "All 5 phases merged cleanly tonight. Release preview.44 ready.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: null,
    etaEstimate: "Run finished",
    moduleBadges: {
      "mission-control": { label: "Done", tone: "success" },
      "plan-builder": { label: "5 / 5", tone: "success" },
      "runs-history": { label: "Complete", tone: "success" },
      "engines-quota": { label: "4 ready", tone: "success" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "good",
      headline: "All 5 phases merged cleanly tonight. Release preview.44 ready.",
      needs_you: [],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "merged", runners: ["agy"], pr_number: 10 },
        { phase_id: "p2", title: "Phase 2: Database schema migrations", status: "merged", runners: ["gemini"], pr_number: 11 },
        { phase_id: "p3", title: "Phase 3: Core shell and design tokens", status: "merged", runners: ["agy"], pr_number: 12 },
        { phase_id: "p4", title: "Phase 4: Mission control live status deck", status: "merged", runners: ["codex"], pr_number: 13 },
        { phase_id: "p5", title: "Phase 5: Release packaging and verification", status: "merged", runners: ["claude"], pr_number: 14 },
      ],
      now: { phase: null, step: null, engine: null, why: null, eta: null },
      next: [],
      usage_tonight: {
        agy: { invocations: 6, tokens: 48000, budgetPct: 45 },
        gemini: { invocations: 4, tokens: 34000, budgetPct: 30 },
        codex: { invocations: 3, tokens: 29000, budgetPct: 25 },
        claude: { invocations: 1, tokens: 18000, budgetPct: 20 },
      },
      handoff_count: 1,
      gold_saved_tonight: {
        jobs_done: 5,
        cost_saved_usd: 1.5,
        tokens_saved: 75000,
        estimate_label: "$1.50 gold saved tonight (estimate)",
      },
      updated_at: new Date().toISOString(),
    },
  },

  governance: {
    scenario: "governance",
    runState: "failed",
    headline: "Needs you - 1 PR awaits owner approval, 1 release failed smoke verification, 1 smoke command missing.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
      { id: "drivelift-android", name: "DriveLift Android", repo: "owner/drivelift-android" },
    ],
    activePhaseTitle: "Phase 5: Release packaging and verification",
    activeEngineLabel: "Paused for owner governance decision",
    etaEstimate: "Waiting for owner action",
    moduleBadges: {
      "mission-control": { label: "3 actions", tone: "danger" },
      "runs-history": { label: "Attention", tone: "warning" },
      "engines-quota": { label: "4 ready", tone: "success" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
    deck: {
      project_id: "nightshift-desktop",
      project_name: "Night-Shift Desktop",
      state: "attention",
      headline: "Needs you - 1 PR awaits owner approval, 1 release failed smoke verification, 1 smoke command missing.",
      needs_you: [
        {
          phase_id: "p-gov",
          task_id: "t-gov-1",
          head_sha: "abc1234deadbeef",
          risk_class: "governance",
          pr_number: 42,
          project_id: "nightshift-desktop",
          headline: "Governance PR #42 needs your approval before merge",
          detail: "Changes test files and requires explicit owner approval.",
          action: "Review & Approve",
          action_kind: "approve_task",
        },
        {
          phase_id: "release:owner/nightshift-desktop:v1.0.0-preview.2",
          project_id: "nightshift-desktop",
          repo: "owner/nightshift-desktop",
          release_tag: "v1.0.0-preview.2",
          previous_good_tag: "v1.0.0-preview.1",
          headline: "Release v1.0.0-preview.2 failed launch smoke test",
          detail: "App exited with code 1. Previous good release: v1.0.0-preview.1.",
          action: "Roll back release",
          action_kind: "rollback_release",
        },
        {
          phase_id: "p-smoke",
          task_id: "t-smoke-1",
          project_id: "nightshift-desktop",
          headline: "Release smoke test blocked (v1.0.0-preview.3)",
          detail: "No post-release launch/smoke command is configured.",
          action: "Configure smoke test",
          action_kind: "configure_smoke_test",
        },
      ],
      done_tonight: [
        { phase_id: "p1", title: "Phase 1: Environment & auth verification", status: "merged", runners: ["agy"], pr_number: 10 },
        { phase_id: "p2", title: "Phase 2: Database schema migrations", status: "merged", runners: ["gemini"], pr_number: 11 },
      ],
      now: {
        phase: "Phase 5: Release packaging and verification",
        step: "Paused waiting for governance approval and release verification",
        engine: "Paused",
        why: "High-risk test changes require owner approval and v1.0.0-preview.2 failed launch smoke verification",
        eta: "Waiting for owner action",
      },
      next: [],
      usage_tonight: {
        agy: { invocations: 4, tokens: 32000, budgetPct: 35 },
        gemini: { invocations: 3, tokens: 26000, budgetPct: 22 },
        codex: { invocations: 2, tokens: 18000, budgetPct: 18 },
        claude: { invocations: 0, tokens: 0, budgetPct: 0 },
      },
      handoff_count: 0,
      guards: [
        { name: "Governance gate", status: "warn", detail: "PR #42 awaiting explicit owner approval" },
        { name: "Smoke check", status: "fail", detail: "Release v1.0.0-preview.2 failed launch smoke test" },
        { name: "Branch protection", status: "pass", detail: "main branch protection verified" },
      ],
      problems: "Owner approval and release smoke verification are required before continuing.",
      updated_at: new Date().toISOString(),
    },
  },
  "council-drafting": {
    scenario: "council-drafting",
    runState: "idle",
    headline: "AI Planning Council is actively drafting your implementation plan.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: "Gemini CLI",
    etaEstimate: null,
    moduleBadges: {
      "plan-studio": { label: "Drafting", tone: "info" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
  },
  "council-critique": {
    scenario: "council-critique",
    runState: "idle",
    headline: "Codex CLI is critiquing the draft and refining dependency boundaries.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: "Codex CLI",
    etaEstimate: null,
    moduleBadges: {
      "plan-studio": { label: "Critique", tone: "warning" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
  },
  "council-final-ready": {
    scenario: "council-final-ready",
    runState: "idle",
    headline: "Planning Council complete. Review plan diff and trade-offs before approving.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: null,
    etaEstimate: null,
    moduleBadges: {
      "plan-studio": { label: "Ready", tone: "success" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
  },
  "council-substitution": {
    scenario: "council-substitution",
    runState: "idle",
    headline: "Gemini is cooling down; Codex substituted for Draft role automatically.",
    activeProjectId: "nightshift-desktop",
    projects: [
      { id: "nightshift-desktop", name: "Night-Shift Desktop", repo: "owner/nightshift-desktop" },
    ],
    activePhaseTitle: null,
    activeEngineLabel: null,
    etaEstimate: null,
    moduleBadges: {
      "plan-studio": { label: "Substituted", tone: "warning" },
    },
    stopArmed: false,
    logins: structuredClone(DEFAULT_READY_LOGINS),
  },
} as unknown as Record<ScenarioName, AppSnapshot>;

SCENARIO_FIXTURES["first-run-live"] = structuredClone(SCENARIO_FIXTURES.running);
SCENARIO_FIXTURES["first-run-live"].scenario = "first-run-live";
SCENARIO_FIXTURES["first-run-live"].etaEstimate = null;
const firstRunDeck = SCENARIO_FIXTURES["first-run-live"].deck!;
firstRunDeck.now.learning_eta = true;
firstRunDeck.now.eta = null;
firstRunDeck.token_savings_tonight = { totalTokensSaved: 0, estimateLabel: "0 tokens saved (estimate)", perTool: [], warnings: [], isEstimate: true };

// The run is on one project while another is selected in the top bar.
SCENARIO_FIXTURES["running-elsewhere"] = structuredClone(SCENARIO_FIXTURES.running);
SCENARIO_FIXTURES["running-elsewhere"].scenario = "running-elsewhere";
SCENARIO_FIXTURES["running-elsewhere"].activeProjectId = "drivelift-android";
SCENARIO_FIXTURES["running-elsewhere"].runningNow = {
  ...SCENARIO_FIXTURES.running.runningNow!,
  isViewedProject: false,
};

// The coder is working on the phase: the live steps card shows files changed so far, healthy or stalled.
for (const name of ["coding", "coding-stalled"] as const) {
  SCENARIO_FIXTURES[name] = structuredClone(SCENARIO_FIXTURES.running);
  SCENARIO_FIXTURES[name].scenario = name;
}

SCENARIO_FIXTURES["review-fix-blocked"] = structuredClone(SCENARIO_FIXTURES.failure);
SCENARIO_FIXTURES["review-fix-blocked"].scenario = "review-fix-blocked";
SCENARIO_FIXTURES["review-fix-blocked"].headline = "1 phase stopped after review findings";
if (SCENARIO_FIXTURES["review-fix-blocked"].deck) {
  SCENARIO_FIXTURES["review-fix-blocked"].deck.headline = "1 phase stopped after review findings";
  SCENARIO_FIXTURES["review-fix-blocked"].deck.needs_you = [
    {
      phase_id: "jarvis-j2-0",
      task_id: "task-jarvis-j2-0",
      plan_id: "plan-jarvis",
      project_id: "nightshift-desktop",
      headline: "Phase jarvis-j2-0 stopped after review findings",
      detail: "Unresolved P1 review findings: Fix null check before dereferencing session.",
      action: "Retry review fixes",
      action_kind: "retry_review_fix",
      retry_count: 0,
      max_retries: 3,
      dismissable: true,
    },
  ];
}

export function parseScenarioParam(search: string): ScenarioName {
  const params = new URLSearchParams(search);
  const value = params.get("scenario") as ScenarioName | null;
  if (value && value in SCENARIO_FIXTURES) {
    return value;
  }
  return "idle";
}

// Example data used only by MockBridge.
export const LESSON_FIXTURES = [
  { id: "lesson-1", kind: "lesson" as const, text: "Check the exact commit before merging.", tags: { stage: ["merge"] }, replay: { source: "example" }, created_at: "2026-01-01T00:00:00Z", archived_at: null as string | null },
  { id: "lesson-2", kind: "check" as const, text: "Verify the build artifact.", tags: { stage: ["release"] }, replay: { source: "example" }, created_at: "2026-01-01T00:00:00Z", archived_at: null as string | null },
];

// Example ledger records used only by MockBridge.
export const LEDGER_INTERVALS = [
  { start: "2026-01-01T00:00:00+00:00", end: "2026-01-01T00:02:00+00:00", phase: "p1", task: "t1", stage: "CODE", engine: "codex", attempt_id: 1, kind: "coding", classification: "working" },
  { start: "2026-01-01T00:02:00+00:00", end: "2026-01-01T00:03:00+00:00", phase: "p1", task: null, stage: null, engine: null, attempt_id: null, kind: "ci_wait", classification: "waiting" },
];
export const LEDGER_ERRORS = {
  classified: [
    { source: "outcome", value: "timeout", error_type: "timeout", record: { engine_id: "codex" } },
    { source: "outcome", value: "timeout", error_type: "timeout", record: { engine_id: "codex" } },
  ],
  unclassified: [{ source: "event", value: "unexpected_failure", error_type: "unclassified", record: { plain_text: "Unexpected failure recorded." } }],
};
export const LEDGER_SUMMARY = {
  time_seconds: { working: 120, waiting: 60 }, time_by_kind: { coding: 120, ci_wait: 60 },
  errors_by_type: { timeout: 2, unclassified: 1 }, errors_by_engine: { codex: 2 },
  repeat_errors: [{ error_type: "timeout", signature: "timeout", occurrences: 2 }],
  unclassified: LEDGER_ERRORS.unclassified,
};
