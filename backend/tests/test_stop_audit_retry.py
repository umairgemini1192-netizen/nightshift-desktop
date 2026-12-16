"""Stop audit M1: a phase parked by a temporary problem is tried again later in the same run."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store


@pytest.fixture(autouse=True)
def isolate_host_preflight() -> Iterator[None]:
    """Use the fake command runner regardless of installed tools or disk space (as the e2e tests do)."""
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
async def test_worktree_hiccup_is_retried_in_the_same_run(tmp_path: Path) -> None:
    with Store(tmp_path / "retry.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy", on_call=lambda *a: vcs.add_pr("feat/retry", number=21))
        engine = _engine(store, vcs, runner)
        engine._park_retry_delays = (0.02, 0.02, 0.02)
        real_prepare = vcs.prepare_worktree
        calls = {"n": 0}

        def flaky_prepare(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk briefly busy")
            return real_prepare(*args, **kwargs)

        vcs.prepare_worktree = flaky_prepare  # type: ignore[method-assign]
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(project, [PhaseDefinition(id="pr1", title="Retry phase", branch="feat/retry")])

        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "park.retry_scheduled" in kinds
        assert "phase.retrying" in kinds
        assert calls["n"] >= 2, "the worktree was prepared again on the retry"
        assert runner.calls, "the retried phase went on to code"


@pytest.mark.asyncio
async def test_retry_stops_after_the_last_try(tmp_path: Path) -> None:
    with Store(tmp_path / "giveup.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy")
        engine = _engine(store, vcs, runner)
        engine._park_retry_delays = (0.01, 0.01, 0.01)

        def broken_prepare(*args, **kwargs):
            raise OSError("disk full")

        vcs.prepare_worktree = broken_prepare  # type: ignore[method-assign]
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(project, [PhaseDefinition(id="pr2", title="Broken phase", branch="feat/broken")])

        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert kinds.count("phase.retrying") == 3
        assert "run.finished" in kinds
        assert str((store.get_parked("pr2") or {}).get("reason") or "").startswith("Worktree creation failed")


def test_safety_stops_are_never_retried(tmp_path: Path) -> None:
    with Store(tmp_path / "safety.db") as store:
        store.migrate()
        engine = _engine(store, FakeGitGh(), FakeRunner(name="agy"))
        phase = PhaseDefinition(id="ps", title="Safety phase", branch="feat/safety")
        cases = {
            "Diff guard failed: files outside the allowed list": False,
            "Exhausted implementer attempts without valid delivery": False,
            "Runaway protection: max AI invocations per run reached": False,
            "Pre-flight failed: network unreachable": True,
            "Merge failed: GitHub returned 502": True,
        }
        for reason, expected in cases.items():
            store.get_parked = lambda _pid, r=reason: {"reason": r}  # type: ignore[method-assign]
            assert engine._is_transient_park(phase) is expected, reason


@pytest.mark.asyncio
async def test_main_moved_retry_updates_the_branch_first(tmp_path: Path) -> None:
    with Store(tmp_path / "refresh.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        vcs.add_pr("feat/moved", number=31)
        fixer = FakeRunner(name="agy")
        engine = _engine(store, vcs, fixer)
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        phase = PhaseDefinition(id="pm", title="Moved phase", branch="feat/moved")
        store.get_parked = lambda _pid: {"reason": "Merge failed: base branch was modified"}  # type: ignore[method-assign]
        assert engine._needs_main_refresh(phase) is True

        await engine._refresh_branch_from_main(project, phase, tmp_path)
        assert vcs.main_merges == [str(tmp_path)]
        assert vcs.checkpoints and vcs.checkpoints[-1]["branch"] == "feat/moved"
        assert not fixer.calls

        recorded: list[tuple[str, str]] = []
        store.get_task_by_branch = lambda _b: {"id": "task-pm", "risk_class": "business_logic"}  # type: ignore[method-assign]
        store.record_task_contributing_provider = lambda tid, prov: recorded.append((tid, prov)) or {}  # type: ignore[method-assign]
        vcs.merge_conflict = True
        before = len(vcs.checkpoints)
        await engine._refresh_branch_from_main(project, phase, tmp_path)
        assert vcs.aborted_merges == [str(tmp_path)], "a conflicted merge is undone"
        assert len(fixer.calls) == 1, "an AI gets an explicit round to resolve the conflict"
        assert len(vcs.checkpoints) == before + 1, "the fixer's resolution is pushed, even if it only committed locally"
        assert recorded == [("task-pm", "google")], "the fixer is recorded as a contributor before it runs"
        assert engine.scheduler.total_invocations_count == 1, "the conflict fix counts against the run's AI call limit"

        vcs.unresolved_merge = True
        before = len(vcs.checkpoints)
        await engine._refresh_branch_from_main(project, phase, tmp_path)
        assert len(fixer.calls) == 2
        assert len(vcs.checkpoints) == before, "an unfinished resolution is undone, never pushed"
        vcs.unresolved_merge = False

        engine.scheduler.max_run_invocations = engine.scheduler.total_invocations_count
        await engine._refresh_branch_from_main(project, phase, tmp_path)
        assert len(fixer.calls) == 2, "no conflict fix once the run's AI call limit is reached"
        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "branch.refreshed" in kinds and "branch.refresh_conflict" in kinds and "branch.conflict_fix" in kinds

        store.get_parked = lambda _pid: {"reason": "Diff guard failed"}  # type: ignore[method-assign]
        assert engine._needs_main_refresh(phase) is False


def test_a_retried_park_keeps_its_task_blocked(tmp_path: Path) -> None:
    with Store(tmp_path / "blocked.db") as store:
        store.migrate()
        store.create_project("proj", "P", "o/r", str(tmp_path))
        store.create_plan("plan-pk", "proj", "Plan")
        store.upsert_phase("pk", "plan-pk", "Kept phase", "feat/kept")
        store.create_task_with_contract(
            task_id="task-pk", phase_id="pk", plan_id="plan-pk", title="Kept phase", branch="feat/kept"
        )
        engine = _engine(store, FakeGitGh(), FakeRunner(name="agy"))
        tok = engine.task_orchestrator.acquire_lease("task-pk")
        engine.task_orchestrator.transition(
            "task-pk", "RUNNING", idempotency_key="pk-run", reason="start", lease_token=tok
        )
        engine.task_orchestrator.transition(
            "task-pk",
            "VERIFYING",
            idempotency_key="pk-verify",
            reason="verify",
            updates={"block_reason": "ci_results_unreadable"},
            lease_token=tok,
        )
        engine.task_orchestrator.release_lease("task-pk", tok)
        phase = PhaseDefinition(id="pk", title="Kept phase", branch="feat/kept")
        engine._keep_retried_task_blocked(phase)
        updated = store.get_task("task-pk")
        assert updated is not None
        assert updated["status"] == "BLOCKED"
        assert updated["blocked_from_status"] == "VERIFYING"
        assert updated["block_reason"] == "ci_results_unreadable"


@pytest.mark.asyncio
async def test_a_phase_retired_during_the_wait_is_not_retried(tmp_path: Path) -> None:
    with Store(tmp_path / "retired.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy")
        engine = _engine(store, vcs, runner)
        engine._park_retry_delays = (0.01,)
        calls = {"n": 0}

        def broken_prepare(*args, **kwargs):
            calls["n"] += 1
            raise OSError("disk briefly busy")

        vcs.prepare_worktree = broken_prepare  # type: ignore[method-assign]
        real_wait = engine._wait_interruptible

        async def retire_then_wait(seconds: float) -> bool:
            store.retire_phase("pt")
            return await real_wait(seconds)

        engine._wait_interruptible = retire_then_wait  # type: ignore[method-assign]
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(project, [PhaseDefinition(id="pt", title="Retired phase", branch="feat/retired")])
        assert calls["n"] == 1, "a phase retired during the wait gets no further attempt"
        assert "phase.retrying" not in [e["kind"] for e in store.list_events(limit=-1)]


@pytest.mark.asyncio
async def test_pause_during_conflict_fix_never_checkpoints_markers(tmp_path: Path) -> None:
    import asyncio

    with Store(tmp_path / "pause.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        vcs.add_pr("feat/pause", number=41)
        vcs.merge_conflict = True
        engine = _engine(store, vcs, FakeRunner(name="agy"))
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        phase = PhaseDefinition(id="pp", title="Pause phase", branch="feat/pause")

        async def fixer_paused_midway(*args, **kwargs) -> None:
            vcs.unresolved_merge = True  # the fixer started merging main, then Pause was pressed
            engine._pause_requested = True
            raise asyncio.CancelledError

        engine._resolve_main_conflict = fixer_paused_midway  # type: ignore[method-assign]
        store.create_project("p-stop-audit", "P", "o/r", str(tmp_path))
        store.create_plan("plan_default", "p-stop-audit", "Run")
        store.upsert_phase("pp", "plan_default", "Pause phase", "feat/pause")
        engine._refresh_from_main.add("pp")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            row = await engine._execute_phase(project, phase, "plan_default", "main")
        assert row["status"] == "PAUSED"
        assert vcs.aborted_merges, "the unfinished merge is undone before the pause checkpoint"
