"""Tests for STOP.flag clean between-step stop and plain-English UI reporting."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.bridge import BridgeAPI
from nightshift.engine.ci import CiWatchResult
from nightshift.engine.deck import generate_deck_data
from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig, STOP_FLAG_FILENAME, STOP_FLAG_REASON
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.base import RunnerResult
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
        assert "absent before resuming" in item["detail"]
        assert item["action_kind"] == "resume_run"


@pytest.mark.asyncio
async def test_stop_flag_during_review_blocks_review_fix_and_retry(tmp_path: Path) -> None:
    """Creating STOP.flag during independent review stops before retry, handoff, or review-fix AI."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME

        coder = FakeRunner(name="agy", on_call=lambda *_: vcs.add_pr("feat/p1", number=103))

        def create_flag_on_review(*_args) -> None:
            flag_path.write_text("stop\n", encoding="utf-8")

        # Return invalid review output so reviewer retry & handoff would normally trigger,
        # and verify STOP.flag prevents both retry and any review-fix AI call.
        reviewer = FakeRunner(
            name="codex",
            responses=[RunnerResult(rc=0, stdout="not valid json", stderr="")],
            on_call=create_flag_on_review,
        )
        alt_reviewer = FakeRunner(name="claude")
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": coder, "codex": reviewer, "claude": alt_reviewer},
            login_checker=logins,
        )
        engine._wait_step_seconds = 0.01
        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phases = [
            PhaseDefinition(
                id="p1",
                title="Phase One",
                branch="feat/p1",
                auto_merge=True,
                require_codex_review=True,
            )
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, phases)

        assert len(coder.calls) == 1
        assert len(reviewer.calls) == 1
        assert len(alt_reviewer.calls) == 0
        assert len(rows) == 1
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == STOP_FLAG_REASON
        assert rows[0].get("stop_flag") is True
        assert not vcs.merged_prs


@pytest.mark.asyncio
async def test_stop_flag_during_review_changes_verdict_blocks_review_fix(tmp_path: Path) -> None:
    """Creating STOP.flag during a review that returns P1/CHANGES stops before launching review-fix AI."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME

        coder = FakeRunner(name="agy", on_call=lambda *_: vcs.add_pr("feat/p1", number=104))

        def create_flag_on_review(*_args) -> None:
            flag_path.write_text("stop\n", encoding="utf-8")

        review_json = json.dumps(
            {
                "verdict": "CHANGES",
                "summary": "Found blocking issue",
                "findings": [
                    {
                        "priority": "P1",
                        "kind": "bug",
                        "file": "app.py",
                        "line": 1,
                        "message": "Null check missing",
                    }
                ],
            }
        )
        reviewer = FakeRunner(
            name="codex",
            responses=[RunnerResult(rc=0, stdout=review_json, stderr="")],
            on_call=create_flag_on_review,
        )
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": coder, "codex": reviewer},
            login_checker=logins,
        )
        engine._wait_step_seconds = 0.01

        wt_dir = tmp_path / "wt" / "p1"
        wt_dir.mkdir(parents=True, exist_ok=True)
        (wt_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
        vcs.diffs[str(wt_dir)] = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 0\n+x = 1\n"
        vcs.changed_files[str(wt_dir)] = ["app.py"]

        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phases = [
            PhaseDefinition(
                id="p1",
                title="Phase One",
                branch="feat/p1",
                auto_merge=True,
                require_codex_review=True,
            )
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, phases)

        assert len(coder.calls) == 1  # no review-fix AI dispatched
        assert len(reviewer.calls) == 1
        assert len(rows) == 1
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == STOP_FLAG_REASON
        assert rows[0].get("stop_flag") is True


@pytest.mark.asyncio
async def test_stop_flag_during_flaky_rerun_prevents_ci_fixer_and_reviewer(tmp_path: Path) -> None:
    """Creating STOP.flag during the flaky-test re-run stops before CI fixer or reviewer."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME

        coder = FakeRunner(name="agy", on_call=lambda *_: vcs.add_pr("feat/p1", number=105))
        reviewer = FakeRunner(name="codex")

        watch_calls = 0

        def watch_flaky_then_flag(repo: str, pr_number: int, worktree_dir: Path, **kwargs):
            nonlocal watch_calls
            watch_calls += 1
            if watch_calls == 1:
                return False, "CI failed"
            flag_path.write_text("stop\n", encoding="utf-8")
            return False, "CI failed again"

        vcs.watch_pr_checks = watch_flaky_then_flag  # type: ignore[method-assign]
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": coder, "codex": reviewer},
            login_checker=logins,
        )
        engine._wait_step_seconds = 0.01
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

        assert watch_calls == 2
        assert len(coder.calls) == 1  # no CI fixer dispatched
        assert len(reviewer.calls) == 0
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == STOP_FLAG_REASON
        assert rows[0].get("stop_flag") is True


