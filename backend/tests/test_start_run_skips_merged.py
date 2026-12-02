"""Regression: Start run must not re-attempt merged phases or be blocked by a breaker tripped in an earlier run."""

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
from nightshift.runners import FakeRunner
from nightshift.store import Store


@pytest.fixture(autouse=True)
def _host_isolation() -> Iterator[None]:
    with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage", return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3)
    ):
        yield


def _engine(tmp_path: Path, store: Store, vcs: FakeGitGh, runner: FakeRunner) -> tuple[EngineStateMachine, ProjectConfig]:
    quota = QuotaLedger(store)
    logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=lambda cmd, to: (0, "OK", "", False))
    engine = EngineStateMachine(store, EventBus(store), quota, vcs=vcs, runners={"agy": runner}, login_checker=logins)
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    return engine, ProjectConfig(id="proj", name="Proj", repo="o/r", local_path=tmp_path, output_dir=out)


@pytest.mark.asyncio
async def test_phase_with_merged_stored_pr_is_skipped_even_if_branch_lookup_finds_nothing(tmp_path: Path) -> None:
    with Store(tmp_path / "a.db") as store:
        store.migrate()
        store.create_project("proj", "Proj", "o/r", str(tmp_path))
        store.create_plan("plan_default", "proj", "Plan")
        store.upsert_phase("s5", "plan_default", "S5", "feat/s5-old-name", status="pending", pr_number=55)
        vcs = FakeGitGh()
        vcs.merged_prs["feat/the-branch-that-was-really-used"] = {"number": 55, "url": "u", "mergeCommit": {"oid": "abc"}}
        calls: list[str] = []
        runner = FakeRunner(name="agy", on_call=lambda *a: calls.append("ran"))
        engine, project = _engine(tmp_path, store, vcs, runner)
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, [PhaseDefinition(id="s5", title="S5", branch="feat/s5-old-name", prompt="x")])
        assert calls == []
        assert rows[0]["status"] in ("SKIPPED", "COMPLETED")


@pytest.mark.asyncio
async def test_breaker_tripped_by_an_earlier_run_does_not_block_a_new_run(tmp_path: Path) -> None:
    with Store(tmp_path / "b.db") as store:
        store.migrate()
        store.create_project("proj", "Proj", "o/r", str(tmp_path))
        store.create_plan("plan_default", "proj", "Plan")
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy", on_call=lambda *a: vcs.add_pr("feat/new", number=901))
        engine, project = _engine(tmp_path, store, vcs, runner)
        for _ in range(3):
            engine.scheduler.circuit_breaker.record_phase_result(parked=True)
        assert engine.scheduler.circuit_breaker.is_tripped
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(
                project, [PhaseDefinition(id="new", title="New", branch="feat/new", prompt="x")], reset_breaker=True
            )
        assert [r["phase_id"] for r in rows] == ["new"]


@pytest.mark.asyncio
async def test_automatic_rerun_keeps_a_tripped_breaker(tmp_path: Path) -> None:
    with Store(tmp_path / "c.db") as store:
        store.migrate()
        store.create_project("proj", "Proj", "o/r", str(tmp_path))
        store.create_plan("plan_default", "proj", "Plan")
        vcs = FakeGitGh()
        calls: list[str] = []
        runner = FakeRunner(name="agy", on_call=lambda *a: calls.append("ran"))
        engine, project = _engine(tmp_path, store, vcs, runner)
        for _ in range(3):
            engine.scheduler.circuit_breaker.record_phase_result(parked=True)
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(project, [PhaseDefinition(id="new", title="New", branch="feat/new", prompt="x")])
        assert calls == []
        assert engine.scheduler.circuit_breaker.is_tripped
