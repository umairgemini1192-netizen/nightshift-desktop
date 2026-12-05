"""Mission Control timing: per-stage seconds derived from each task's recorded status changes."""

from __future__ import annotations

from nightshift.modules.pipeline_ledger import _open_verifying_operation_seconds, _stage_seconds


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
    attempts = [{"stage": "TRIAGE", "wall_seconds": 60.0, "started_at": "2026-12-05T01:23:00+00:00"}]
    # Ledger rows are written when the operation finishes.
    ledger = [
        {"role": "fixer", "wall_seconds": 90.0, "created_at": "2026-12-05T01:26:00+00:00"},
        {"role": "review_fixer", "wall_seconds": 30.0, "created_at": "2026-12-05T01:27:00+00:00"},
        {"role": "reviewer", "wall_seconds": 180.0, "created_at": "2026-12-05T01:30:00+00:00"},
        {"role": "coder", "wall_seconds": 999.0, "created_at": "2026-12-05T01:20:00+00:00"},  # already the RUNNING span
    ]
    seconds = _stage_seconds(transitions, attempts, created_at="2026-12-05T01:00:00+00:00", ledger_rows=ledger)
    assert seconds == {
        "PLAN": 60.0,
        "CODE": 1200.0,
        # 10 minutes verifying, less triage (1m), fixes (2m) and the independent review (3m) that ran inside it
        "MECHANICAL": 240.0,
        "TRIAGE": 60.0,
        "FIX": 120.0,
        "REVIEW": 180.0,
        "GATES": 300.0,  # REVIEWING is the merge-gate check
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
    # REVIEWING (the gate check) is still open: no GATES time yet, and nothing after it is counted.
    # REVIEW ran inside VERIFYING with no recorded time, so it counts as 0 on this task.
    assert seconds["REVIEW"] == 0.0
    assert "GATES" not in seconds and "MERGE" not in seconds


def test_a_task_still_queued_has_no_timing_yet() -> None:
    assert _stage_seconds([], [], created_at="2026-12-05T01:00:00Z") == {}
    assert _stage_seconds([], []) == {}

def test_each_verification_only_loses_the_operations_that_ran_inside_it() -> None:
    # Verified once with a 6 minute review, then the base moved and the task is verifying again.
    transitions = [
        _tr("QUEUED", "RUNNING", "2026-12-05T01:00:00Z"),
        _tr("RUNNING", "VERIFYING", "2026-12-05T01:10:00Z"),
        _tr("VERIFYING", "RUNNING", "2026-12-05T01:20:00Z"),
        _tr("RUNNING", "VERIFYING", "2026-12-05T01:25:00Z"),
    ]
    ledger = [{"role": "reviewer", "wall_seconds": 360.0, "created_at": "2026-12-05T01:19:00Z"}]
    seconds = _stage_seconds(transitions, [], created_at="2026-12-05T01:00:00Z", ledger_rows=ledger)
    assert seconds["MECHANICAL"] == 240.0  # 10 minutes less the review inside that first verification
    assert seconds["REVIEW"] == 360.0
    # The open verification has had no operations yet, so the live clock is not reduced by the old review.
    assert _open_verifying_operation_seconds(transitions, [], created_at="2026-12-05T01:00:00Z", ledger_rows=ledger) == 0.0

    # A triage that started in the open verification does come off its clock.
    attempts = [{"stage": "TRIAGE", "wall_seconds": 45.0, "started_at": "2026-12-05T01:27:00Z"}]
    assert _open_verifying_operation_seconds(
        transitions, attempts, created_at="2026-12-05T01:00:00Z", ledger_rows=ledger
    ) == 45.0
    # Not verifying now: nothing to take off.
    assert _open_verifying_operation_seconds(transitions[:3], attempts, ledger_rows=ledger) == 0.0

def test_operations_before_a_restart_stay_off_the_restarted_clock() -> None:
    transitions = [
        _tr("QUEUED", "RUNNING", "2026-12-05T01:00:00Z"),
        _tr("RUNNING", "VERIFYING", "2026-12-05T01:10:00Z"),
    ]
    # A 10 minute fix ran, then the phase was parked and started again at 02:00 still VERIFYING.
    ledger = [{"role": "fixer", "wall_seconds": 600.0, "created_at": "2026-12-05T01:25:00Z"}]
    assert _open_verifying_operation_seconds(transitions, [], ledger_rows=ledger) == 600.0
    assert _open_verifying_operation_seconds(
        transitions, [], ledger_rows=ledger, clock_start="2026-12-05T02:00:00Z"
    ) == 0.0


def test_a_core_step_with_no_measured_time_is_left_out_not_counted_as_zero() -> None:
    # Resumed straight into verification: coding was never measured on this task, so it must not teach
    # estimates that Code takes 0 seconds. Skippable steps passed without time still count as 0.
    transitions = [
        _tr("QUEUED", "VERIFYING", "2026-12-05T01:00:05Z"),
        _tr("VERIFYING", "REVIEWING", "2026-12-05T01:05:05Z"),
    ]
    seconds = _stage_seconds(transitions, [], created_at="2026-12-05T01:00:00Z")
    assert seconds["PLAN"] == 5.0
    assert "CODE" not in seconds
    assert seconds["MECHANICAL"] == 300.0
    assert seconds["TRIAGE"] == 0.0 and seconds["FIX"] == 0.0 and seconds["REVIEW"] == 0.0