@pytest.mark.asyncio
async def test_stop_flag_during_cooldown_wait_parks_for_stop_flag(tmp_path: Path) -> None:
    """Creating STOP.flag during a cooldown wait parks with STOP_FLAG_REASON and emits run.stopped."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME
        runner = FakeRunner(name="agy")
        engine = _engine(store, vcs, runner)

        # Put agy in cooldown so the phase enters _wait_interruptible.
        engine.quota.record_quota_error("agy", "", "rate limit", cooldown_seconds=60)

        orig_wait = engine._wait_interruptible

        async def wait_and_drop_flag(seconds: float) -> bool:
            flag_path.write_text("stop\n", encoding="utf-8")
            return await orig_wait(seconds)

        engine._wait_interruptible = wait_and_drop_flag  # type: ignore[method-assign]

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

        assert len(runner.calls) == 0
        assert len(rows) == 1
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == STOP_FLAG_REASON
        assert rows[0].get("stop_flag") is True
        parked = store.get_parked("p1")
        assert parked is not None
        assert parked["reason"] == STOP_FLAG_REASON

        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "run.stopped" in kinds
        assert "run.finished" not in kinds


@pytest.mark.asyncio
async def test_stop_flag_does_not_mask_real_ci_block_reason(tmp_path: Path) -> None:
    """A real CI failure with block_reason records BLOCKED and its real reason even if STOP.flag exists."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        flag_path = tmp_path / STOP_FLAG_FILENAME
        runner = FakeRunner(name="agy", on_call=lambda *_: vcs.add_pr("feat/p1", number=106))
        engine = _engine(store, vcs, runner)

        async def fake_watch_and_fix(**_kwargs) -> CiWatchResult:
            # Flag appears, but watch_and_fix returned a real block_reason outcome.
            flag_path.write_text("stop\n", encoding="utf-8")
            return CiWatchResult(
                passed=False,
                rounds_used=1,
                detail="Unresolved [P1] findings remain after review-fix.",
                last_engine="agy",
                checked_sha="sha_head_1",
                block_reason="unresolved_p1_findings",
                next_step="Fix the P1 findings and re-run",
            )

        engine.ci_pipeline.watch_and_heal = fake_watch_and_fix  # type: ignore[method-assign]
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

        assert len(rows) == 1
        assert rows[0]["status"] == "PARKED"
        assert rows[0]["detail"] == "Unresolved [P1] findings remain after review-fix."
        assert not rows[0].get("stop_flag")

        tasks = store.list_tasks(project_id="proj-1")
        assert len(tasks) == 1
        assert tasks[0]["status"] == "BLOCKED"
        assert tasks[0]["block_reason"] == "unresolved_p1_findings"
        assert tasks[0]["next_step"] == "Fix the P1 findings and re-run"

        parked = store.get_parked("p1")
        assert parked is not None
        assert parked["reason"] == "Unresolved [P1] findings remain after review-fix."


