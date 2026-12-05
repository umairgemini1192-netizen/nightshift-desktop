"""Regression: a parked phase must not show as a live running stage in the Active Pipeline."""

from __future__ import annotations

from pathlib import Path

from nightshift.modules.pipeline_ledger import PipelineLedgerService
from nightshift.store import Store


def _store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "p.db")
    store.migrate()
    with store.connection:
        store.connection.execute(
            "INSERT INTO projects (id,name,repo,local_path,created_at,updated_at) VALUES ('p','P','r','x','2026-01-01','2026-01-01')"
        )
        store.connection.execute(
            "INSERT INTO plans (id,project_id,title,created_at,updated_at) VALUES ('plan','p','Plan','2026-01-01','2026-01-01')"
        )
        store.connection.execute("INSERT INTO phases (id,plan_id,title,branch) VALUES ('phase','plan','Phase','branch')")
    store.create_task_with_contract(task_id="task", phase_id="phase", plan_id="plan", title="Task", branch="branch")
    store.connection.execute("UPDATE tasks SET status='REVIEWING' WHERE id='task'")
    store.connection.commit()
    return store


def _task(store: Store) -> dict:
    overview = PipelineLedgerService(store).get_overview(project_id="p")
    return next(t for t in overview["activeTasks"] if t["id"] == "task")


def test_running_phase_still_shows_running_stage(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        task = _task(store)
        assert task["status"] == "REVIEWING"
        assert any(s["status"] == "running" for s in task["stages"])


def test_parked_phase_shows_parked_and_no_running_stage(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        store.park_phase("phase", reason="Needs the owner", next_step="Fix it")
        task = _task(store)
        assert task["status"] == "PARKED"
        assert not any(s["status"] == "running" for s in task["stages"])
        assert task["stageStartedAt"] is None
        assert task["blockReason"] == "Needs the owner"


def test_stopped_phase_shows_stopped(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        store.connection.execute("UPDATE phases SET status='stopped' WHERE id='phase'")
        store.connection.commit()
        assert _task(store)["status"] == "STOPPED"


def test_restarted_phase_clock_starts_at_the_latest_start_not_the_first(tmp_path: Path) -> None:
    """A parked phase started again keeps its task status; the stage clock must not count from days ago."""
    from nightshift.engine.deck import later_ts
    from nightshift.events import Event, EventBus

    with _store(tmp_path) as store:
        store.connection.execute(
            "INSERT INTO task_transitions (task_id, from_status, to_status, reason, actor, idempotency_key, created_at)"
            " VALUES ('task', 'RUNNING', 'REVIEWING', 'r', 'engine', 'k1', '2026-12-02T16:37:51+00:00')"
        )
        store.connection.commit()
        assert _task(store)["stageStartedAt"] == "2026-12-02T16:37:51+00:00"
        EventBus(store).emit(Event(kind="phase.started", phase_id="phase", plain_text="Started again"))
        restarted = store.latest_event_ts("phase.started", "phase")
        assert restarted and _task(store)["stageStartedAt"] == restarted

    assert later_ts("2026-12-02T16:37:51+00:00", None) == "2026-12-02T16:37:51+00:00"
    assert later_ts(None, "2026-12-05T08:51:27Z") == "2026-12-05T08:51:27Z"
    assert later_ts("2026-12-05T09:00:00Z", "2026-12-05T08:51:27Z") == "2026-12-05T09:00:00Z"