"""Pipeline Ledger & Scores backend module (AGENT_PIPELINE §11.2, Amendment I & J)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nightshift.engine.pipeline_evidence import resolve_required_ci_jobs
from nightshift.engine.pipeline_economics import (
    GRADUATION_MIN_SAMPLES,
    PIPELINE_STAGES,
    PipelineEconomics,
    compute_entry_total_cost_usd_est,
    min_threshold_for_risk,
)
from nightshift.engine.deck import later_ts
from nightshift.engine.pipeline_review import tier_for_engine
from nightshift.engine.worktree_activity import worktree_activity
from nightshift.runners.base import DEFAULT_IDLE_LIMIT_SECONDS
from nightshift.events import Event, EventBus
from nightshift.modules.base import ModuleBase
from nightshift.store import Store

# The stage shown as running for each task status. It matches _STATUS_TIMES_STAGE below, so the live clock
# and the remaining estimate always refer to the operation actually running.
_STATUS_TO_STAGE_INDEX: dict[str, int] = {
    "QUEUED": 0,      # PLAN
    "RUNNING": 1,     # CODE
    "VERIFYING": 2,   # MECHANICAL: CI checks, with triage, fixes and the independent review inside
    "REVIEWING": 6,   # GATES: the merge-gate check
    "APPROVED": 7,    # MERGE: gate passed, merging
    "MERGED": 8,      # RELEASE: merged, publishing and smoke-testing the release
    "RELEASED": 8,    # RELEASE done
}


def _evidence_item(ev: dict[str, Any]) -> dict[str, Any]:
    """One evidence row for the UI, with the job's provider, link, status and listed artifacts when recorded."""
    try:
        meta = json.loads(str(ev.get("metadata_json") or "{}"))
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    raw_arts = meta.get("artifacts")
    artifacts = [
        {
            "path": str(a.get("path") or ""),
            "sizeBytes": int(a.get("size_bytes") or 0),
            "buildId": str(a.get("build_id") or ""),
            "url": str(a.get("url") or ""),
            "scope": str(a.get("scope") or "job"),
        }
        for a in (raw_arts if isinstance(raw_arts, list) else [])
        if isinstance(a, dict)
    ]
    return {
        "id": int(ev["id"]),
        "kind": str(ev["kind"]),
        "source": str(ev["source"]),
        # Full id: delivery claims compare whole commit ids, never prefixes.
        "commitSha": str(ev["commit_sha"] or ""),
        "durationSeconds": float(ev.get("duration_seconds") or 0.0),
        "verified": bool(ev.get("verified")),
        "rejectionReason": str(ev.get("rejection_reason") or ""),
        "buildId": str(ev.get("build_id") or ""),
        "jobStatus": str(meta.get("status") or ""),
        "provider": str(meta.get("provider") or ""),
        "detailsUrl": str(meta.get("details_url") or ""),
        "workflowRunId": str(meta.get("workflow_run_id") or ""),
        "workflowRunJobCount": int(meta.get("workflow_run_job_count") or 1),
        "artifacts": artifacts,
    }


def _observation_item(o: dict[str, Any]) -> dict[str, Any]:
    """A live CI reading for the UI. Display-only: it is read from its own table, apart from gate evidence."""
    return {
        "repo": str(o.get("repo") or ""),
        "headSha": str(o.get("head_sha") or ""),
        "observedSha": str(o.get("observed_sha") or ""),
        "provider": str(o.get("provider") or ""),
        "job": str(o.get("job") or ""),
        "status": str(o.get("status") or ""),
        "detailsUrl": str(o.get("details_url") or ""),
        "buildId": str(o.get("build_id") or ""),
        "note": str(o.get("note") or ""),
        "observedAt": str(o.get("observed_at") or ""),
    }


def _watch_head_sha(observations: list[dict[str, Any]], task_head: str) -> str:
    """The head the CI watcher is on now, which moves past ``tasks.head_sha`` after a CI fix push.

    Display only: ``tasks.head_sha`` (what the merge gate checks) changes only when the watch passes.
    The watcher always reads the task's head first, so a newer head counts only when it was read after
    the task's head. With no reading of the task's head yet (the head moved on), the task's head stays.
    """
    def key(o: dict[str, Any]) -> tuple[str, int]:
        return (str(o.get("observed_at") or ""), int(o.get("id") or 0))

    own = [key(o) for o in observations if str(o.get("head_sha") or "") == task_head]
    if not task_head or not own or not observations:
        return task_head
    latest = max(observations, key=key)
    return str(latest.get("head_sha") or "") if key(latest) > max(own) else task_head