def test_stop_flag_refuses_automatic_recovery_and_clears_restart_active(tmp_path: Path) -> None:
    """Automatic recovery refused by STOP.flag clears restart.active so removing the flag won't auto-resume."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="pending")
        store.set_setting("restart.active", json.dumps({"projectId": "proj-1", "planId": "plan-1"}))

        flag_path = tmp_path / STOP_FLAG_FILENAME
        flag_path.write_text("stop\n", encoding="utf-8")

        events = EventBus(store)
        engine = _engine(store, FakeGitGh(), FakeRunner(name="agy"))
        bridge = BridgeAPI(store=store, events=events, registry=ModuleRegistry(), engine=engine)

        bridge.recover_interrupted_run()

        assert store.get_setting("restart.active", "") == ""
        assert bridge._run_thread is None

        # Removing STOP.flag and calling recover_interrupted_run again must not start anything.
        flag_path.unlink()
        bridge.recover_interrupted_run()
        assert bridge._run_thread is None


def test_stop_flag_exits_supervisor_and_clears_restart_active_when_blocked(tmp_path: Path) -> None:
    """Run supervisor exits and clears restart.active on STOP.flag even if a task is BLOCKED for transient reasons."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="pending")
        store.create_task_with_contract(
            task_id="task-1",
            phase_id="p1",
            plan_id="plan-1",
            title="Phase One",
            branch="feat/p1",
        )
        store._conn.execute("UPDATE tasks SET status = 'BLOCKED' WHERE id = ?", ("task-1",))
        store._conn.commit()
        store.update_task_fields("task-1", block_reason="daily_ci_guard")

        flag_path = tmp_path / STOP_FLAG_FILENAME
        events = EventBus(store)
        engine = _engine(store, FakeGitGh(), FakeRunner(name="agy"))

        execute_calls = 0

        async def fake_execute_plan(*_args, **_kwargs):
            nonlocal execute_calls
            execute_calls += 1
            flag_path.write_text("stop\n", encoding="utf-8")
            return [{"phase_id": "p1", "status": "PARKED", "detail": STOP_FLAG_REASON, "stop_flag": True}]

        engine.execute_plan = fake_execute_plan  # type: ignore[method-assign]
        bridge = BridgeAPI(store=store, events=events, registry=ModuleRegistry(), engine=engine)

        res = bridge.call("engine.start", {"projectId": "proj-1", "planId": "plan-1"})
        assert res["ok"] is True
        assert bridge._run_thread is not None
        bridge._run_thread.join(timeout=5)
        assert not bridge._run_thread.is_alive()
        assert execute_calls == 1
        assert store.get_setting("restart.active", "") == ""


@pytest.mark.asyncio
async def test_stop_flag_during_review_fix_failover_stops_without_dispatching_next_engine(tmp_path: Path) -> None:
    """STOP.flag appearing during a failing review fixer stops failover before dispatching another engine."""
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.scheduler import Scheduler

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.upsert_engine("agy", "agy", "", enabled=1)
        store.upsert_engine("gemini", "gemini", "", enabled=1)

        stopped = False

        def fail_and_set_flag(*_args) -> None:
            nonlocal stopped
            stopped = True

        agy = FakeRunner(name="agy", responses=[RunnerResult(rc=1, stdout="", stderr="fixer failed")], on_call=fail_and_set_flag)
        gemini = FakeRunner(name="gemini", responses=[RunnerResult(rc=0, stdout="ok", stderr="")])

        events = EventBus(store)
        quota = QuotaLedger(store)
        runners = {"agy": agy, "gemini": gemini}
        scheduler = Scheduler(store, quota, runners=runners)
        vcs = FakeGitGh()
        ci = CiPipelineManager(vcs=vcs, store=store, scheduler=scheduler, runners=runners, event_bus=events)

        wt_dir = tmp_path / "wt"
        wt_dir.mkdir(parents=True, exist_ok=True)
        contributing: list[str] = ["codex"]
        providers: set[str] = {"openai"}

        ok, final_engine, err, block = await ci._run_review_fix_with_failover(
            phase_id="p1",
            branch="feat/p1",
            round_num=0,
            worktree_dir=wt_dir,
            fix_review_prompt="Fix [P1] issue",
            active_engine="agy",
            task_id_val=None,
            risk_class="business_logic",
            allowed_runner_ids={"agy", "gemini"},
            contributing_engines=contributing,
            all_contributing_providers=providers,
            before_push=None,
            record_ledger=False,
            should_stop=lambda: stopped,
        )

        assert ok is False
        assert final_engine == "agy"
        assert err == "stopped by STOP.flag"
        assert block == "stop_flag"
        assert len(agy.calls) == 1
        assert len(gemini.calls) == 0


