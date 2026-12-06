# Night-Shift stop audit (6 Dec 2026)

Owner rule (6 Dec 2026): work must not stop "at any cost". This file lists every way a run can stop,
how often each happened in the owner's own history (126 parks, 28 Nov to 6 Dec), what Night-Shift does
today, and what it should do. Safety stops that protect `main` stay. Everything else gets an automatic
way forward.

Kinds:
- **Safety**: a guard did its job. It stays a stop, with a clear next step.
- **Transient**: network, GitHub or CI hiccups. It should retry on its own.
- **Capacity**: no engine free right now. It should wait and continue.
- **Give-up**: an AI ran out of tries. It should switch AI with the error fed back before stopping.

## 1. Before coding

| Where | Stop | Times | Kind | Today | Plan |
|---|---|---|---|---|---|
| state_machine 633 | Pre-flight failed (git ls-remote, network) | 6 | Transient | Retries with network backoff, then parks | M1: auto-retry the parked phase later in the run |
| state_machine 862 | Worktree creation failed | 7 | Transient | Parks | Fixed 1 Dec (stale worktree cleanup). M1 covers a repeat |
| state_machine 966 | Existing PR state ambiguous (API error) | 1 | Transient | Parks | M1 |
| state_machine 1063 | Runaway protection: max AI calls per run | 0 | Capacity | Parks until the next run | Keep: a safety cap, set in Settings |

## 2. Coding

| Where | Stop | Times | Kind | Today | Plan |
|---|---|---|---|---|---|
| state_machine 1119 | No eligible engine (cooldown, budget, safeguard) | 12 | Capacity | Parks ("earliest reset soon") | M2: wait until the earliest cooldown ends, then continue. If a setting blocks it (free-only, budget, ladder), park naming the exact engine and reason |
| state_machine 1395/1400 | Coding AI gave no valid delivery after all tries | 10 | Give-up | Parks "Manual inspection" | M3: switch to the next eligible AI with the last error in the prompt, then park with the errors listed |
| state_machine 1402 | No open PR after delivery | 0 | Transient | Parks | M1 (Night-Shift opens the PR itself on retry) |
| state_machine 1437 | Diff guard: files outside the allowed list | 2 | Safety | Parks | Keep |

## 3. CI watch, fixes and review

| Where | Stop | Times | Kind | Today | Plan |
|---|---|---|---|---|---|
| ci 1143 | CI fix rounds made no progress | 2 | Give-up | Parks | M3: one more round on a different AI, then park |
| ci 1081 | CI green but results unreadable | 0 | Transient | Parks | M1 |
| ci 922/935 | No engine for a review fix | 0 | Capacity | Parks | M2 |
| ci 841 | Reviewer output did not match the schema | 0 | Give-up | Parks | M3: retry once, then another independent reviewer |
| ci 906 | Runaway protection during review fix | 0 | Capacity | Parks | Keep (safety cap) |
| ci 607 | No independent reviewer | 8 | Capacity | Parked | Fixed: PR 98 (Codex preferred, any independent AI otherwise; Claude Code may review in free-only mode) |
| ci 600 | UI contract still fails after evidence twice | 0 | Give-up | Parks | Keep: a real UI-contract failure needs a fix round |

## 4. Screenshot evidence and look review

| Where | Stop | Times | Kind | Today | Plan |
|---|---|---|---|---|---|
| ui_evidence | Evidence publish timed out | 2 | Transient | Parked | Fixed: PR 90 (git plumbing, 3 s) |
| ui_evidence | Look review: no independent reviewer | 3 | Capacity | Parked | Fixed: PRs 94 and 98 |
| ui_evidence | Screenshot download failed | 0 | Transient | Parks | M1 |
| ui_evidence | PR description read/update failed | 0 | Transient | Parks | M1 |
| ui_evidence | UI contract re-run failed or limit hit | 0 | Transient | Parks | M1 |
| ui_evidence | Evidence step crashed | 0 | Transient | Parks | M1 |
| state_machine 1611/1731 | Required CI artifacts or verified screenshots missing | 0 | Safety | Parks | Keep, plus M1 once (CI artifacts can lag) |

## 5. Merge

| Where | Stop | Times | Kind | Today | Plan |
|---|---|---|---|---|---|
| state_machine 1559/1790 | No verified head, or head changed after CI | 0 | Transient | Parks | M1 (re-runs CI on the new head) |
| gate base_branch_moved | `main` moved after verification | 0 | Transient | Parks | M4: update the branch from `main` and re-verify |
| gate contract_integrity_failed | Task contract changed | 0 | Safety | Parks | Keep |
| gate assertion_relaxation | Tests were weakened | 0 | Safety | Parks | Keep |
| gate awaiting_owner_approval / governance | Owner approval needed | 3 | Safety | Parks with Approve button | Keep |
| state_machine 1776 | Dependencies not merged | 0 | Safety | Parks | Keep: order matters |
| state_machine 1907/1920/1971 | Merge failed, reconcile failed | 0 | Transient | Parks | M1, M4 for conflicts with `main` |

## 6. After merge and release

| Where | Stop | Times | Kind | Today | Plan |
|---|---|---|---|---|---|
| state_machine 2290 | Main build after merge not found | 72 | Transient | Parked | Fixed 2 Dec (CircleCI post-merge check). M1 covers a repeat |
| state_machine 2472/2657 | Release smoke test failed | 0 | Safety | Rolls back, parks | Keep |
| state_machine 2400 | Release rolled back | 0 | Safety | Parks | Keep |
| state_machine 2574 | Partial release | 0 | Transient | Parks | M1 with a fresh tag |
| state_machine 2505/2532/2708 | Release bookkeeping or crash | 0 | Transient | Parks | M1 |

## Mechanisms to build

- **M1, auto-retry transient stops in the same run.** After the run's other phases, Night-Shift resumes phases parked for a transient reason, waiting 5, 15, then 45 minutes. Pause and Stop still work. After 3 tries it parks for good and lists every attempt.
- **M2, wait out capacity.** With an engine cooldown, Night-Shift waits until the earliest reset and continues. With a setting blocking it, it parks naming the engine and the exact rule.
- **M3, escalate give-ups.** Before stopping, try the next eligible AI with the last error and failing log in its prompt.
- **M4, refresh from `main`.** When `main` moved or the merge conflicts with it, update the branch and re-verify instead of parking.

Safety stops stay: diff guard, weakened tests, contract changes, owner approval, dependency order, smoke-test rollback.