def _verified_release_assets(store: Any, release: dict[str, Any]) -> list[str]:
    """Asset file names recorded by a passed smoke test for this release tag on its exact merge commit.

    Empty when the release has no task, no recorded artifact checksum, or no verified smoke-test evidence
    on the release's merge commit. Names are only ever taken from recorded evidence, never guessed.
    """
    task_id = str(release.get("task_id") or "")
    merge_sha = str(release.get("merge_sha") or "")
    if not task_id or not merge_sha or not str(release.get("artifact_sha256") or ""):
        return []
    if str(release.get("smoke_status") or "") != "passed":
        return []
    names: list[str] = []
    for ev in store.list_evidence_for_task(task_id):
        if str(ev.get("kind")) != "smoke_test" or str(ev.get("source")) != f"release:{release['tag']}":
            continue
        if not ev.get("verified") or str(ev.get("commit_sha") or "") != merge_sha:
            continue
        try:
            paths = json.loads(str(ev.get("artifact_paths_json") or "[]"))
        except Exception:
            paths = []
        names = [str(p) for p in paths if isinstance(p, str) and p and "/" not in p and "\\" not in p]
    return names


def _ci_requirements(project: dict[str, Any] | None) -> dict[str, Any]:
    """The CI jobs the merge gate requires for this project, resolved exactly as the gate resolves them.

    Uses the gate's own resolution. ``source`` is "project" for a configured list, "default" when the gate
    falls back to NightShift's built-in list, "empty" for an explicitly empty list (the gate fails closed, so
    nothing may be shown as complete), and "unknown" when the project cannot be read.
    """
    if not project:
        return {"jobs": [], "source": "unknown"}
    jobs, source = resolve_required_ci_jobs(project.get("required_ci_jobs_json"), str(project.get("repo") or ""))
    return {"jobs": jobs, "source": source}


def _ci_provider(project: dict[str, Any] | None) -> str:
    """"circleci", "github_actions" or "unknown", from project configuration and the local checkout."""
    if not project:
        return "unknown"
    if str(project.get("release_workflow") or "").strip().lower() == "circleci":
        return "circleci"
    root = Path(str(project.get("local_path") or ""))
    has_circle = (root / ".circleci" / "config.yml").is_file()
    has_gha = (root / ".github" / "workflows").is_dir()
    if has_circle and not has_gha:
        return "circleci"
    if has_gha and not has_circle:
        return "github_actions"
    return "unknown"


def _build_stage_segments(task: dict[str, Any], attempts: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Map a task's durable status & attempts to the 9-stage pipeline progress bar."""
    status = str(task.get("status") or "QUEUED").upper()
    blocked_from = str(task.get("blocked_from_status") or "").upper()
    effective_status = blocked_from if status == "BLOCKED" and blocked_from else status
    active_idx = _STATUS_TO_STAGE_INDEX.get(effective_status, 0)
    attempted_stages = {str(a.get("stage") or "").upper() for a in attempts}

    segments: list[dict[str, str]] = []
    for idx, st in enumerate(PIPELINE_STAGES):
        sid = st["id"]
        if status == "RELEASED":
            seg_status = "done"
        elif status == "FAILED":
            seg_status = "done" if idx < active_idx else ("failed" if idx == active_idx else "pending")
        elif status == "BLOCKED":
            seg_status = "done" if idx < active_idx else ("failed" if idx == active_idx else "pending")
        else:
            if idx < active_idx:
                if sid in ("TRIAGE", "FIX") and sid not in attempted_stages:
                    seg_status = "done"
                else:
                    seg_status = "done"
            elif idx == active_idx:
                seg_status = "running"
            else:
                seg_status = "pending"
        segments.append(
            {
                "id": sid,
                "label": st["label"],
                "role": st["role"],
                "executor": st["executor"],
                "status": seg_status,
            }
        )
    return segments


def _parse_ts(value: Any) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)