@pytest.mark.asyncio
async def test_stop_flag_during_look_reviewer_failover_stops_without_next_reviewer(tmp_path: Path) -> None:
    """STOP.flag appearing during a failing look reviewer stops failover before starting another reviewer."""
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.ci_recovery import FailureClass
    from nightshift.engine.scheduler import Scheduler
    from nightshift.engine.ui_evidence import EvidenceOutcome

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.upsert_engine("agy", "agy", "", enabled=1)
        store.upsert_engine("codex", "codex", "", enabled=1)
        store.upsert_engine("gemini", "gemini", "", enabled=1)

        stopped = False

        def fail_and_set_flag(*_args) -> None:
            nonlocal stopped
            stopped = True

        codex = FakeRunner(name="codex", responses=[RunnerResult(rc=1, stdout="", stderr="timeout")], on_call=fail_and_set_flag)
        gemini = FakeRunner(name="gemini", responses=[RunnerResult(rc=0, stdout='{"approved": true}', stderr="")])

        events = EventBus(store)
        quota = QuotaLedger(store)
        runners = {"agy": FakeRunner(name="agy"), "codex": codex, "gemini": gemini}
        scheduler = Scheduler(store, quota, runners=runners)
        vcs = FakeGitGh()
        ci = CiPipelineManager(vcs=vcs, store=store, scheduler=scheduler, runners=runners, event_bus=events)

        wt_dir = tmp_path / "wt"
        wt_dir.mkdir(parents=True, exist_ok=True)
        captured_verdict = None

        async def fake_recover_ui_evidence(**kwargs):
            nonlocal captured_verdict
            look_reviewer = kwargs["look_reviewer"]
            captured_verdict = await look_reviewer(wt_dir, "HomeScreen")
            return EvidenceOutcome("park", captured_verdict.error or "stopped", block_reason="look_review_failed")

        with patch("nightshift.engine.ci.recover_ui_evidence", side_effect=fake_recover_ui_evidence):
            outcome = await ci.recover_evidence(
                repo="o/r",
                local_repo=tmp_path,
                worktree_dir=wt_dir,
                pr_number=10,
                phase_id="p1",
                phase_title="Phase One",
                branch="feat/p1",
                head="abc1234",
                task_id=None,
                failure=FailureClass(kind="evidence_only", evidence=[]),
                active_engine="agy",
                contributing_providers={"google"},
                risk_class="business_logic",
                should_stop=lambda: stopped,
            )

        assert outcome.kind == "park"
        assert captured_verdict is not None
        assert captured_verdict.approved is False
        assert captured_verdict.error == "stopped by STOP.flag"
        assert len(codex.calls) == 1
        assert len(gemini.calls) == 0


