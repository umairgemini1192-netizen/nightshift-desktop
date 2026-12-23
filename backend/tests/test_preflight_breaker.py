"""A dropped connection at pre-flight parks a phase but never counts toward the circuit breaker."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig, is_transient_preflight_message
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store


@pytest.fixture(autouse=True)
def isolate_host_preflight() -> Iterator[None]:
    with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage",
        return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3),
    ):
        yield


def _ok_login_runner(cmd: list[str], timeout: int) -> tuple[int, str, str, bool]:
    return 0, "Logged in", "", False


def _engine(store: Store) -> EngineStateMachine:
    quota = QuotaLedger(store)
    logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
    engine = EngineStateMachine(store, EventBus(store), quota, vcs=FakeGitGh(), runners={"agy": FakeRunner(name="agy")}, login_checker=logins)
    engine._wait_step_seconds = 0.01
    engine._network_backoff_seconds = 0.01
    engine._park_retry_delays = ()
    return engine


def test_which_messages_are_transient() -> None:
    assert is_transient_preflight_message("Git pre-flight failed: Unknown (network)")
    assert is_transient_preflight_message("network unreachable")
    assert not is_transient_preflight_message("Low disk space: 1.0 GB free (< 5 GB required)")
    assert not is_transient_preflight_message("")


async def _run_three(tmp_path: Path, message: str) -> EngineStateMachine:
    store = Store(tmp_path / "pf.db")
    store.migrate()
    engine = _engine(store)
    engine.pre_flight_checks = lambda project: (False, message)  # type: ignore[method-assign]
    project = ProjectConfig(id="p-pf", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
    phases = [PhaseDefinition(id=f"pf{i}", title=f"Phase {i}", branch=f"feat/pf{i}") for i in range(3)]
    with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
        await engine.execute_plan(project, phases)
    return engine


@pytest.mark.asyncio
async def test_network_drops_do_not_trip_the_breaker(tmp_path: Path) -> None:
    engine = await _run_three(tmp_path, "Git pre-flight failed: Unknown (network)")
    assert engine.scheduler.circuit_breaker.is_tripped is False
    assert engine.scheduler.circuit_breaker.consecutive_parked_count == 0
    for i in range(3):  # every phase was still parked, nothing was lost
        assert engine.store.get_parked(f"pf{i}") is not None
    engine.store.close()


@pytest.mark.asyncio
async def test_other_preflight_failures_still_trip_the_breaker(tmp_path: Path) -> None:
    engine = await _run_three(tmp_path, "Low disk space: 1.0 GB free (< 5 GB required)")
    assert engine.scheduler.circuit_breaker.is_tripped is True
    engine.store.close()