# Which stage the time spent in each task status measures. VERIFYING covers watching CI and everything the
# engine does while it waits (triage, self-healing fixes, the independent review), so its span is MECHANICAL
# only after those operations' own recorded time is taken out. REVIEWING is the merge-gate check (GATES);
# APPROVED is left when the merge finished (MERGE); MERGED is left when the release is published and
# smoke-tested (RELEASE).
_STATUS_TIMES_STAGE: dict[str, str] = {
    "QUEUED": "PLAN",
    "RUNNING": "CODE",
    "VERIFYING": "MECHANICAL",
    "REVIEWING": "GATES",
    "APPROVED": "MERGE",
    "MERGED": "RELEASE",
}
# Ledger roles whose recorded wall time belongs to a step that runs inside the VERIFYING span.
_LEDGER_ROLE_STAGE: dict[str, str] = {"reviewer": "REVIEW", "fixer": "FIX", "review_fixer": "FIX"}
_STAGE_ORDER = [st["id"] for st in PIPELINE_STAGES]
# Steps that only run when needed, so passing them without any time means they took 0 seconds on that task.
_SKIPPABLE_STAGES = frozenset({"TRIAGE", "FIX", "REVIEW"})


def _inside_verifying_operations(
    attempts: list[dict[str, Any]], ledger_rows: list[dict[str, Any]] | None
) -> list[tuple[str, float, datetime | None]]:
    """TRIAGE (task attempts), REVIEW and FIX (ledger wall time): stage, seconds and when each one started."""
    ops: list[tuple[str, float, datetime | None]] = []
    for a in attempts:
        secs = float(a.get("wall_seconds") or 0.0)
        if secs > 0 and str(a.get("stage") or "").upper() == "TRIAGE":
            ops.append(("TRIAGE", secs, _parse_ts(a.get("started_at"))))
    for row in ledger_rows or []:
        stage = _LEDGER_ROLE_STAGE.get(str(row.get("role") or "").lower())
        secs = float(row.get("wall_seconds") or 0.0)
        if stage and secs > 0:
            # A ledger row is written when its operation finishes.
            recorded = _parse_ts(row.get("created_at"))
            started = recorded - timedelta(seconds=secs) if recorded is not None else None
            ops.append((stage, secs, started))
    return ops


def _status_points(transitions: list[dict[str, Any]], created_at: Any) -> list[tuple[str, Any]]:
    """Each status the task entered and when, opened by its creation (tasks are created QUEUED)."""
    points: list[tuple[str, Any]] = [(str(tr.get("to_status") or "").upper(), tr.get("created_at")) for tr in transitions]
    first_from = str(transitions[0].get("from_status") or "").upper() if transitions else ""
    if created_at and (not transitions or first_from == "QUEUED"):
        points.insert(0, ("QUEUED", created_at))
    return points


def _open_verifying_operation_seconds(
    transitions: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    *,
    created_at: Any = None,
    ledger_rows: list[dict[str, Any]] | None = None,
    clock_start: Any = None,
) -> float:
    """Seconds of triage, fix and review that ran inside the VERIFYING span still open now (0 otherwise).

    ``clock_start`` is where the live clock starts (a restarted phase starts it later than the status change);
    operations from before it are not on that clock, so they are not taken off it.

    The live card takes these out of the running status clock, so it shows checks time only, the same split
    _stage_seconds() uses for finished spans. Operations from earlier verifications are not counted again.
    """
    points = _status_points(transitions, created_at)
    if not points or points[-1][0] != "VERIFYING":
        return 0.0
    start = _parse_ts(later_ts(points[-1][1], clock_start))
    if start is None:
        return 0.0
    ops = _inside_verifying_operations(attempts, ledger_rows)
    return round(sum(secs for _s, secs, at in ops if at is not None and at >= start), 1)