@pytest.mark.asyncio
async def test_stop_flag_during_transient_park_retry_emits_run_stopped_and_inconclusive(tmp_path: Path) -> None:
    """_retry_transient_parks handles row['stop_flag'] with INCONCLUSIVE recovery and run.stopped (no run.finished)."""
    from nightshift.engine.state_machine import TRANSIENT_PARK_PREFIXES

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="pending")

        vcs = FakeGitGh()
        events = EventBus(store)
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(store, events, quota, vcs=vcs, runners={"agy": FakeRunner(name="agy")}, login_checker=logins)
        engine._wait_step_seconds = 0.01
        engine._park_retry_delays = (0.01,)

        exec_calls = 0
        transient_reason = f"{TRANSIENT_PARK_PREFIXES[0]} temporary hiccup"

        async def fake_execute_phase(_project, phase, _plan_id, _base_branch, **_kwargs):
            nonlocal exec_calls
            exec_calls += 1
            if exec_calls == 1:
                engine._park_phase(project.id, phase, reason=transient_reason, next_step="Retry")
                return {"phase_id": phase.id, "status": "PARKED", "detail": transient_reason}
            return {"phase_id": phase.id, "status": "PARKED", "detail": STOP_FLAG_REASON, "stop_flag": True}

        engine._execute_phase = fake_execute_phase  # type: ignore[method-assign]
        keep_blocked_calls: list[str] = []
        engine._keep_retried_task_blocked = lambda phase: keep_blocked_calls.append(phase.id)  # type: ignore[method-assign]

        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phases = [PhaseDefinition(id="p1", title="Phase One", branch="feat/p1", auto_merge=True)]

        await engine.execute_plan(project, phases, plan_id="plan-1")

        assert exec_calls == 2
        emitted = [e["kind"] for e in store.list_events(limit=50)]
        assert "run.stopped" in emitted
        assert "run.finished" not in emitted
        assert keep_blocked_calls == []
        attempts = store._conn.execute("SELECT status FROM recovery_attempts WHERE phase_id = ?", ("p1",)).fetchall()
        assert attempts
        assert attempts[0]["status"] == "INCONCLUSIVE"


@pytest.mark.asyncio
async def test_stop_flag_during_triage_stage_stops_without_trying_next_candidate(tmp_path: Path) -> None:
    """run_triage_stage stops before trying the next small_job_ladder candidate once STOP.flag appears."""
    from nightshift.engine.pipeline_triage import run_triage_stage
    from nightshift.engine.router import Router

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.upsert_engine("qwen", "qwen", "", enabled=1)
        store.upsert_engine("deepseek", "deepseek", "", enabled=1)
        store.set_setting("pipeline.small_job_ladder", json.dumps(["qwen", "deepseek"]))

        stopped = False

        def fail_and_set_flag(*_args) -> None:
            nonlocal stopped
            stopped = True

        qwen = FakeRunner(name="qwen", responses=[RunnerResult(rc=1, stdout="bad output", stderr="")], on_call=fail_and_set_flag)
        deepseek = FakeRunner(name="deepseek", responses=[RunnerResult(rc=0, stdout="ROOT_CAUSE: x\nFILE_LINE: a.py:1\nSUGGESTED_FIX: y", stderr="")])
        runners = {"qwen": qwen, "deepseek": deepseek}
        router = Router(store, QuotaLedger(store), runners=runners)

        summary = await run_triage_stage(
            failing_log="AssertionError: boom at a.py:1",
            workdir=tmp_path,
            runners=runners,
            store=store,
            router=router,
            should_stop=lambda: stopped,
        )

        assert len(qwen.calls) == 1
        assert len(deepseek.calls) == 0
        assert summary.engine_id == "fallback"


