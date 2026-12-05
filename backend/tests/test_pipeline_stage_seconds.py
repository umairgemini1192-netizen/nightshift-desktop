"""Mission Control timing: per-stage seconds derived from each task's recorded status changes."""

from __future__ import annotations

from nightshift.modules.pipeline_ledger import _stage_seconds


def _tr(frm: str, to: str, at: str) -> dict[str, str]:
    return {"from_status": frm, "to_status": to, "created_at": at}


def test_released_task_times_every_stage_by_what_each_status_covers() -> None:
    # Production writes no transition for the initial QUEUED status; the task's creation time opens it.
    transitions = [
        _tr("QUEUED", "RUNNING", "2026-12-05T01:01:00+00:00"),
        _tr("RUNNING", "VERIFYING", "2026-12-05T01:21:00+00:00"),
        _tr("VERIFYING", "REVIEWING", "2026-12-05T01:31:00+00:00"),
        _tr("REVIEWING", "APPROVED", "2026-12-05T01:36:00+00:00"),
        _tr("APPROVED", "MERGED", "2026-12-05T01:38:00+00:00"),
        _tr("MERGED", "RELEASED", "2026-12-05T01:48:00+00:00"),
    ]
    attempts = [{"stage": "TRIAGE", "wall_seconds": 120.0}]
    seconds = _stage_seconds(transitions, attempts, created_at="2026-12-05T01:00:00+00:00")
    assert seconds == {
        "PLAN": 60.0,
        "CODE": 1200.0,
        "MECHANICAL": 480.0,  # 10 minutes verifying, less the 2 minutes of triage inside it
        "TRIAGE": 120.0,
        "FIX": 0.0,  # nothing failed, so no fix time on this task
        "REVIEW": 300.0,  # review and the gate check both run while REVIEWING
        "GATES": 0.0,
        "MERGE": 120.0,  # APPROVED -> MERGED is the merge itself
        "RELEASE": 600.0,  # MERGED -> RELEASED is publishing and the smoke test
    }


def test_open_span_is_left_out_and_finished_stages_without_time_count_as_zero() -> None:
    transitions = [
        _tr("QUEUED", "RUNNING", "2026-12-05T01:05:00Z"),
        _tr("RUNNING", "VERIFYING", "2026-12-05T01:10:00Z"),
        _tr("VERIFYING", "RUNNING", "2026-12-05T01:15:00Z"),
        _tr("RUNNING", "BLOCKED", "not a time"),
        _tr("BLOCKED", "REVIEWING", "2026-12-05T01:30:00Z"),
    ]
    seconds = _stage_seconds(transitions, [], created_at="2026-12-05T01:00:00Z")
    assert seconds["PLAN"] == 300.0
    assert seconds["CODE"] == 300.0  # the second RUNNING span ends at an unreadable time, so only the first counts
    assert seconds["MECHANICAL"] == 300.0
    assert seconds["TRIAGE"] == 0.0 and seconds["FIX"] == 0.0
    # REVIEWING is still open: no REVIEW time yet, and nothing after it is counted.
    assert "REVIEW" not in seconds and "GATES" not in seconds


def test_a_task_still_queued_has_no_timing_yet() -> None:
    assert _stage_seconds([], [], created_at="2026-12-05T01:00:00Z") == {}
    assert _stage_seconds([], []) == {}