def _stage_seconds(
    transitions: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    *,
    created_at: Any = None,
    ledger_rows: list[dict[str, Any]] | None = None,
) -> dict[str, float]:
    """Seconds each finished stage took, from the task's recorded status changes and operation timings.

    The status history is the timing source every task has: the time between entering a status and leaving
    it belongs to the stage that status measures (see _STATUS_TIMES_STAGE). A task is created QUEUED without
    a transition row, so its creation time opens the first span. TRIAGE (task attempts), REVIEW and FIX
    (pipeline ledger wall time) run inside VERIFYING, so they keep their own recorded time and it is taken out
    of MECHANICAL. A stage the task has moved past without any time of its own (for example FIX when nothing
    failed) took 0 seconds on this task, which is recorded so estimates can count it. The span still open has
    no end yet and is left out.
    """
    ops = _inside_verifying_operations(attempts, ledger_rows)
    own: dict[str, float] = {}
    for stage, secs, _at in ops:
        own[stage] = own.get(stage, 0.0) + secs

    points = _status_points(transitions, created_at)
    out: dict[str, float] = {}
    for (status, began), (_next_status, ended) in zip(points, points[1:]):
        stage = _STATUS_TIMES_STAGE.get(status)
        start, end = _parse_ts(began), _parse_ts(ended)
        if stage is None or start is None or end is None or end <= start:
            continue
        span = (end - start).total_seconds()
        if status == "VERIFYING":
            # Only the operations that ran inside this span come out of it; each one is counted once.
            span -= sum(secs for _s, secs, at in ops if at is not None and start <= at < end)
        out[stage] = out.get(stage, 0.0) + max(0.0, span)
    out.update(own)
    result = {stage: round(secs, 1) for stage, secs in out.items() if secs > 0}

    # Stages before the one the task is in now are finished. Only a step that can really be skipped (no triage,
    # fix or review was needed) took 0 seconds when it has no time; a missing time for any other step means it
    # was not measured (for example a task that resumed past it), which must not teach estimates "0 seconds".
    current = points[-1][0] if points else ""
    reached = len(_STAGE_ORDER) if current == "RELEASED" else (
        _STAGE_ORDER.index(_STATUS_TIMES_STAGE[current]) if current in _STATUS_TIMES_STAGE else 0
    )
    for stage in _STAGE_ORDER[:reached]:
        if stage in _SKIPPABLE_STAGES:
            result.setdefault(stage, 0.0)
    return result

_HALTED_PHASE_STATES = {"parked": "PARKED", "stopped": "STOPPED"}


def _apply_phase_halt(store: Any, task: dict[str, Any], payload: dict[str, Any]) -> None:
    """A parked or stopped phase is not running, whatever its last task status says.

    The task row keeps its last in-flight status (for example REVIEWING) when the
    phase is parked, which made the Active Pipeline show a live stage with a growing
    elapsed time. Show the real state and drop the running stage and its timer.
    """
    if str(task.get("status") or "").upper() in ("RELEASED", "MERGED"):
        return
    phase = store.get_phase(str(task["phase_id"]))
    label = _HALTED_PHASE_STATES.get(str((phase or {}).get("status") or "").lower())
    if not label:
        return
    payload["status"] = label
    payload["stageStartedAt"] = None
    payload["stages"] = [
        {**seg, "status": "failed"} if seg["status"] == "running" else seg for seg in payload["stages"]
    ]
    parked = store.get_parked(str(task["phase_id"])) if label == "PARKED" else None
    if parked:
        payload["blockReason"] = payload["blockReason"] or str(parked.get("reason") or "")