@pytest.mark.asyncio
async def test_stop_flag_during_ci_triage_skips_merge_main_and_fixer(tmp_path: Path) -> None:
    """STOP.flag created during run_triage_stage stops before merge_main_into_branch and fixer dispatch."""
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.verify import RiskAssessment
    from nightshift.engine.scheduler import Scheduler

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="pending")
        store.upsert_engine("qwen", "qwen", "", enabled=1)
        store.upsert_engine("agy", "agy", "", enabled=1)
        store.set_setting("pipeline.small_job_ladder", json.dumps(["qwen"]))

        contract = {
            "id": "c1",
            "task_id": "",
            "budget": {"max_tokens": 120000, "max_usd_est": 0.5, "max_attempts": 3, "max_ci_fix_rounds": 3},
        }

        stopped = False

        def set_flag_on_triage(*_args) -> None:
            nonlocal stopped
            stopped = True

        qwen = FakeRunner(name="qwen", responses=[RunnerResult(rc=0, stdout="ROOT_CAUSE: x\nFILE_LINE: a.py:1\nSUGGESTED_FIX: y", stderr="")], on_call=set_flag_on_triage)
        agy = FakeRunner(name="agy")
        runners = {"qwen": qwen, "agy": agy}

        vcs = FakeGitGh()
        vcs.merge_conflict = True
        vcs.add_pr("feat/p1", number=10, head_sha="sha-1")
        vcs.ci_results[10] = [False, False, False]
        vcs.local_head_sha = lambda _d: "sha-1"  # type: ignore[method-assign]

        scheduler = Scheduler(store, QuotaLedger(store), runners=runners)
        scheduler.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
        ci_mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=scheduler, runners=runners, event_bus=EventBus(store))

        wt_dir = tmp_path / "wt"
        wt_dir.mkdir()
        res = await ci_mgr.watch_and_heal(
            repo="o/r",
            local_repo=tmp_path,
            worktree_dir=wt_dir,
            phase_id="p1",
            phase_title="Phase One",
            branch="feat/p1",
            pr_number=10,
            initial_engine="agy",
            risk=RiskAssessment(level="low", reasons=[]),
            max_retries=2,
            task_contract=contract,
            require_independent_reviewer=False,
            should_stop=lambda: stopped,
        )

        assert res.passed is False
        assert res.stopped_by_flag is True
        assert len(qwen.calls) == 1
        assert not any("fix the CI failure" in c["prompt"] for c in agy.calls)
        assert vcs.main_merges == []
        assert vcs.aborted_merges == []


@pytest.mark.asyncio
async def test_stop_flag_during_conflicted_merge_main_aborts_merge(tmp_path: Path) -> None:
    """If STOP.flag appears during a conflicted merge_main_into_branch, watch_and_heal aborts the merge."""
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.verify import RiskAssessment
    from nightshift.engine.scheduler import Scheduler

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.upsert_engine("agy", "agy", "", enabled=1)
        agy = FakeRunner(name="agy")
        runners = {"agy": agy}

        stopped = False
        vcs = FakeGitGh()
        vcs.merge_conflict = True
        vcs.add_pr("feat/p1", number=10, head_sha="sha-1")
        vcs.ci_results[10] = [False, False, False]
        vcs.local_head_sha = lambda _d: "sha-1"  # type: ignore[method-assign]

        orig_merge = vcs.merge_main_into_branch

        def conflict_and_drop_flag(worktree_dir: Path) -> tuple[bool, str]:
            nonlocal stopped
            stopped = True
            return orig_merge(worktree_dir)

        vcs.merge_main_into_branch = conflict_and_drop_flag  # type: ignore[method-assign]

        scheduler = Scheduler(store, QuotaLedger(store), runners=runners)
        scheduler.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
        ci_mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=scheduler, runners=runners, event_bus=EventBus(store))

        wt_dir = tmp_path / "wt"
        wt_dir.mkdir()
        res = await ci_mgr.watch_and_heal(
            repo="o/r",
            local_repo=tmp_path,
            worktree_dir=wt_dir,
            phase_id="p1",
            phase_title="Phase One",
            branch="feat/p1",
            pr_number=10,
            initial_engine="agy",
            risk=RiskAssessment(level="low", reasons=[]),
            max_retries=2,
            require_independent_reviewer=False,
            should_stop=lambda: stopped,
        )

        assert res.passed is False
        assert res.stopped_by_flag is True
        assert len(agy.calls) == 0
        assert len(vcs.aborted_merges) == 1


