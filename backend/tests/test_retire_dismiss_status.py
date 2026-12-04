"""Retire a phase (hidden, skipped at Start run, history kept), dismiss stale warnings, and the live 'now running' record."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.bridge import BridgeAPI
from nightshift.engine.deck import generate_deck_data
from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.planner import PhaseDefinition, drop_retired
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import Event, EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner
from nightshift.store import Store


@pytest.fixture(autouse=True)
def _host_isolation() -> Iterator[None]:
    with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage", return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3)
    ):
        yield


def _store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "d.db")
    store.migrate()
    store.create_project("p", "Project", "owner/repo", "/path")
    store.create_plan("one", "p", "One")
    return store


def _with_history(store: Store, phase_id: str, status: str = "merged") -> None:
    store.upsert_phase(phase_id, "one", phase_id.upper(), f"feat/{phase_id}", status=status, pr_number=7)
    store.create_task_with_contract(task_id=f"task-{phase_id}", phase_id=phase_id, plan_id="one", title=phase_id, branch=f"feat/{phase_id}")


def test_save_that_removes_a_phase_with_history_retires_it_instead_of_failing(tmp_path):
    store = _store(tmp_path)
    bridge = BridgeAPI(store, EventBus(store=store), ModuleRegistry())
    _with_history(store, "old")
    store.upsert_phase("scratch", "one", "Scratch", "feat/scratch")  # never ran: safe to delete
    resp = bridge.call("plan.save", {"plan": {"id": "one", "project_id": "p"}, "phases": [
        {"id": "keep", "title": "Keep", "branch": "feat/keep"}]})
    assert resp["ok"], resp
    assert resp["data"]["retiredInstead"] == ["old"]
    assert store.get_phase("old")["retired_at"]            # hidden, not deleted
    assert store.get_phase("scratch") is None              # no history, so a real delete
    assert store.get_latest_task_contract("task-old")       # append-only history intact
    store.close()


@pytest.mark.parametrize(
    "trace",
    ["pr_number", "status", "parked", "handoff", "attempt", "started", "step", "guard_result", "event", "assignment"],
)
def test_save_retires_a_phase_with_any_recorded_trace_even_without_tasks(tmp_path, trace):
    """Codex review: each trace on its own (no task, no other record) is history, so the phase is retired, not deleted."""
    store = _store(tmp_path)
    bridge = BridgeAPI(store, EventBus(store=store), ModuleRegistry())
    if trace in ("step", "guard_result", "event", "assignment"):
        store.upsert_phase("old", "one", "Old", "feat/old")
        assert store.phase_has_history("old") is False  # nothing recorded yet
        if trace == "step":
            store.record_step("old", "implement", "agy", rc=0)
        elif trace == "guard_result":
            store.record_guard_result("old", "allowed_files", True)
        elif trace == "event":
            store.append_event(level="info", kind="phase.note", plain_text="Started looking", phase_id="old")
        else:
            store.upsert_phase_assignment("old", planned_engine="agy", override_engine="codex", model="o3")
    elif trace == "pr_number":
        store.upsert_phase("old", "one", "Old", "feat/old", pr_number=12)
    elif trace == "status":
        store.upsert_phase("old", "one", "Old", "feat/old", status="merged")
    elif trace == "attempt":
        store.upsert_phase("old", "one", "Old", "feat/old", attempt=2)
    elif trace == "started":
        store.upsert_phase("old", "one", "Old", "feat/old")
        store._conn.execute("UPDATE phases SET started_at = '2026-12-01T00:00:00Z' WHERE id = 'old'")
    elif trace == "parked":
        store.upsert_phase("old", "one", "Old", "feat/old")
        store.park_phase("old", reason="Needs the owner", next_step="Fix it")
    else:
        store.upsert_phase("old", "one", "Old", "feat/old")
        store.record_handoff("old", "claude", "agy", "Quota hit", "sha1234")
    assert store.phase_has_history("old")
    resp = bridge.call("plan.save", {"plan": {"id": "one", "project_id": "p"}, "phases": [
        {"id": "keep", "title": "Keep", "branch": "feat/keep"}]})
    assert resp["ok"], resp
    assert resp["data"]["retiredInstead"] == ["old"]
    assert store.get_phase("old")["retired_at"]
    if trace == "assignment":
        assert store.get_phase_assignment("old")["override_engine"] == "codex"  # not cascaded away
    store.close()


def test_a_fresh_pending_phase_still_has_no_history(tmp_path):
    store = _store(tmp_path)
    store.upsert_phase("scratch", "one", "Scratch", "feat/scratch")
    assert store.phase_has_history("scratch") is False
    assert store.phase_has_history("missing") is False
    store.close()


def test_append_only_trigger_still_blocks_deleting_a_contract(tmp_path):
    import sqlite3

    store = _store(tmp_path)
    _with_history(store, "old")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store.connection.execute("DELETE FROM phases WHERE id = 'old'")
    store.close()


def test_retire_and_restore_phase(tmp_path):
    store = _store(tmp_path)
    bridge = BridgeAPI(store, EventBus(store=store), ModuleRegistry())
    _with_history(store, "old")
    assert bridge.call("plan.retirePhase", {"phaseId": "old"})["ok"]
    got = bridge.call("plan.get", {"planId": "one"})["data"]["phases"]
    assert got[0]["retired_at"]
    assert store.get_phase("old")["status"] == "merged"     # status untouched
    assert bridge.call("plan.restorePhase", {"phaseId": "old"})["ok"]
    assert store.get_phase("old")["retired_at"] is None
    store.close()


def test_cannot_retire_a_running_phase(tmp_path):
    store = _store(tmp_path)
    bridge = BridgeAPI(store, EventBus(store=store), ModuleRegistry())
    _with_history(store, "live", status="watching_ci")
    resp = bridge.call("plan.retirePhase", {"phaseId": "live"})
    assert not resp["ok"] and "running" in resp["error"]
    assert store.get_phase("live")["retired_at"] is None
    store.close()


def test_drop_retired_treats_retired_dependencies_as_satisfied():
    phases = [PhaseDefinition(id="a", title="A", branch="b/a"),
              PhaseDefinition(id="b", title="B", branch="b/b", depends_on=["a"])]
    out = drop_retired(phases, {"a"})
    assert [p.id for p in out] == ["b"] and out[0].depends_on == []


def test_dismissed_warning_hidden_but_returns_if_parked_again(tmp_path):
    store = _store(tmp_path)
    bridge = BridgeAPI(store, EventBus(store=store), ModuleRegistry())
    store.upsert_phase("ph", "one", "Ph", "feat/ph")
    store.park_phase("ph", "old trouble", "look")
    assert len(generate_deck_data(store, "p")["needs_you"]) == 1
    assert bridge.call("mission.dismissParked", {"phaseId": "ph"})["ok"]
    assert generate_deck_data(store, "p")["needs_you"] == []
    assert store.get_parked("ph")                      # record and phase status kept
    assert store.get_phase("ph")["status"] == "parked"
    assert bridge.call("app.snapshot", {"projectId": "p"})["data"]["scenario"] != "failure"
    store.park_phase("ph", "new trouble", "look again")
    assert len(generate_deck_data(store, "p")["needs_you"]) == 1
    store.close()


@pytest.mark.asyncio
async def test_start_run_skips_retired_phase_and_names_the_project(tmp_path: Path) -> None:
    with Store(tmp_path / "e.db") as store:
        store.migrate()
        store.create_project("proj", "Proj", "o/r", str(tmp_path))
        store.create_plan("plan_default", "proj", "Plan")
        store.upsert_phase("old", "plan_default", "Old", "feat/old", status="merged", pr_number=5)
        store.retire_phase("old")
        vcs = FakeGitGh()
        seen: list[dict | None] = []
        runner = FakeRunner(name="agy", on_call=lambda *a: (vcs.add_pr("feat/new", number=9), seen.append(engine.current_activity)))
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=lambda cmd, to: (0, "OK", "", False))
        engine = EngineStateMachine(store, EventBus(store), quota, vcs=vcs, runners={"agy": runner}, login_checker=logins)
        out = tmp_path / "out"
        out.mkdir()
        project = ProjectConfig(id="proj", name="Proj", repo="o/r", local_path=tmp_path, output_dir=out)
        lookups: list[str] = []
        real = vcs.find_merged_pr
        vcs.find_merged_pr = lambda repo, branch: (lookups.append(branch), real(repo, branch))[1]
        phases = [PhaseDefinition(id="old", title="Old", branch="feat/old"),
                  PhaseDefinition(id="new", title="New", branch="feat/new", prompt="x", depends_on=["old"])]
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, phases)
        assert [r["phase_id"] for r in rows] == ["new"]
        assert "feat/old" not in lookups                      # never re-checked
        assert seen and seen[0]["project_id"] == "proj" and seen[0]["phase_id"] == "new"
        assert engine.current_activity is None                # cleared when the run ends


def test_running_now_names_the_running_project_even_when_another_is_selected(tmp_path):
    store = _store(tmp_path)
    store.create_project("other", "Other", "o/o", "/o")
    quota = QuotaLedger(store)
    bus = EventBus(store)
    engine = EngineStateMachine(store, bus, quota, vcs=FakeGitGh(), runners={"agy": FakeRunner(name="agy")})
    bridge = BridgeAPI(store, bus, ModuleRegistry(), engine=engine)
    store.upsert_phase("s2a", "one", "S2a", "feat/s2a")
    engine._is_running = True
    engine._set_activity("Starting the run", project_id="p")
    bus.emit(Event(kind="timing.ci_wait.start", plain_text="ci_wait start", phase_id="s2a", payload={"activity": "ci_wait"}))
    snap = bridge.call("app.snapshot", {"projectId": "other"})["data"]
    running = snap["runningNow"]
    assert running["projectName"] == "Project" and running["isViewedProject"] is False
    assert running["phaseTitle"] == "S2a" and "CI" in running["step"]
    assert "Waiting for next phase" not in str(snap["deck"]["now"])
    own = bridge.call("app.snapshot", {"projectId": "p"})["data"]
    assert own["runningNow"]["isViewedProject"] and "CI" in own["deck"]["now"]["step"]
    store.close()
