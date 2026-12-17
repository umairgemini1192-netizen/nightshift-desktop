"""Morning digest and Mission Control deck data generator (BLUEPRINT 5e)."""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.phone_deck import ACTIVE_STATUSES
from nightshift.engine.scheduler import Scheduler
from nightshift.quota.ledger import QuotaLedger
import re
from nightshift.optimizer.ab_framework import ABFramework
from nightshift.store import Store
from nightshift.stop_lessons import known_fix_for_park
from nightshift.ledger import latest_project_summary, time_errors_text


def _parse_iso(value: Any) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def later_ts(a: Any, b: Any) -> Any:
    """The later of two recorded times; an unreadable or missing one loses."""
    pa, pb = (_parse_iso(a) if a else None), (_parse_iso(b) if b else None)
    if pa is None:
        return b if pb is not None else a
    if pb is None:
        return a
    return b if pb > pa else a

# How many attention items the deck lists (BLUEPRINT 5e); needs_you_total counts all of them.
NEEDS_YOU_SHOWN = 3


CALL_EVENTS = ("run", "idle_hang")

DEFAULT_PARK_ACTION = "Inspect logs and resume"
MAX_REVIEW_FIX_RETRIES = 3


def park_action_kind(next_step: str) -> str:
    """A parked card whose next step ends in "resume" resumes the run; others open Runs & History.

    The default "Inspect logs and resume" still opens Runs, because the owner has to look first.
    """
    text = next_step.strip().lower()
    if text.endswith("resume") and text != DEFAULT_PARK_ACTION.lower():
        return "resume_run"
    return "open_runs"


def tonight_start(now: datetime | None = None) -> str:
    """ISO start of "tonight" for usage counts: today's midnight UTC, the boundary the spend line uses."""
    ref = now or datetime.now(timezone.utc)
    return ref.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()