class PipelineLedgerService:
    """Builds the Pipeline Ledger & Scores payload from SQLite tables."""

    def __init__(self, store: Store | None = None, events: EventBus | None = None) -> None:
        self._store = store
        self._events = events

    def attach(self, store: Store | None, events: EventBus | None = None) -> None:
        self._store = store
        self._events = events

    def get_overview(self, *, project_id: str | None = None) -> dict[str, Any]:
        if self._store is None:
            return {
                "summary": {
                    "acceptedChanges30d": 0,
                    "costPerAcceptedUsdEst": 0.0,
                    "regressionRatePct": 0.0,
                    "goldSavedTasks": 0,
                    "freeOnlyMode": True,
                    "monthlyBudget": {"spentUsdEst": 0.0, "capUsdEst": 0.0, "monthLabel": "", "isEstimate": True},
                    "tonightBudget": {
                        "freeOnlyMode": True,
                        "spentUsdEst": 0.0,
                        "capUsdEst": 0.0,
                        "invocations": 0,
                        "maxInvocations": 60,
                        "wallHours": 0.0,
                        "maxHours": 8.0,
                        "displayLine": "$0.00 / $0.00 (free-only mode)",
                        "isEstimate": True,
                    },
                    "isEstimate": True,
                },
                "activeTasks": [],
                "modelScores": [],
                "taskLedger": [],
                "stageMaturity": [],
                "releaseVerifications": [],
            }

        econ = PipelineEconomics(self._store, self._events)
        summary = econ.get_30d_summary(project_id=project_id)
        stage_maturity = econ.get_stage_maturity()
        overall_maturity = stage_maturity[0]["maturity"] if stage_maturity else "Integration-tested"

        tasks = self._store.list_tasks(project_id=project_id)
        active_tasks: list[dict[str, Any]] = []
        task_ledger: list[dict[str, Any]] = []

        for t in tasks:
            tid = str(t["id"])
            attempts = self._store.list_task_attempts(task_id=tid, limit=50)
            evidence = self._store.list_evidence_for_task(tid)
            ledger_rows = self._store.list_pipeline_ledger(task_id=tid, limit=100)
            try:
                contrib_providers = list(json.loads(str(t.get("contributing_providers_json") or "[]")))
            except Exception:
                contrib_providers = []

            tokens_total = sum(int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0) for r in ledger_rows)
            ci_minutes = round(sum(float(r.get("ci_minutes") or 0.0) for r in ledger_rows), 2)
            cost_usd_est = round(sum(compute_entry_total_cost_usd_est(r) for r in ledger_rows), 4)
            wall_seconds = round(sum(float(r.get("wall_seconds") or 0.0) for r in ledger_rows), 1)
            reviewer_provider = next(
                (str(r.get("provider") or "") for r in ledger_rows if str(r.get("role") or "") == "reviewer"),
                None,
            )

            ev_items = [_evidence_item(ev) for ev in evidence]
            project_row = self._store.get_project(str(t.get("project_id") or "")) if t.get("project_id") else None

            attempt_items = [
                {
                    "id": int(a["id"]),
                    "stage": str(a["stage"]),
                    "role": str(a["role"]),
                    "engineId": str(a["engine_id"]),
                    "provider": str(a["provider"]),
                    "outcome": str(a["outcome"]),
                    "wallSeconds": float(a.get("wall_seconds") or 0.0),
                    "decisionReason": str(a.get("decision_reason") or ""),
                    "outputRef": str(a.get("output_ref") or ""),
                }
                for a in attempts
            ]

            transitions = self._store.list_task_transitions(tid)
            stage_start = next((tr["created_at"] for tr in reversed(transitions)
                                if tr["to_status"] == t["status"]), None)
            # A parked phase started again keeps its task status, so the status clock would count from the
            # first start; the current stage cannot have begun before the phase's latest start.
            stage_start = later_ts(stage_start, self._store.latest_event_ts("phase.started", str(t.get("phase_id") or "")))

            observations = self._store.list_ci_observations(tid)
            task_payload = {
                "id": tid,
                "phaseId": str(t["phase_id"]),
                "title": str(t["title"]),
                "branch": str(t["branch"]),
                "status": str(t["status"]),
                "riskClass": str(t["risk_class"]),
                "prNumber": t.get("pr_number"),
                "headSha": str(t.get("head_sha") or ""),
                "mergeSha": str(t.get("merge_sha") or ""),
                "contractSha256": str(t.get("contract_sha256") or "")[:12],
                "contributingProviders": contrib_providers,
                "reviewerProvider": reviewer_provider,
                "maturity": overall_maturity,
                "stages": _build_stage_segments(t, attempts),
                "stageStartedAt": stage_start,
                "stageSeconds": _stage_seconds(
                    transitions, attempts, created_at=t.get("created_at"), ledger_rows=ledger_rows
                ),
                "openStageOperationSeconds": _open_verifying_operation_seconds(
                    transitions, attempts, created_at=t.get("created_at"), ledger_rows=ledger_rows,
                    clock_start=stage_start,
                ),
                "evidence": ev_items,
                "ciObservations": [_observation_item(o) for o in observations],
                "ciWatchHeadSha": _watch_head_sha(observations, str(t.get("head_sha") or "")),
                "ciRequirements": _ci_requirements(project_row),
                "ciProvider": _ci_provider(project_row),
                "tokensEstimate": tokens_total,
                "ciMinutesEstimate": ci_minutes,
                "costUsdEstimate": cost_usd_est,
                "wallSeconds": wall_seconds,
                "attempts": attempt_items,
                "blockReason": str(t.get("block_reason") or ""),
                "blockDetail": str(t.get("block_detail") or ""),
            }
            if str(t["status"]) == "RUNNING":
                # What the agent has changed so far, so a stalled run shows even while its process ticks.
                activity = worktree_activity(str(t["phase_id"]))
                task_payload["worktreeFilesChanged"] = activity["filesChanged"] if activity else None
                task_payload["worktreeLastChangeAt"] = activity["lastChangeAt"] if activity else None
                task_payload["idleLimitSeconds"] = DEFAULT_IDLE_LIMIT_SECONDS
            _apply_phase_halt(self._store, t, task_payload)
            task_ledger.append(task_payload)
            phase_row = self._store.get_phase(str(t["phase_id"])) or {}
            # Retired phases keep their history in the ledger but are never shown as live work.
            if str(t["status"]) not in ("RELEASED",) and not phase_row.get("retired_at"):
                active_tasks.append(task_payload)

        # Model scores
        raw_scores = self._store.list_model_scores()
        model_scores: list[dict[str, Any]] = []
        for s in raw_scores:
            eng_id = str(s["engine_id"])
            eng_row = self._store.get_engine(eng_id)
            tier = tier_for_engine(eng_id, explicit_tier=str(eng_row.get("cost_tier") or "") if eng_row else None)
            samples = int(s.get("sample_tasks") or 0)
            accepted = int(s.get("accepted_tasks") or 0)
            reg_count = int(s.get("regression_count") or 0)
            acc_rate = round((accepted / samples) * 100.0, 1) if samples > 0 else 0.0
            reg_denom = accepted + reg_count
            reg_rate = round((reg_count / reg_denom) * 100.0, 1) if reg_denom > 0 else 0.0
            graduated = bool(int(s.get("benchmark_graduated") or 0) == 1)
            thresh = min_threshold_for_risk(str(s["risk_class"]))
            if tier != "economy" or graduated:
                grad_status = "graduated"
                grad_label = "Graduated"
            elif samples >= GRADUATION_MIN_SAMPLES:
                grad_status = "demoted"
                grad_label = "Demoted"
            else:
                grad_status = "benchmarking"
                grad_label = f"Benchmarking ({samples}/{GRADUATION_MIN_SAMPLES})"

            model_scores.append(
                {
                    "engineId": eng_id,
                    "model": str(s["model"]),
                    "role": str(s["role"]),
                    "riskClass": str(s["risk_class"]),
                    "tier": tier,
                    "sampleTasks": samples,
                    "acceptedTasks": accepted,
                    "acceptanceRatePct": acc_rate,
                    "avgRetries": round(float(s.get("avg_retries") or 0.0), 2),
                    "regressionRatePct": reg_rate,
                    "costPerAcceptedUsdEst": round(float(s.get("cost_per_accepted_usd_est") or 0.0), 4),
                    "benchmarkGraduated": graduated,
                    "graduationStatus": grad_status,
                    "graduationLabel": grad_label,
                    "thresholdPct": int(round(thresh * 100)),
                    "isEstimate": True,
                }
            )

        releases = self._store.list_release_verifications(project_id=project_id, limit=15)
        release_items = [
            {
                "tag": str(r["tag"]),
                "repo": str(r["repo"]),
                "taskId": r.get("task_id"),
                "mergeSha": str(r.get("merge_sha") or ""),
                "artifactSha256": str(r.get("artifact_sha256") or ""),
                "assetNames": _verified_release_assets(self._store, r),
                "previousGoodTag": r.get("previous_good_tag"),
                "smokeStatus": str(r.get("smoke_status") or "pending"),
                "smokeDetail": str(r.get("smoke_detail") or ""),
                "verifiedAt": r.get("verified_at"),
                "rolledBackAt": r.get("rolled_back_at"),
            }
            for r in releases
        ]

        return {
            "summary": summary,
            "activeTasks": active_tasks,
            "modelScores": model_scores,
            "taskLedger": task_ledger,
            "stageMaturity": stage_maturity,
            "releaseVerifications": release_items,
        }

    def set_free_only_mode(self, enabled: bool) -> dict[str, Any]:
        if self._store is None:
            raise RuntimeError("Store is not attached")
        self._store.set_setting("pipeline.freeOnlyMode", "1" if enabled else "0")
        if self._events is not None:
            mode_str = "enabled (zero paid API spend)" if enabled else "disabled (paid API caps apply)"
            self._events.emit(
                Event(
                    kind="pipeline.free_only_toggled",
                    plain_text=f"Free-only mode {mode_str}.",
                    level="info",
                )
            )
        return {"freeOnlyMode": enabled}


class Module(ModuleBase):
    """Pluggable ``pipeline_ledger`` backend module (BLUEPRINT §4, AGENT_PIPELINE §11.2)."""

    id = "pipeline_ledger"

    def __init__(self) -> None:
        self.service = PipelineLedgerService()

    def configure(
        self,
        *,
        store: Any = None,
        events: Any = None,
        creds: Any = None,
        engine: Any = None,
    ) -> None:
        _ = (creds, engine)
        self.service.attach(store, events)

    def api(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        return {
            "getOverview": lambda args: self.service.get_overview(
                project_id=str(args.get("projectId") or "").strip() or None,
            ),
            "setFreeOnlyMode": lambda args: self.service.set_free_only_mode(
                bool(args.get("enabled", True)),
            ),
        }