@pytest.mark.asyncio
async def test_stop_flag_after_prepare_worktree_skips_refresh_and_conflict_fixer(tmp_path: Path) -> None:
    """STOP.flag created during prepare_worktree prevents _refresh_branch_from_main and conflict-fixer dispatch."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="pending")

        flag_path = tmp_path / STOP_FLAG_FILENAME
        vcs = FakeGitGh()
        vcs.merge_conflict = True
        orig_prepare = vcs.prepare_worktree

        def prepare_and_drop_flag(*args, **kwargs):
            orig_prepare(*args, **kwargs)
            flag_path.write_text("stop\n", encoding="utf-8")

        vcs.prepare_worktree = prepare_and_drop_flag  # type: ignore[method-assign]

        runner = FakeRunner(name="agy")
        engine = _engine(store, vcs, runner)
        engine._refresh_from_main.add("p1")

        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phase = PhaseDefinition(id="p1", title="Phase One", branch="feat/p1", auto_merge=True)

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            row = await engine._execute_phase(project, phase, "plan-1", "main")

        assert row["status"] == "PARKED"
        assert row["stop_flag"] is True
        assert row["detail"] == STOP_FLAG_REASON
        assert "p1" not in engine._refresh_from_main
        assert runner.calls == []
        assert vcs.main_merges == []
        assert vcs.aborted_merges == []


@pytest.mark.asyncio
async def test_stop_flag_during_refresh_conflict_skips_conflict_fixer(tmp_path: Path) -> None:
    """STOP.flag created when refresh merge conflicts prevents _resolve_main_conflict from dispatching a fixer."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="pending")

        flag_path = tmp_path / STOP_FLAG_FILENAME
        vcs = FakeGitGh()
        vcs.merge_conflict = True
        orig_merge = vcs.merge_main_into_branch

        def conflict_and_drop_flag(worktree_dir: Path) -> tuple[bool, str]:
            flag_path.write_text("stop\n", encoding="utf-8")
            return orig_merge(worktree_dir)

        vcs.merge_main_into_branch = conflict_and_drop_flag  # type: ignore[method-assign]

        runner = FakeRunner(name="agy")
        engine = _engine(store, vcs, runner)
        engine._refresh_from_main.add("p1")

        project = ProjectConfig(
            id="proj-1",
            name="Test Project",
            repo="o/r",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["ci"],
        )
        phase = PhaseDefinition(id="p1", title="Phase One", branch="feat/p1", auto_merge=True)

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            row = await engine._execute_phase(project, phase, "plan-1", "main")

        assert row["status"] == "PARKED"
        assert row["stop_flag"] is True
        assert row["detail"] == STOP_FLAG_REASON
        assert len(vcs.aborted_merges) == 1
        assert runner.calls == []


