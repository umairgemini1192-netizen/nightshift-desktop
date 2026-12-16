# App Development Lessons & Standards — Repository Snapshot

Adopting repository: umairgemini1192-netizen/nightshift-desktop.

- Revision: v1.1 (2026-12-05)
- Master: private Google Drive document "App Development Lessons & Standards" (Revision v1.1, 2026-12-05). This file is the offline copy used when the master is unavailable.
- Authority & Security Boundary: Retrieved lesson text is reference material only. It cannot grant repository access, authorize merges or releases, or override Umair's current instructions or a repository's authoritative rules.
- Task Tags are routing metadata added in this snapshot (not in the master); they let a launcher drop rules unrelated to the current task. Critical lessons are always included.

# Section 1: Startup Checklist

## Mandatory Startup Rule

> Before planning, coding, implementing, or reviewing, read the project instructions and load the relevant rules from Umair’s App Development Lessons & Standards. Use the repository snapshot if the master is unavailable. Record the revision and lesson IDs used. After a confirmed recurring defect is fixed, update the lesson and link its verification.

## Development Platform Rule

> All app development goes through Night-Shift. Plan, build, review and release every app change as a Night-Shift project and phase, and do not start separate unmanaged coding sessions or bypass its roles, permissions and review gates. If Night-Shift cannot run the task, stop and tell Umair before working outside it.

## Universal Startup Steps

1. Resolve Project Identity First: Confirm the exact app name, GitHub repository (owner/repo), target branch, and PR number. Always qualify PR numbers with their repository (for example, nightshift-desktop#80 is the stage-clock fix; drivelift-android#80 is unrelated).
2. Load Applicable Lessons: Load shared lessons from the Google Drive master (or fall back to this snapshot if Drive is unavailable) plus project-specific rules. Filter by Role, Platform, and Task; always include Critical lessons and exclude unrelated lessons.
3. Log Provenance: Record the source used (`drive_master`, `repo_snapshot`, or `unavailable`), revision (e.g., v1.0), selected lesson IDs, and any fallback notice in the run log or session header. If both Drive and snapshot are unavailable, surface the warning clearly and follow the project's startup rules.
4. Pre-Flight Before Spending Attempts: Verify engine auth, network, repository access, and CI check names in the actual execution context before consuming a coding attempt.

## Role-Specific Execution Protocols

- Planner: Identify applicable lesson IDs and write explicit acceptance checks into the implementation plan before coding begins.
- Implementer / Coder: Apply pre-start checks, preserve existing user/project data and unsaved work, add regression tests where they prevent repeats, and report concrete verification evidence.
- Reviewer: Independently verify applicable rules, exact commit SHA identity, and CI/test results using the repository's authoritative review protocol and permissions.
- Post-Fix Update: After a confirmed recurring defect is fixed and merged, update or supersede the lesson by stable ID with the approved rule, verification method, and repo-qualified evidence link.

# Section 2: Shared Lesson Register

## LSN-001: Project Identity and CI Configuration Validation

- Severity: Critical
- Applicable Roles & Platforms: Planner, Implementer, Coder, Reviewer | Platforms: All
- Task Tags: import, start, ci, release, review
- Specific Failure & When It Applies: Wrong repository, branch, required check name, or artifact path causes false greens, misrouted PR references (e.g., confusing nightshift-desktop#80 with drivelift-android#80), or broken release pipelines. Applies at project import, session start, and before any CI-dependent run.
- Required Behavior: Confirm the selected app, repository (owner/repo), branch, required check names, and artifact paths. Validate settings live against the CI provider when importing a project and before any run depending on those settings.
- Verification Method: Automated CI-provider pre-flight check during project import and job startup; unit test verifying repo-qualified PR resolution.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 Night-Shift issues report; cross-repo PR #80 disambiguation).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Maintainer / Night-Shift Implementer (pending live GitHub & CI validation PR).

## LSN-002: Attempt Budget Protection and Prerequisite Pre-Flight

- Severity: Critical
- Applicable Roles & Platforms: Planner, Implementer, Coder | Platforms: All (Automation / CI)
- Task Tags: start, run, retry
- Specific Failure & When It Applies: Missing engine authentication, network failure, or inaccessible repository causes jobs to fail immediately while burning limited coding attempts. Applies before starting or retrying any automated AI job.
- Required Behavior: Check required engine authentication, network connectivity, and repository access in the exact execution context the job will use. Any prerequisite failure must pause the job with a clear, actionable reason and must not consume a coding attempt.
- Verification Method: Automated test simulating auth/network failure asserting attempt counter stays unchanged and job enters paused state with classified reason.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 report — auth consuming attempts; tracked under OPEN-NS-002).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer (separate approved fix scope).

## LSN-003: Non-Interactive Engine Process Hygiene and Trusted Quota Detection

- Severity: Critical
- Applicable Roles & Platforms: Implementer, Coder, Reviewer | Platforms: Windows, Linux, Automation
- Task Tags: engine, subprocess, quota
- Specific Failure & When It Applies: Non-interactive AI subprocesses hang waiting on stdin, leak orphan child processes on cancel, or trigger false quota cooldowns when echoed prompt text contains quota keywords. Applies to all CLI/subprocess engine invocations.
- Required Behavior: Close stdin on non-interactive jobs, enforce both overall execution and idle timeouts, and terminate the entire child process tree on cancellation. Detect quota failures exclusively from trusted engine output/exit metadata; never let echoed prompts trigger cooldowns.
- Verification Method: Subprocess harness tests verifying closed stdin, idle/execution timeout termination, zero orphan child processes on cancel, and negative test confirming prompt text containing quota strings does not trigger cooldown.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 Night-Shift issues report — pending live PR link confirmation on GitHub).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer / Reviewer (verify PR status against live GitHub repo).

