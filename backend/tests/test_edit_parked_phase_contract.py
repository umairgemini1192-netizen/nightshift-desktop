"""Regression: editing a parked phase's prompt/title records a new contract version, nothing else is loosened."""

from __future__ import annotations

from nightshift.bridge import BridgeAPI
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.store import Store


def _setup(tmp_path, status="parked", task_status="RUNNING"):
    store = Store(tmp_path / "d.db")
    store.migrate()
    bridge = BridgeAPI(store, EventBus(store=store), ModuleRegistry())
    store.create_project("p", "Project", "owner/repo", "/path")
    store.create_plan("one", "p", "One")
    store.upsert_phase("ph", "one", "Old title", "feat/ph", prompt="old prompt", status=status, attempt=2)
    task, contract = store.create_task_with_contract(
        task_id="task-ph", phase_id="ph", plan_id="one", title="Old title", branch="feat/ph"
    )
    store.connection.execute("UPDATE tasks SET status=? WHERE id='task-ph'", (task_status,))
    store.connection.commit()
    return store, bridge, contract


def _save(bridge, title, prompt):
    resp = bridge.call(
        "plan.save",
        {"plan": {"id": "one", "project_id": "p"}, "phases": [{"id": "ph", "title": title, "branch": "feat/ph", "prompt": prompt}]},
    )
    assert resp["ok"], resp


def test_edited_parked_phase_gets_new_contract_and_title_keeps_attempts(tmp_path):
    store, bridge, v1 = _setup(tmp_path)
    _save(bridge, "New title", "new prompt")
    task = store.get_task("task-ph")
    assert task["contract_id"] == "task-ph-v2"
    assert task["contract_sha256"] != v1["contract_sha256"]
    assert task["title"] == "New title"
    assert store.get_phase("ph")["attempt"] == 2  # attempt guard untouched
    store.close()


def test_unedited_parked_phase_keeps_contract(tmp_path):
    store, bridge, _ = _setup(tmp_path)
    _save(bridge, "Old title", "old prompt")
    assert store.get_task("task-ph")["contract_id"] == "task-ph-v1"
    store.close()


def test_edit_of_non_parked_phase_keeps_contract(tmp_path):
    store, bridge, _ = _setup(tmp_path, status="pending")
    _save(bridge, "New title", "new prompt")
    assert store.get_task("task-ph")["contract_id"] == "task-ph-v1"
    store.close()


def test_edit_of_parked_phase_with_merged_task_keeps_contract(tmp_path):
    store, bridge, _ = _setup(tmp_path, task_status="MERGED")
    _save(bridge, "New title", "new prompt")
    assert store.get_task("task-ph")["contract_id"] == "task-ph-v1"
    store.close()
