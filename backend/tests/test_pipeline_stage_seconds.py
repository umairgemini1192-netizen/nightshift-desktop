"""Mission Control timing: per-stage seconds derived from each task's recorded status changes."""

from __future__ import annotations

from nightshift.modules.pipeline_ledger import _stage_seconds


def test_stage_seconds_come_from_status_history_and_keep_triage_time_once() -> None:
    transitions = [
        {"to_status": "QUEUED", "created_at": "2026-12-05T01:00:00+00:00"},
        {"to_status": "RUNNING", "created_at": "2026-12-05T01:01:00+00:00"},
        {"to_status": "VERIFYING", "created_at": "2026-12-05T01:21:00+00:00"},
        {"to_status": "REVIEWING", "created_at": "2026-12-05T01:31:00+00:00"},
        {"to_status": "APPROVED", "created_at": "2026-12-05T01:36:00+00:00"},
    ]
    attempts = [{"stage": "TRIAGE", "wall_seconds": 120.0}]
    seconds = _stage_seconds(transitions, attempts)
    assert seconds == {
        "PLAN": 60.0,
        "CODE": 1200.0,
        "MECHANICAL": 480.0,  # 10 minutes verifying, less the 2 minutes of triage inside it
        "TRIAGE": 120.0,
        "REVIEW": 300.0,
    }
    # The stage still going (APPROVED, waiting to merge) has no end yet, so it is not counted.
    assert "GATES" not in seconds


def test_stage_seconds_add_up_a_stage_entered_twice_and_skip_bad_rows() -> None:
    transitions = [
        {"to_status": "RUNNING", "created_at": "2026-12-05T01:00:00Z"},
        {"to_status": "VERIFYING", "created_at": "2026-12-05T01:10:00Z"},
        {"to_status": "RUNNING", "created_at": "2026-12-05T01:15:00Z"},
        {"to_status": "BLOCKED", "created_at": "not a time"},
        {"to_status": "VERIFYING", "created_at": "2026-12-05T01:30:00Z"},
    ]
    seconds = _stage_seconds(transitions, [])
    assert seconds["CODE"] == 600.0  # the second RUNNING span ends at an unreadable time, so only the first counts
    assert seconds["MECHANICAL"] == 300.0
    assert _stage_seconds([], []) == {}