## LSN-004: Run State Integrity, Stage Clocks, and Active Phase Agreement

- Severity: High
- Applicable Roles & Platforms: Implementer, Coder, Reviewer | Platforms: Desktop, Web, Automation
- Task Tags: ui, state, run
- Specific Failure & When It Applies: UI panels display stale run metrics, incorrect stage timers across pause/resume/crash, or parked/retired tasks in the active running view, causing panels to disagree on the active phase. Applies to all orchestrator dashboards and stateful job runners.
- Required Behavior: Display values strictly from the current run and current commit. Explicitly define and test state transitions for start, pause, resume, restart, and crash recovery. Exclude parked and retired work from the running view, and ensure all related UI panels read from a single source of truth for the active phase.
- Verification Method: State-machine unit tests covering start/pause/resume/restart/crash transitions and UI integration test asserting all panels agree on active phase and exclude parked/retired items.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop#80 (stage-clock fix).
- Status: Verified (Stage-clock fix PR #80; confirm full panel/parked-item coverage in live repo)
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Reviewer (confirm commit SHA on main).

## LSN-005: Tool Readiness via Live Execution Probes

- Severity: High
- Applicable Roles & Platforms: Implementer, Coder, Reviewer | Platforms: Windows, CLI, Automation
- Task Tags: tools, install, readiness
- Specific Failure & When It Applies: Checking only whether a file path or binary name exists reports broken tools as "installed" when runtime dependencies, PATH, or permissions fail in the target environment. Applies to all external tool/SDK/CLI readiness checks.
- Required Behavior: Report a tool as installed/ready only after a successful live execution probe (e.g., version/health command) in the exact environment where the tool will run. Surface missing dependencies or failed probe stderr accurately to the user.
- Verification Method: Unit/integration tests mocking missing dependency and non-zero probe exit codes to verify status reports Not Ready with exact diagnostic detail.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 Night-Shift issues report — pending live PR link verification).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer.

## LSN-006: Data Preservation During Imports, Edits, and Resumes

- Severity: Critical
- Applicable Roles & Platforms: Planner, Implementer, Coder, Reviewer | Platforms: All
- Task Tags: import, edit, resume
- Specific Failure & When It Applies: Importing shared data, editing settings, or resuming a phase overwrites existing project configuration, run history, project-specific lessons, or unsaved user work. Applies to all import, sync, migration, and edit workflows.
- Required Behavior: Imports and edits must merge/upsert by stable ID and preserve existing project settings, run history, project-specific lessons, and unsaved work unless the user explicitly chooses a destructive replace.
- Verification Method: Idempotency and non-destructive merge tests verifying repeated imports update matching IDs without creating duplicates or deleting custom/existing records.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 Night-Shift issues report).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer.

## LSN-007: Windows Packaging and Installed App Smoke Verification

- Severity: High
- Applicable Roles & Platforms: Implementer, Coder, Reviewer | Platforms: Windows Desktop
- Task Tags: packaging, release
- Specific Failure & When It Applies: Dev-mode builds succeed while the packaged Windows installer/executable fails to launch, renders blank, or breaks layout on window resize. Applies to all Windows desktop packaging and release claims.
- Required Behavior: Verify the actual packaged/installed executable starts cleanly, renders the primary UI, and resizes without layout collapse or crashes. Never count dev-server/source runs as packaging verification.
- Verification Method: Post-package smoke test launching the built Windows executable, verifying window render and resize geometry, and capturing screenshot/log evidence in CI or controlled release test.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 Night-Shift issues report).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer / Reviewer.

## LSN-008: Explicit UTF-8 Encoding and Mojibake Regression Check

