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


def test_a_burst_of_saves_for_one_park_counts_once(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        for _ in range(3):
            save_stop_lesson(store, "p1", REASON, FIX)
        assert known_fix_for_park(store, REASON) is None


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