def generate_deck_data(
    store: Store,
    project_id: str,
    *,
    current_phase_title: str | None = None,
    current_step: str | None = None,
    current_engine: str | None = None,
    eta_formatted: str | None = None,
) -> dict[str, Any]:
    """Generate high-signal summary payload for Mission Control deck and phone bridge."""
    proj = store.get_project(project_id)
    proj_name = proj.get("name", project_id) if proj else project_id

    # 1. Inspect parked phases, blocked pipeline tasks, and failed release smoke tests for 'needs_you'
    parked = store.list_parked(project_id=project_id, visible_only=True)
    needs_you: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    proj_repo = str(proj.get("repo") or "").strip() if proj else ""

    for task in store.list_tasks(status="BLOCKED", project_id=project_id):
        block_reason = str(task.get("block_reason") or "")
        phase_id = str(task.get("phase_id") or task.get("id") or "")
        if block_reason == "awaiting_owner_approval":
            risk_class = str(task.get("risk_class") or "high_risk")
            risk_label = risk_class.replace("_", " ").capitalize()
            pr_num = task.get("pr_number")
            pr_str = f" PR #{pr_num}" if pr_num else ""
            head_sha = str(task.get("head_sha") or "").strip()
            if head_sha:
                item: dict[str, Any] = {
                    "phase_id": phase_id,
                    "task_id": str(task["id"]),
                    "project_id": project_id,
                    "head_sha": head_sha,
                    "risk_class": risk_class,
                    "headline": f"{risk_label}{pr_str} needs your approval before merge",
                    "detail": str(task.get("block_detail") or "Explicit owner approval is required for this risk class."),
                    "action": "Review & Approve",
                    "action_kind": "approve_task",
                }
                if pr_num is not None:
                    item["pr_number"] = int(pr_num)
                if proj_repo:
                    item["repo"] = proj_repo
            else:
                item = {
                    "phase_id": phase_id,
                    "task_id": str(task["id"]),
                    "project_id": project_id,
                    "risk_class": risk_class,
                    "headline": f"{risk_label}{pr_str} needs your approval before merge",
                    "detail": str(task.get("block_detail") or "Commit SHA is missing; inspect run logs before approving."),
                    "action": "Inspect runs",
                    "action_kind": "open_runs",
                }
                if proj_repo:
                    item["repo"] = proj_repo
            needs_you.append(item)
            seen_ids.add(phase_id)
        elif block_reason == "awaiting_combined_governance_approval":
            pr_num = task.get("pr_number")
            pr_str = f"PR #{pr_num}" if pr_num else "This PR"
            head_sha = str(task.get("head_sha") or "").strip()
            item = {
                "phase_id": phase_id,
                "task_id": str(task["id"]),
                "project_id": project_id,
                "risk_class": str(task.get("risk_class") or "business_logic"),
                "headline": f"{pr_str} changes feature code and tests together; approve once to merge",
                "detail": str(
                    task.get("block_detail")
                    or "Existing tests were updated alongside feature code with equal-or-stricter assertions."
                ),
            }
            if head_sha:
                item.update({"head_sha": head_sha, "action": "Review & Approve", "action_kind": "approve_combined_governance"})
            else:
                item.update({"action": "Inspect runs", "action_kind": "open_runs"})
            if pr_num is not None:
                item["pr_number"] = int(pr_num)
            if proj_repo:
                item["repo"] = proj_repo
            needs_you.append(item)
            seen_ids.add(phase_id)
        elif block_reason in ("smoke_test_failed", "smoke_test_unavailable"):
            tag = str(task.get("release_tag") or "").strip()
            tag_str = f" ({tag})" if tag else ""
            rel_rec = store.get_release_verification(proj_repo, tag) if (proj_repo and tag) else None
            if block_reason == "smoke_test_failed" and rel_rec and str(rel_rec.get("smoke_status") or "") == "rolled_back":
                if proj_repo and tag:
                    seen_ids.add(f"release:{proj_repo}:{tag}")
                seen_ids.add(phase_id)
                continue
            prev_tag = str(rel_rec.get("previous_good_tag") or "").strip() if rel_rec else ""
            can_rollback = bool(block_reason == "smoke_test_failed" and proj_repo and tag and prev_tag)
            item = {
                "phase_id": phase_id,
                "task_id": str(task["id"]),
                "project_id": project_id,
                "headline": f"Release smoke test blocked{tag_str}",
                "detail": str(task.get("block_detail") or "Post-release verification did not pass."),
                "action": "Roll back release" if can_rollback else "Configure smoke test",
                "action_kind": "rollback_release" if can_rollback else "configure_smoke_test",
            }
            if proj_repo:
                item["repo"] = proj_repo
            if tag:
                item["release_tag"] = tag
            if prev_tag:
                item["previous_good_tag"] = prev_tag
            needs_you.append(item)
            seen_ids.add(phase_id)
            if proj_repo and tag:
                seen_ids.add(f"release:{proj_repo}:{tag}")
        elif block_reason == "unresolved_p1_findings":
            parked_rec = store.get_parked(phase_id)
            if parked_rec is not None and parked_rec.get("dismissed_at") is not None:
                seen_ids.add(phase_id)
                continue
            phase_row = store.get_phase(phase_id) or {}
            retries_used = int(task.get("review_fix_retries") or 0)
            detail_text = str(
                task.get("block_detail")
                or (parked_rec.get("reason") if parked_rec else "")
                or "The independent reviewer found issues that still need fixing."
            ).strip()
            if retries_used >= MAX_REVIEW_FIX_RETRIES:
                item = {
                    "phase_id": phase_id,
                    "task_id": str(task["id"]),
                    "plan_id": str(task.get("plan_id") or phase_row.get("plan_id") or "") or None,
                    "project_id": project_id,
                    "headline": f"Phase {phase_id} reached the retry limit ({retries_used} of {MAX_REVIEW_FIX_RETRIES})",
                    "detail": f"All {MAX_REVIEW_FIX_RETRIES} review-fix retries have been used, so this phase stays parked. {detail_text}",
                    "parked_at": parked_rec.get("parked_at") if parked_rec else None,
                    "dismissable": True,
                    "action": "Inspect runs",
                    "action_kind": "open_runs",
                    "retry_count": retries_used,
                    "max_retries": MAX_REVIEW_FIX_RETRIES,
                }
            else:
                item = {
                    "phase_id": phase_id,
                    "task_id": str(task["id"]),
                    "plan_id": str(task.get("plan_id") or phase_row.get("plan_id") or "") or None,
                    "project_id": project_id,
                    "headline": f"Phase {phase_id} stopped after review findings",
                    "detail": detail_text,
                    "parked_at": parked_rec.get("parked_at") if parked_rec else None,
                    "dismissable": True,
                    "action": "Retry review fixes",
                    "action_kind": "retry_review_fix",
                    "retry_count": retries_used,
                    "max_retries": MAX_REVIEW_FIX_RETRIES,
                }
            needs_you.append(item)
            seen_ids.add(phase_id)

    if proj_repo:
        for rel in store.list_release_verifications(repo=proj_repo, limit=-1):
            if str(rel.get("smoke_status") or "") == "failed":
                rel_key = f"release:{rel['repo']}:{rel['tag']}"
                if rel_key not in seen_ids:
                    prev_tag = str(rel.get("previous_good_tag") or "").strip()
                    detail = str(rel.get("smoke_detail") or "Post-release smoke test failed.")
                    if prev_tag:
                        detail += f" Previous good release: {prev_tag}."
                    item = {
                        "phase_id": rel_key,
                        "project_id": project_id,
                        "repo": str(rel["repo"]),
                        "release_tag": str(rel["tag"]),
                        "headline": f"Release {rel['tag']} failed launch smoke test",
                        "detail": detail,
                        "action": "Roll back release" if prev_tag else "Configure smoke test",
                        "action_kind": "rollback_release" if prev_tag else "configure_smoke_test",
                    }
                    if prev_tag:
                        item["previous_good_tag"] = prev_tag
                    needs_you.append(item)
                    seen_ids.add(rel_key)

    for p in parked:
        pid = str(p["phase_id"])
        if pid in seen_ids:
            continue
        next_step = str(p.get("next_step") or DEFAULT_PARK_ACTION)
        phase_row = store.get_phase(pid) or {}
        needs_you.append({
            "phase_id": pid,
            # The plan that owns the phase, so "resume" restarts that plan, not the project's oldest one.
            "plan_id": phase_row.get("plan_id"),
            "headline": f"Phase {p['phase_id']} is parked",
            "detail": str(p.get("reason", "Needs attention")),
            "parked_at": p.get("parked_at"),
            "dismissable": True,
            "action": next_step,
            "action_kind": park_action_kind(next_step),
            **({"known_fix": known} if (known := known_fix_for_park(store, str(p.get("reason", "")), project_id)) else {}),
        })
        seen_ids.add(pid)

    # 2. Phases status for 'done_tonight' and 'next'
    all_phases = store.list_phases(project_id=project_id)
    # Reconstruct this run from durable events after a refresh.
    events = store.list_events(limit=-1)
    marker = f"Started run for {proj_name} (project {project_id})."
    legacy_marker = f"Started run for {proj_name}."
    start = next((i for i in range(len(events) - 1, -1, -1)
                  if events[i]["kind"] == "run.started" and events[i]["plain_text"] in (marker, legacy_marker)), None)
    run_events = events[start + 1:] if start is not None else []
    phase_ids = {str(p["id"]) for p in all_phases}
    skipped_ids = {str(e["phase_id"]) for e in run_events
                   if e["kind"] == "phase.skipped" and str(e.get("phase_id")) in phase_ids}
    # A retired phase can be left in a mid-run status (for example verifying_build); it is not running.
    active = next((p for p in all_phases if p.get("status") in ACTIVE_STATUSES and not p.get("retired_at")), None)
    if active and current_phase_title is None:
        current_phase_title = str(active.get("title") or active["id"])
        stage = str(active.get("status") or "running")
        stage_labels = {"preparing_worktree": "Preparing worktree", "running": "Implementing",
                        "working": "Implementing", "implementing": "Implementing",
                        "watching_ci": "Checking CI", "merging": "Merging",
                        "verifying_build": "Checking the main build", "releasing": "Releasing"}
        current_step = f"{current_phase_title}: {stage_labels.get(stage, stage.replace('_', ' ').capitalize())}"
        invocation = next((e for e in reversed(run_events) if e.get("phase_id") == active["id"]
                           and e["kind"] == "runner.invoked"), None)
        runner = "agy"
        if invocation and stage in ("running", "working", "implementing"):
            match = re.search(r" attempt \d+ to (.+?) \(model: (.*?);", invocation["plain_text"])
            if match:
                runner, model = match.groups()
                current_engine = f"{runner} ({model})" if model != "default" else runner
            else:
                steps = store.list_steps(active["id"])
                current_engine = str(steps[-1].get("runner") or "") if steps else None
                runner = current_engine or runner
        remaining = sum(1 for p in all_phases if p.get("status") in ("pending", "queued") and not p.get("retired_at"))
        eta_formatted = Scheduler(store, QuotaLedger(store)).calculate_eta(remaining, "implement", runner).formatted
    done_tonight: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []

    for ph in all_phases:
        st = ph.get("status", "pending")
        if str(ph["id"]) in skipped_ids:
            skipped.append({"phase_id": ph["id"], "title": ph.get("title", ph["id"]), "status": st})
        elif st in ("merged", "completed"):
            steps = store.list_steps(ph["id"])
            runners = list({s["runner"] for s in steps if s.get("runner")})
            done_tonight.append({
                "phase_id": ph["id"],
                "title": ph.get("title", ph["id"]),
                "status": st,
                "runners": runners,
                "pr_number": ph.get("pr_number"),
            })
        elif st in ("pending", "queued") and not ph.get("retired_at"):
            upcoming.append({
                "phase_id": ph["id"],
                "title": ph.get("title", ph["id"]),
                "status": st,
            })

    # 3. Usage tonight per engine. "Tonight" starts at the same boundary the spend line uses.
    since = tonight_start()
    # Only real CLI runs count: runners write one "run" (or "idle_hang") row per call. Rate-limit errors,
    # pre-dispatch markers, council bookkeeping and ccusage token imports are other rows for the same call.
    ledger = [
        e for e in store.get_ledger_entries(limit=5000)
        if str(e.get("created_at") or "") >= since and e.get("event") in CALL_EVENTS
    ]
    engine_usage: dict[str, dict[str, int]] = {}
    for entry in ledger:
        eng = entry.get("runner", "unknown")
        if eng not in engine_usage:
            engine_usage[eng] = {"invocations": 0, "tokens": 0}
        engine_usage[eng]["invocations"] += 1
        engine_usage[eng]["tokens"] += int(entry.get("tokens_in", 0)) + int(entry.get("tokens_out", 0))

    # 4. Handoffs count
    handoffs = [h for h in store.list_handoffs() if str(h.get("ts") or "") >= since]
    handoff_count = len(handoffs)

    # 4b. Gold saved tonight (estimate) (BLUEPRINT 5h)
    stats = store.get_engine_stats()
    economy_engines = {e["id"] for e in store.list_engines() if e.get("cost_tier") == "economy"}
    economy_successes = sum(s.get("successes", 0) for s in stats if s.get("engine") in economy_engines)
    gold_saved_dollars = round(economy_successes * 0.30, 2)
    gold_saved_tokens = economy_successes * 15000
    gold_saved_tonight = {
        "jobs_done": economy_successes,
        "cost_saved_usd": gold_saved_dollars,
        "tokens_saved": gold_saved_tokens,
        "estimate_label": f"${gold_saved_dollars} gold saved tonight (estimate)",
    }

    # 4c. Token optimizer savings tonight (estimate) and warnings (BLUEPRINT 5g)
    token_savings_tonight = ABFramework(store).summarize_tonight()
    for warn in token_savings_tonight.get("warnings", []):
        needs_you.append({
            "phase_id": "token_optimizer",
            "headline": "Token optimizer warning",
            "detail": str(warn),
            "action": "Open Settings",
            "action_kind": "open_settings",
        })

    # 4d. Tonight's pipeline economics & budget line (AGENT_PIPELINE §11.1)
    budget_tonight = PipelineEconomics(store).get_tonight_spend_summary()
    active_task = next(
        (t for t in store.list_tasks(project_id=project_id) if str(t.get("status") or "") in ("RUNNING", "VERIFYING", "REVIEWING", "APPROVED", "MERGED")),
        None,
    )
    active_risk_class = str(active_task.get("risk_class") or "") if active_task else None
    active_pipeline_stage = str(active_task.get("status") or "") if active_task else None

    phase_events = [e for e in run_events if active and e.get("phase_id") == active["id"]]
    phase_start = next((e.get("ts") for e in reversed(phase_events) if e["kind"] == "phase.started"), None)
    stage_kinds = {"preparing_worktree": "phase.started", "implementing": "phase.implementing",
                   "watching_ci": "phase.resumed", "merging": "phase.merging"}
    stage_kind = stage_kinds.get(str(active.get("status") or "")) if active else None
    stage_start = next((e.get("ts") for e in reversed(phase_events) if e["kind"] == stage_kind), None)

    if active_task and active and active_task.get("phase_id") == active["id"]:
        transitions = store.list_task_transitions(str(active_task["id"]))
        stage_start = next((tr["created_at"] for tr in reversed(transitions)
                            if tr["to_status"] == active_task["status"]), stage_start)
        # A restarted phase keeps its task status; the stage cannot have begun before this start.
        stage_start = later_ts(stage_start, phase_start)

    # Every attention item is collected so the count is honest; Mission Control lists the first few.
    needs_you_all = list(needs_you)
    needs_you_total = len(needs_you_all)
    needs_you = needs_you_all[:NEEDS_YOU_SHOWN]

    # 5. One-line plain English headline
    if needs_you:
        headline = f"{needs_you_total} item(s) need your attention · {len(done_tonight)} completed tonight"
        state = "attention"
    elif current_phase_title:
        eta_part = f" · {eta_formatted}" if eta_formatted else ""
        headline = f"Working on {current_phase_title}{eta_part}"
        state = "working"
    elif done_tonight and not upcoming:
        headline = f"All {len(done_tonight)} phases completed cleanly tonight"
        state = "good"
    elif upcoming:
        headline = f"{proj_name} · {len(upcoming)} phase(s) ready to run"
        state = "idle"
    else:
        headline = f"{proj_name} is ready — create or import a plan to start"
        state = "idle"

    return {
        "project_id": project_id,
        "project_name": proj_name,
        "state": state,
        "headline": headline,
        "needs_you": needs_you,
        "needs_you_total": needs_you_total,
        "needs_you_all": needs_you_all,
        "done_tonight": done_tonight,
        "skipped": skipped,
        "progress": {"done": len(done_tonight), "total": len(all_phases) - len(skipped)},
        "now": {
            "phase": current_phase_title,
            "phase_id": str(active["id"]) if active else None,
            "step": current_step,
            "engine": current_engine,
            "eta": eta_formatted,
            "risk_class": active_risk_class,
            "pipeline_stage": active_pipeline_stage,
            "phase_started_at": phase_start,
            "stage_started_at": stage_start,
            "learning_eta": bool(active and not store.get_durations()),
        },
        "next": upcoming[:3],
        "usage_tonight": engine_usage,
        "budget_tonight": budget_tonight,
        "gold_saved_tonight": gold_saved_tonight,
        "token_savings_tonight": token_savings_tonight,
        "handoff_count": handoff_count,
        "time_errors": time_errors_text(latest_project_summary(store, project_id)),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def write_morning_digest(
    output_dir: Path,
    project_name: str,
    summary_rows: list[dict[str, Any]],
    deck: dict[str, Any] | None = None,
) -> Path:
    """Write human-readable MORNING_DIGEST.md to the project output directory."""
    output_dir.mkdir(parents=True, exist_ok=True)
    digest_path = output_dir / "MORNING_DIGEST.md"
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    lines = [
        f"# {project_name}: Continuous Delivery Digest ({now_str})",
        "",
        "## Summary",
    ]

    if deck:
        lines.append(f"**Status**: {deck.get('headline', 'Continuous run completed.')}\n")
        if deck.get("needs_you"):
            lines.append("### Attention Required")
            for item in deck["needs_you"]:
                lines.append(f"- **{item['headline']}**: {item['detail']} -> *Action: {item['action']}*")
            lines.append("")

    lines.extend([
        "## Phase Breakdown",
        "",
        "| Phase | Engine(s) | Status | Details |",
        "| :--- | :--- | :--- | :--- |",
    ])

    for r in summary_rows:
        title = r.get("title", r.get("phase_id", "Phase"))
        runner = r.get("runner", "auto")
        status = r.get("status", "UNKNOWN")
        detail = r.get("detail", "")
        lines.append(f"| {title} | `{runner}` | **{status}** | {detail} |")

    lines.append("")
    lines.extend(["## Time and errors", "", (deck or {}).get("time_errors", "No time or errors recorded yet."), ""])
    if deck and deck.get("usage_tonight"):
        lines.append("## AI Usage Tonight")
        for eng, stats in deck["usage_tonight"].items():
            lines.append(f"- **{eng}**: {stats['invocations']} run(s), ~{stats['tokens']} tokens")
        if deck.get("handoff_count"):
            lines.append(f"- **Handoffs triggered**: {deck['handoff_count']}")
        lines.append("")

    if deck and deck.get("token_savings_tonight"):
        ts = deck["token_savings_tonight"]
        lines.append("## Token Optimizer Savings (Estimate)")
        lines.append(f"- **Tonight total**: {ts.get('estimateLabel', '~0 tokens saved tonight (estimate)')}")
        for item in ts.get("perTool", []):
            status_note = " (auto-disabled)" if item.get("autoDisabled") else ""
            lines.append(f"- **{item['tool']}**{status_note}: {item.get('estimateLabel', '~0 tokens saved (estimate)')}")
        for warn in ts.get("warnings", []):
            lines.append(f"- **Note**: {warn}")
        lines.append("")

    _write_text_with_retry(digest_path, "\n".join(lines) + "\n")
    return digest_path


def _write_text_with_retry(path: Path, text: str, attempts: int = 4) -> None:
    """Write via a temp file and replace, retrying briefly: OneDrive or a viewer can lock the file for a moment."""
    tmp = path.with_name(path.name + ".tmp")
    for attempt in range(attempts):
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5 * (attempt + 1))