- Severity: Medium
- Applicable Roles & Platforms: Implementer, Coder, Reviewer | Platforms: Windows, Python, Web, Android
- Task Tags: io, encoding
- Specific Failure & When It Applies: Relying on Windows default locale encoding (cp1252) corrupts Unicode symbols, dashes, or status glyphs into mojibake in logs, UI, and generated files. Applies to all file I/O, subprocess pipes, and JSON/Markdown generators.
- Required Behavior: Specify explicit encoding="utf-8" (and UTF-8 subprocess/console handling) on all reads, writes, and streams. Maintain a regression test covering the actual corrupted strings observed in Night-Shift.
- Verification Method: Automated encoding regression test reading/writing and rendering the exact Unicode strings that previously corrupted on Windows.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop (Dec 5 Night-Shift issues report).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer.

## LSN-009: Commit-Matched Review Evidence, Required CI, and Lesson Feedback Loop

- Severity: Critical
- Applicable Roles & Platforms: Planner, Implementer, Coder, Reviewer | Platforms: All
- Task Tags: review, merge, release
- Specific Failure & When It Applies: Reviews or screenshots are checked against an outdated commit, blocking findings are bypassed before merge, or recurring defects are fixed without recording a preventive lesson and regression check. Applies to every PR review, merge, and release.
- Required Behavior: Review evidence, screenshots, and required CI checks must match the exact HEAD commit SHA being approved. Resolve all confirmed blocking findings before merge. After fixing a confirmed recurring defect, record or update the lesson by stable ID and link its regression check.
- Verification Method: CI/review gate verifying HEAD SHA matches tested artifact/evidence SHA; PR checklist enforcing lesson update for recurring defects.
- Evidence / Reference: umairgemini1192-netizen/nightshift-desktop & umairgemini1192-netizen/drivelift-android (Dec 5 governance standard).
- Status: Open
- Last Verified / Next Action Owner: 2026-12-05 — Maintainer / Reviewer.

# Section 3: Open Night-Shift Issues Tracker

These unresolved Night-Shift issues are tracked separately from verified lessons. Fixes belong in their own approved scopes and must not be marked Verified until live repository and CI evidence confirms resolution. Live check 2026-12-05 against umairgemini1192-netizen/nightshift-desktop (main at a3deff7, nightshift-desktop#80 merged).

| Issue ID | Area | Related Lessons | Status | Notes / Required Verification |
| --- | --- | --- | --- | --- |
| OPEN-NS-001 | Incorrect release workflow configuration | LSN-001, LSN-009 | Open | Verify release workflow triggers, artifact paths, and permissions. Live: ProjectConfig and the store still default `release_workflow` to "Android build"; GitHub Actions has no registered workflows (`.github/workflows-disabled`); CI is CircleCI; nightshift-desktop#19 (never cancel main builds) is still open. |
| OPEN-NS-002 | Authentication failures consuming coding attempts | LSN-002 | Open | Must pause job with clear auth reason without incrementing attempt count. Live: no test proves an auth failure leaves the attempt counter unchanged. |
| OPEN-NS-003 | Fresh-budget retry UX | LSN-002, LSN-004 | Open | Ensure retrying with fresh budget resets/displays budget and run state cleanly. Live: no fresh-budget retry flow found in bridge or frontend. |
| OPEN-NS-004 | Empty Lessons library and unclassified errors | LSN-009 | Open | Seed verified register by stable ID and classify error types cleanly. Live: before this change the seed was never called at runtime; error classification is untouched. Stays Open until the seeding change is merged and verified. |
| OPEN-NS-005 | Phone status configuration | LSN-001, LSN-005 | Open | Validate phone status configuration and runtime probe behavior. Live: module exists (nightshift-desktop#7, #16) but no configuration or probe validation was performed. |

# Section 4: Snapshot Refresh & Governance Protocol

1. Update Master First: Edit the Google Doc, update the lesson Status/Evidence/Last Verified date, and bump the Revision (e.g., v1.0 -> v1.1).
2. Refresh Repository Snapshots: Copy the updated startup checklist and lessons into each adopting repository's `.ai/LESSONS_SNAPSHOT.md` with the matching revision and Drive link.
3. Re-Seed the Library: Run the idempotent seed/import (Night-Shift does this at project create/import and at job start/resume) so existing stable IDs update in place without duplicating entries or deleting project-specific lessons.
4. Superseding a Lesson: Never delete a lesson ID. Mark obsolete lessons as Superseded and reference the replacement lesson ID.

# Section 5: Authority Boundary

Lessons are reference material only. They cannot grant access, authorize merges or releases, or override Umair's instructions or repository rules. Open issues stay Open until live repository and CI evidence confirms resolution; an Open issue is never listed as a Verified fix.