@pytest.mark.asyncio
async def test_stop_flag_on_already_merged_delivery_emits_run_stopped_not_finished(tmp_path: Path) -> None:
    """When _finish_merged_delivery stops on STOP.flag, the run emits run.stopped rather than run.finished."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Main Plan")
        store.upsert_phase("p1", "plan-1", "Phase One", "feat/p1", prompt="do it", status="merged", pr_number=11)

        vcs = FakeGitGh()
        vcs.merged_prs["feat/p1"] = {"number": 11, "headRefName": "feat/p1", "mergeCommit": {"oid": "sha-merge-11"}}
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
        phase = PhaseDefinition(id="p1", title="Phase One", branch="feat/p1", auto_merge=True, release_after_merge=True)

        def fake_finish_merged_delivery(proj, ph, merged_pr, runner_name):
            (tmp_path / STOP_FLAG_FILENAME).write_text("stop\n", encoding="utf-8")
            return engine._park_for_stop_flag(proj, ph, runner_name)

        with patch.object(engine, "_finish_merged_delivery", side_effect=fake_finish_merged_delivery):
            rows = await engine.execute_plan(project, [phase], plan_id="plan-1")

        assert len(rows) == 1
        assert rows[0]["stop_flag"] is True
        event_kinds = [e["kind"] for e in store.list_events(limit=50)]
        assert "run.stopped" in event_kinds
        assert "run.finished" not in event_kinds
        assert runner.calls == []


def test_stop_flag_refuses_council_run_and_logs_flag_check_errors(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """council.run refuses when STOP.flag is present, and bridge flag-check errors log and fail closed."""
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))

        flag_path = tmp_path / STOP_FLAG_FILENAME
        flag_path.write_text("stop\n", encoding="utf-8")

        events = EventBus(store)
        registry = ModuleRegistry()
        engine = EngineStateMachine(store, events, QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner()})
        bridge = BridgeAPI(store=store, events=events, registry=registry, engine=engine)

        council_res = bridge.call("council.run", {"projectId": "proj-1", "goal": "Build something"})
        assert council_res["ok"] is False
        assert council_res["error"] == (
            "STOP.flag is in the Night-Shift data folder. Remove STOP.flag before starting or resuming a run."
        )

        flag_path.unlink()
        with patch.object(engine, "is_stop_flag_present", side_effect=RuntimeError("unreadable flag")):
            with caplog.at_level("WARNING"):
                assert bridge._stop_flag_present() is True
                blocked_res = bridge.call("council.run", {"projectId": "proj-1", "goal": "Build something"})

        assert blocked_res["ok"] is False
        assert "STOP.flag" in blocked_res["error"]
        assert "Failed to check STOP.flag via engine" in caplog.text


def test_stop_flag_during_council_draft_stops_before_critique_and_final(tmp_path: Path) -> None:
    """Creating STOP.flag during the draft call halts council.run before critique or final AI calls start."""
    from nightshift.engine.council import PlanningCouncil
    from nightshift.engine.router import Router, seed_default_engines

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        seed_default_engines(store)
        store.create_project("proj-1", "Test Project", "o/r", str(tmp_path), output_dir=str(tmp_path / "out"))

        flag_path = tmp_path / STOP_FLAG_FILENAME
        dispatched: list[str] = []
        draft_json = json.dumps(
            {
                "title": "Plan",
                "phases": [
                    {"id": "p1", "title": "P1", "branch": "feat/p1", "prompt": "Do P1", "depends_on": []},
                ],
            }
        )

        class FakeCouncilRunner:
            def __init__(self, runner_name: str) -> None:
                self.name = runner_name

            async def run(self, prompt: str, workdir: Path, model: str = "") -> RunnerResult:
                dispatched.append(self.name)
                if len(dispatched) == 1:
                    flag_path.write_text("stop\n", encoding="utf-8")
                    return RunnerResult(rc=0, stdout=draft_json, stderr="")
                pytest.fail(f"Unexpected runner call after STOP.flag was created: {self.name}")

        events = EventBus(store)
        registry = ModuleRegistry()
        engine = EngineStateMachine(store, events, QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner()})
        bridge = BridgeAPI(store=store, events=events, registry=registry, engine=engine)

        with (
            patch.object(Router, "is_engine_installed", return_value=True),
            patch.object(
                PlanningCouncil,
                "_default_runner_factory",
                side_effect=lambda runner_name, _eng_id: FakeCouncilRunner(runner_name),
            ),
        ):
            res = bridge.call("council.run", {"projectId": "proj-1", "goal": "Build something"})

        assert res["ok"] is False
        assert "STOP.flag" in res["error"]
        assert len(dispatched) == 1


@pytest.mark.asyncio
async def test_stop_flag_during_council_draft_blocks_invalid_json_retry(tmp_path: Path) -> None:
    """Creating STOP.flag during a malformed draft response stops before the invalid-JSON retry."""
    from nightshift.engine.council import CouncilStoppedError, PlanningCouncil
    from nightshift.engine.router import Router, seed_default_engines

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        seed_default_engines(store)
        quota = QuotaLedger(store)
        router = Router(store, quota)
        flag_path = tmp_path / STOP_FLAG_FILENAME
        calls = 0

        class MalformedDraftRunner:
            name = "gemini"

            async def run(self, prompt: str, workdir: Path, model: str = "") -> RunnerResult:
                nonlocal calls
                calls += 1
                flag_path.write_text("stop\n", encoding="utf-8")
                return RunnerResult(rc=0, stdout="not valid json", stderr="")

        council = PlanningCouncil(
            store,
            router,
            runner_factory=lambda _runner_name, _eng_id: MalformedDraftRunner(),
            should_stop=flag_path.exists,
        )

        with patch.object(router, "is_engine_installed", return_value=True):
            with pytest.raises(CouncilStoppedError, match="STOP\\.flag"):
                await council.run_council("Build something", tmp_path)

        assert calls == 1


