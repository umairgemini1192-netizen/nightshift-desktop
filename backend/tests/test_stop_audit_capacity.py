"""Stop audit M2: no free engine because of a cooldown waits and continues; a blocking setting is named."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.router import PipelineRouteDecision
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


def _engine(tmp_path: Path, store: Store, vcs: FakeGitGh, runner: FakeRunner) -> EngineStateMachine:
    quota = QuotaLedger(store)
    logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
    engine = EngineStateMachine(store, EventBus(store), quota, vcs=vcs, runners={"agy": runner}, login_checker=logins)
    engine._wait_step_seconds = 0.05
    return engine


@pytest.mark.asyncio
async def test_cooldown_is_waited_out_instead_of_parking(tmp_path: Path) -> None:
    with Store(tmp_path / "wait.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy", on_call=lambda *a: vcs.add_pr("feat/wait", number=11))
        engine = _engine(tmp_path, store, vcs, runner)
        real_select = engine.scheduler.select_engine
        calls = {"n": 0}

        def flaky_select(*args, **kwargs):
            calls["n"] += 1
            return None if calls["n"] == 1 else real_select(*args, **kwargs)

        engine.scheduler.select_engine = flaky_select  # type: ignore[method-assign]
        soon = datetime.now(timezone.utc) + timedelta(seconds=0.2)
        engine.quota.get_reset_at = lambda runner, model="": soon if runner == "agy" else None  # type: ignore[method-assign]
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"), \
                patch.object(EngineStateMachine, "_wait_interruptible", wraps=engine._wait_interruptible) as waited:
            engine._wait_interruptible = waited  # type: ignore[method-assign]
            await engine.execute_plan(project, [PhaseDefinition(id="pw", title="Wait phase", branch="feat/wait")])

        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "quota.waiting" in kinds
        assert "No eligible engine" not in str((store.get_parked("pw") or {}).get("reason") or "")
        assert runner.calls, "the phase went on to code after the wait"


@pytest.mark.asyncio
async def test_blocking_setting_parks_with_the_exact_reason(tmp_path: Path) -> None:
    with Store(tmp_path / "blocked.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy")
        engine = _engine(tmp_path, store, vcs, runner)

        def blocked_select(*args, **kwargs):
            engine.scheduler.last_route_decision = PipelineRouteDecision(
                blocked=True, reason="No eligible engine for coder/business_logic (agy: blocked by free_only_mode (paid API engine))"
            )
            return None

        engine.scheduler.select_engine = blocked_select  # type: ignore[method-assign]
        # Another engine cooling down must not delay a phase blocked by a setting.
        soon = datetime.now(timezone.utc) + timedelta(minutes=20)
        engine.quota.get_reset_at = lambda runner, model="": soon  # type: ignore[method-assign]
        project = ProjectConfig(id="p-stop-audit", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, [PhaseDefinition(id="pb", title="Blocked phase", branch="feat/blocked")])

        assert rows[0]["status"] == "PARKED"
        reason = (store.get_parked("pb") or {}).get("reason") or ""
        assert "free_only_mode" in reason
        assert "quota.waiting" not in [e["kind"] for e in store.list_events(limit=-1)]


def test_real_scheduler_cooldown_is_recognised_for_the_wait(tmp_path: Path) -> None:
    """The scheduler leaves a cooling engine out before routing; the wait still finds its reset."""
    with Store(tmp_path / "real.db") as store:
        store.migrate()
        engine = _engine(tmp_path, store, FakeGitGh(), FakeRunner(name="agy"))
        for row in store.list_engines():
            engine.quota.record_quota_error(str(row["runner"]), str(row.get("model") or ""), "rate limited", cooldown_seconds=7200)
        engine.quota.record_quota_error("agy", "", "rate limited", cooldown_seconds=7200)
        choice = engine.scheduler.select_engine(
            phase_id="pr", step_kind="implement", role="coder", allowed_engines={"agy"}, enforce_pipeline_safeguards=True,
        )
        assert choice is None
        reset = engine._eligible_cooldown_reset({"agy"})
        assert reset is not None, f"route said: {getattr(engine.scheduler.last_route_decision, 'reason', '')}"
        assert reset > datetime.now(timezone.utc) + timedelta(minutes=100)
