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
