from __future__ import annotations

from pathlib import Path

from nightshift.stop_lessons import known_fix_for_park, save_stop_lesson
from nightshift.store import Store

REASON = "Local checkout does not match the PR head."
FIX = "Check GitHub access, then resume"


def _store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "k.db")
    store.migrate()
    return store


def test_no_known_fix_after_a_single_stop(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        save_stop_lesson(store, "p1", REASON, FIX)
        assert known_fix_for_park(store, REASON) is None


def test_known_fix_after_the_same_stop_in_two_phases(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        save_stop_lesson(store, "p1", REASON, FIX)
        save_stop_lesson(store, "p2", REASON, FIX)
        known = known_fix_for_park(store, REASON)
        assert known == {"seen": 2, "fix": FIX}


def test_parking_again_with_the_same_reason_is_not_a_new_stop(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        store.create_project("project", "Project", "owner/repo", str(tmp_path))
        store.create_plan("plan", "project", "Plan")
        store.upsert_phase("p1", "plan", "Widget", "feat/w", status="running", position=0)
        store.park_phase("p1", REASON, FIX)
        store.park_phase("p1", REASON, FIX, stacked_children=["c1"])
        assert known_fix_for_park(store, REASON) is None
        store.unpark_phase("p1")
        store.park_phase("p1", REASON, FIX)
        assert known_fix_for_park(store, REASON) == {"seen": 2, "fix": FIX}


def test_a_retry_that_fails_again_counts_as_a_new_stop(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        store.create_project("project", "Project", "owner/repo", str(tmp_path))
        store.create_plan("plan", "project", "Plan")
        store.upsert_phase("p1", "plan", "Widget", "feat/w", status="running", position=0)
        store.park_phase("p1", REASON, FIX)
        # The retry starts running again but keeps the parked record until it succeeds.
        store.upsert_phase("p1", "plan", "Widget", "feat/w", status="preparing_worktree", position=0)
        store.park_phase("p1", REASON, FIX)
        assert known_fix_for_park(store, REASON) == {"seen": 2, "fix": FIX}


def test_project_ids_are_matched_ignoring_case(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        store.create_project("Project-A", "A", "o/a", str(tmp_path))
        store.create_plan("plan-a", "Project-A", "A")
        store.upsert_phase("p1", "plan-a", "One", "feat/1", status="running", position=0)
        store.upsert_phase("p2", "plan-a", "Two", "feat/2", status="running", position=1)
        save_stop_lesson(store, "p1", REASON, FIX)
        save_stop_lesson(store, "p2", REASON, FIX)
        assert known_fix_for_park(store, REASON, "Project-A") == {"seen": 2, "fix": FIX}


def test_a_different_cause_is_not_matched(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        save_stop_lesson(store, "p1", REASON, FIX)
        save_stop_lesson(store, "p2", REASON, FIX)
        assert known_fix_for_park(store, "GitHub release creation failed: Command timed out after 180s") is None


def test_another_projects_fix_is_not_used(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        for pid, name in (("a", "A"), ("b", "B")):
            store.create_project(pid, name, f"o/{pid}", str(tmp_path))
            store.create_plan(f"plan-{pid}", pid, name)
        store.upsert_phase("pa", "plan-a", "Phase A", "feat/a", status="running", position=0)
        store.upsert_phase("pb", "plan-b", "Phase B", "feat/b", status="running", position=0)
        save_stop_lesson(store, "pa", REASON, "Inspect the phase")
        save_stop_lesson(store, "pb", REASON, FIX)
        # Each project has seen the stop once, so neither has a known fix of its own.
        assert known_fix_for_park(store, REASON, "a") is None
        assert known_fix_for_park(store, REASON, "b") is None
