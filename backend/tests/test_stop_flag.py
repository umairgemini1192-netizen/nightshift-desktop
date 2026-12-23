"""Tests for STOP.flag clean between-step stop and plain-English UI reporting."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.bridge import BridgeAPI
from nightshift.engine.deck import generate_deck_data
from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig, STOP_FLAG_FILENAME, STOP_FLAG_REASON
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store


@pytest.fixture(autouse=True)
def isolate_host_preflight() -> Iterator[None]:
    """Use the fake command runner regardless of installed tools or disk space."""
    with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage",
        return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3),
    ):
        yield


def _ok_login_runner(cmd: list[str], timeout: int) -> tuple[int, str, str, bool]:
    return 0, "Logged in", "", False


def _engine(store: Store, vcs: FakeGitGh, runner: FakeRunner) -> EngineStateMachine:
    quota = QuotaLedger(store)
    logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
    engine = EngineStateMachine(store, EventBus(store), quota, vcs=vcs, runners={"agy": runner}, login_checker=logins)
    engine._wait_step_seconds = 0.01
    return engine


@pytest.mark.asyncio
async def test_stop_flag_mid_run_stops_after_current_step(tmp_path: Path) -> None:
    """Creating STOP.flag mid-run stops after the current step, parks the phase, and starts no new work."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME

        def create_flag_during_step(*_args) -> None:
            vcs.add_pr("feat/p1", number=101)
            flag_path.write_text("stop\n", encoding="utf-8")

        runner = FakeRunner(name="agy", on_call=create_flag_during_step)
        engine = _engine(store, vcs, runner)
        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phases = [
            PhaseDefinition(id="p1", title="Phase One", branch="feat/p1", auto_merge=True),
            PhaseDefinition(id="p2", title="Phase Two", branch="feat/p2", auto_merge=True),
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, phases)

        assert len(runner.calls) == 1
        assert len(rows) == 1
        assert rows[0]["phase_id"] == "p1"
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == STOP_FLAG_REASON

        parked = store.get_parked("p1")
        assert parked is not None
        assert parked["reason"] == STOP_FLAG_REASON
        assert (store.get_phase("p2") or {}).get("status") == "pending"
        assert not vcs.merged_prs

        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "run.stopped" in kinds
        assert "run.finished" not in kinds

        # Removing STOP.flag must not auto-resume anything.
        flag_path.unlink()
        assert store.get_parked("p1") is not None
        assert len(runner.calls) == 1


@pytest.mark.asyncio
async def test_stop_flag_before_run_starts_no_work(tmp_path: Path) -> None:
    """When STOP.flag already exists before a run, no phase or runner starts."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        (tmp_path / STOP_FLAG_FILENAME).write_text("stop\n", encoding="utf-8")
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy")
        engine = _engine(store, vcs, runner)
        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phases = [PhaseDefinition(id="p1", title="Phase One", branch="feat/p1")]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, phases)

        assert rows == []
        assert runner.calls == []
        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "run.stopped" in kinds


@pytest.mark.asyncio
async def test_stop_flag_during_ci_watch_stops_before_merge(tmp_path: Path) -> None:
    """Creating STOP.flag during CI watch stops cleanly before merge and parks the phase."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME
        runner = FakeRunner(name="agy", on_call=lambda *_: vcs.add_pr("feat/p1", number=102))

        orig_watch = vcs.watch_pr_checks

        def watch_and_drop_flag(repo: str, pr_number: int, worktree_dir: Path, **kwargs):
            res = orig_watch(repo, pr_number, worktree_dir, **kwargs)
            flag_path.write_text("stop\n", encoding="utf-8")
            return res

        vcs.watch_pr_checks = watch_and_drop_flag  # type: ignore[method-assign]
        engine = _engine(store, vcs, runner)
        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phases = [PhaseDefinition(id="p1", title="Phase One", branch="feat/p1", auto_merge=True)]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, phases)

        assert len(rows) == 1
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == STOP_FLAG_REASON
        assert (store.get_parked("p1") or {}).get("reason") == STOP_FLAG_REASON
        assert not vcs.merged_prs


def test_stop_flag_bridge_and_deck_plain_english(tmp_path: Path) -> None:
    """Bridge and deck expose STOP.flag status and parked reason in plain English."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="parked")
        store.park_phase("p1", reason=STOP_FLAG_REASON, next_step="Remove STOP.flag and resume")

        flag_path = tmp_path / STOP_FLAG_FILENAME
        flag_path.write_text("stop\n", encoding="utf-8")

        events = EventBus(store)
        registry = ModuleRegistry()
        engine = EngineStateMachine(store, events, QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner()})
        bridge = BridgeAPI(store=store, events=events, registry=registry, engine=engine)

        snap = bridge.call("app.snapshot")
        assert snap["ok"] is True
        assert snap["data"]["stopFlagPresent"] is True

        status = bridge.call("engine.status", {"projectId": "proj-1"})
        assert status["ok"] is True
        assert status["data"]["stopFlagPresent"] is True

        start_res = bridge.call("engine.start", {"projectId": "proj-1", "planId": "plan-1"})
        assert start_res["ok"] is False
        assert "STOP.flag" in start_res["error"]

        deck = generate_deck_data(store, "proj-1")
        assert len(deck["needs_you"]) == 1
        item = deck["needs_you"][0]
        assert "STOP.flag" in item["detail"]
        assert "auto-resume" in item["detail"]
        assert item["action_kind"] == "resume_run"
