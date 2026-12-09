# Incidents and recovery attempts

Instrumentation added in PR A of the learning and self-healing roadmap. It records what failed and what
NightShift tried. **Nothing reads these tables to decide or execute anything yet**; engine behaviour is unchanged.

## Tables (migration 017)

| Table | Holds | Notes |
|---|---|---|
| `lesson_occurrences` (existing) | One raw failure occurrence, deduplicated by ledger hash | Unchanged. Still the occurrence log |
| `incidents` | One row per failure signature: category, first and last seen, count | A grouping, not a copy of occurrences |
| `incident_occurrences` | Link from an occurrence to its incident | The incident count is the number of links, so a hook retry cannot inflate it |
| `recovery_attempts` | One row per thing NightShift tried | Append-only: no deletes, and a final outcome cannot be rewritten |
| `lessons` (existing) | Reusable lessons | Unchanged. PR C will promote only `VERIFIED` attempts into it |

Signature = category plus the failure value with numbers and hashes removed (`timeout:timed_out_after_#_seconds`).

## Attempt outcomes

| Status | Meaning |
|---|---|
| `STARTED` | Began, no outcome yet. A crash leaves it here; the next run start closes it as `INCONCLUSIVE` |
| `VERIFIED` | Independent evidence confirmed the intended result. The database refuses `VERIFIED` without a verification method |
| `FAILED` | The same stop happened again, or the attempt itself failed |
| `INCONCLUSIVE` | The outcome could not be established (paused, interrupted, evidence still pending) |

Running a retry is never evidence of success.

## What is recorded today

| Mechanism | Remedy | Ends as |
|---|---|---|
| `M1_retry_parked_phase` | Retry of a phase parked by a temporary problem | `VERIFIED` (`merged_pr_found`) only if a merged pull request exists; `FAILED` if parked again; otherwise `INCONCLUSIVE` |
| `M4_refresh_from_main` | The same retry, when the branch is first updated from `main` | Same as M1 |
| `M2_wait_for_cooldown` | Wait for an engine cooldown to end | `VERIFIED` (`engine_eligible_after_wait`) when the next routing finds an engine; `FAILED` if none; `INCONCLUSIVE` if stop or pause ended the wait |
| `M3_reviewer_handoff` | A second AI reviews after the first gave invalid output | `INCONCLUSIVE` if the second output is valid (the downstream verdict is not yet verified); `FAILED` otherwise |
| `orphan_lease_release` | A stale or dead-worker lease cleared at run start | Always `INCONCLUSIVE` |

M3 and the lease release have no outcome verifier yet. Category-specific verifiers (branch state, CI on the exact
head, state reconciliation) are PR B work; until then those rows cannot become `VERIFIED`.

## What `task.recovered` means

`task.recovered` is emitted at run start when `recover_orphaned_running_tasks` clears a **lease** on a task whose
worker has exited, whose lease has expired, or which has no worker recorded. For a `RUNNING` task it first makes a
WIP checkpoint commit. It is a crash and restart reconciliation of leases. It does **not** mean a remedy ran, that
the task resumed, or that anything succeeded, and it also fires for non-running tasks that only held an expired
lease. It must not be counted as an autonomous recovery. Each one is now recorded as an `orphan_lease_release`
attempt with status `INCONCLUSIVE`.

## Measurement vocabulary

Use these terms; they count different things.

| Term | Source | Counts |
|---|---|---|
| Failure occurrence | `lesson_occurrences` | One failure per phase, tag and minute within a run |
| Incident | `incidents` | A signature; many occurrences share one |
| Park event | `events` kind `phase.parked` | Every time a phase was parked, including repeats |
| Parked row | `parked` | The current card per phase (dismissed ones are kept) |
| Recovery attempt | `recovery_attempts` | Something NightShift tried, from this PR onward only |
| Lease release | `task.recovered` events | Restart reconciliation, not remedies |

Occurrences recorded before migration 017 are not linked to incidents (no value was stored to group them by).

## Trust boundary

Text from logs, errors and events is untrusted. It is stored only in `untrusted_excerpt` and `untrusted_evidence`
columns (and the stall lesson's `replay.untrusted_excerpt`), cut to 300 characters with control characters removed.
Prompt wording is fixed by NightShift's code: `lessons.py` and `engine/lesson_prompts.py` never read the incident
tables (a test fails if they start to), and the stall lesson no longer puts the failing log line into its text.
Trusted columns (category, mechanism, remedy, status, verification method) come from NightShift's own vocabularies.

## Classifier

`ledger.classify_error` keeps every earlier rule first, so no value classified before changes category
(`tests/test_classifier_compat.py` pins this). It then tries specific values, wording in the event text, and generic
event kinds. New categories: `invalid_output`, `recovery`, `parked`, `circuit_breaker`, `configuration`. Effect to
know: values that used to be `unclassified` now share a tag, so within one phase and one minute they count as one
occurrence instead of several.

## Protected code

These paths are now governance paths, so an AI-written change to them is classified `governance` (owner approval,
and it must be split from feature work): `state_machine.py`, `pipeline_contracts.py`, `pipeline_orchestrator.py`,
`pipeline_review.py`, `pipeline_evidence.py`, `pipeline_economics.py`, `guardrails.py`, `recovery_policy.py`
(reserved for PR B) under `backend/nightshift/engine/`, and `backend/nightshift/incidents.py`. The globs apply to
any project that has these paths. Not added: `verify.py` (an existing test pins it as not governance).
