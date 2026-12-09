"""Recovery recording: what the engine tried is stored honestly and never changes what the engine does."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import (
    DiffPathEntry,
    GOVERNANCE_PATH_GLOBS,
    check_contract_path_guards,
    is_governance_path,
)
from nightshift.engine.pipeline_orchestrator import TaskOrchestrator
from nightshift.engine.pipeline_review import classify_task_risk
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.incidents import IncidentLog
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


def _engine(store: Store, vcs: FakeGitGh, runner: FakeRunner) -> EngineStateMachine:
    quota = QuotaLedger(store)
    logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
    engine = EngineStateMachine(store, EventBus(store), quota, vcs=vcs, runners={"agy": runner}, login_checker=logins)
    engine._wait_step_seconds = 0.01
    return engine


def _project(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig(id="p-rec", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")


def _attempts(store: Store, mechanism: str | None = None) -> list[dict]:
    rows = IncidentLog(store).list_attempts()
    return [r for r in rows if mechanism is None or r["mechanism"] == mechanism]


@pytest.mark.asyncio
async def test_retry_that_succeeds_is_recorded_and_only_verified_with_a_merged_pr(tmp_path: Path) -> None:
    with Store(tmp_path / "ok.db") as store:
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
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(_project(tmp_path), [PhaseDefinition(id="pr1", title="Retry phase", branch="feat/retry")])

        retries = _attempts(store, "M1_retry_parked_phase")
        assert retries, "the retry was recorded"
        assert all(r["status"] != "STARTED" for r in retries)
        merged = bool(vcs.find_merged_pr("o/r", "feat/retry"))
        for r in retries:
            assert r["status"] != "VERIFIED" or merged, "VERIFIED needs a merged pull request"
            if r["status"] == "VERIFIED":
                assert r["verification_method"] == "merged_pr_found"
        assert all(r["incident_id"] for r in retries)


@pytest.mark.asyncio
async def test_retries_that_keep_failing_are_recorded_as_failed(tmp_path: Path) -> None:
    with Store(tmp_path / "fail.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        engine = _engine(store, vcs, FakeRunner(name="agy"))
        engine._park_retry_delays = (0.01, 0.01, 0.01)
        vcs.prepare_worktree = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))  # type: ignore[method-assign]
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(_project(tmp_path), [PhaseDefinition(id="pr2", title="Broken phase", branch="feat/broken")])

        retries = _attempts(store, "M1_retry_parked_phase")
        assert len(retries) == 3
        assert {r["status"] for r in retries} == {"FAILED"}
        assert len({r["idempotency_key"] for r in retries}) == 3
        assert len({r["incident_id"] for r in retries}) == 1, "the three tries belong to one incident"


def test_finishing_a_retry_never_verifies_without_a_merged_pr(tmp_path: Path) -> None:
    with Store(tmp_path / "fin.db") as store:
        store.migrate()
        engine = _engine(store, FakeGitGh(), FakeRunner(name="agy"))
        log = IncidentLog(store)
        cases = [
            ({"status": "COMPLETED"}, False, "INCONCLUSIVE"),
            ({"status": "MERGED"}, False, "INCONCLUSIVE"),
            ({"status": "PAUSED"}, False, "INCONCLUSIVE"),
            ({"status": "PARKED", "detail": "parked again"}, False, "FAILED"),
            ({"status": "MERGED"}, True, "VERIFIED"),
        ]
        for n, (row, merged, expected) in enumerate(cases):
            attempt = log.begin_attempt("M1_retry_parked_phase", "retry", idempotency_key=f"k{n}")
            engine._finish_retry_attempt(attempt, row, merged)
            assert next(a for a in log.list_attempts() if a["id"] == attempt)["status"] == expected, row


@pytest.mark.asyncio
async def test_recording_failure_does_not_change_the_retry(tmp_path: Path) -> None:
    with Store(tmp_path / "norec.db") as store:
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
        with patch("nightshift.incidents.IncidentLog.begin_attempt", side_effect=RuntimeError("db locked")), \
                patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(_project(tmp_path), [PhaseDefinition(id="pr1", title="Retry phase", branch="feat/retry")])

        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "phase.retrying" in kinds
        assert calls["n"] >= 2
        assert runner.calls, "the retried phase still went on to code"
        assert _attempts(store) == []


@pytest.mark.asyncio
async def test_cooldown_wait_is_recorded_and_verified_once_an_engine_is_eligible(tmp_path: Path) -> None:
    with Store(tmp_path / "wait.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy", on_call=lambda *a: vcs.add_pr("feat/wait", number=11))
        engine = _engine(store, vcs, runner)
        real_select = engine.scheduler.select_engine
        calls = {"n": 0}

        def flaky_select(*args, **kwargs):
            calls["n"] += 1
            return None if calls["n"] == 1 else real_select(*args, **kwargs)

        engine.scheduler.select_engine = flaky_select  # type: ignore[method-assign]
        soon = datetime.now(timezone.utc) + timedelta(seconds=0.2)
        engine.quota.get_reset_at = lambda runner, model="": soon if runner == "agy" else None  # type: ignore[method-assign]

        async def short_wait(seconds: float) -> bool:
            await asyncio.sleep(0.01)
            return True

        engine._wait_interruptible = short_wait  # type: ignore[method-assign]
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(_project(tmp_path), [PhaseDefinition(id="pw", title="Wait phase", branch="feat/wait")])

        waits = _attempts(store, "M2_wait_for_cooldown")
        assert len(waits) == 1
        assert waits[0]["status"] == "VERIFIED" and waits[0]["verification_method"] == "engine_eligible_after_wait"


@pytest.mark.asyncio
async def test_pause_during_cooldown_wait_finalizes_the_attempt_and_a_resumed_wait_is_recorded_separately(tmp_path: Path) -> None:
    with Store(tmp_path / "pause.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runner = FakeRunner(name="agy", on_call=lambda *a: vcs.add_pr("feat/pause", number=12))
        engine = _engine(store, vcs, runner)
        engine.scheduler.select_engine = lambda *a, **k: None  # type: ignore[method-assign]
        soon = datetime.now(timezone.utc) + timedelta(seconds=60)
        engine.quota.get_reset_at = lambda runner, model="": soon if runner == "agy" else None  # type: ignore[method-assign]

        async def cancelled_wait(seconds: float) -> bool:
            raise asyncio.CancelledError()

        engine._wait_interruptible = cancelled_wait  # type: ignore[method-assign]
        phases = [PhaseDefinition(id="pp", title="Pause phase", branch="feat/pause")]
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            for _ in range(2):
                try:
                    await engine.execute_plan(_project(tmp_path), phases)
                except asyncio.CancelledError:
                    pass

        waits = _attempts(store, "M2_wait_for_cooldown")
        assert len(waits) == 2, "each wait gets its own record even with the same task and reset time"
        assert all(w["status"] == "INCONCLUSIVE" for w in waits)


@pytest.mark.asyncio
async def test_orphan_lease_release_is_recorded_as_inconclusive_and_old_attempts_are_reconciled(tmp_path: Path) -> None:
    with Store(tmp_path / "orphan.db") as store:
        store.migrate()
        store.create_project("proj", "Proj", "owner/repo", "/tmp/repo")
        store.create_plan("plan-1", "proj", "Plan 1")
        store.upsert_phase("p1", "plan-1", "Phase 1", "feat/orphan")
        store.create_task_with_contract(task_id="t-orphan", phase_id="p1", plan_id="plan-1", title="T", branch="feat/orphan")
        orch = TaskOrchestrator(store)
        tok_orphan = orch.acquire_lease("t-orphan", worker_pid=99991, lease_seconds=600)
        orch.transition("t-orphan", "RUNNING", idempotency_key="o1", reason="start", lease_token=tok_orphan)
        stale = IncidentLog(store).begin_attempt("M1_retry_parked_phase", "retry", idempotency_key="left-over")

        vcs = FakeGitGh()
        runner = FakeRunner(name="agy", on_call=lambda *a: vcs.add_pr("feat/x", number=5))
        engine = _engine(store, vcs, runner)
        with patch("nightshift.engine.state_machine.is_process_alive", return_value=False), \
                patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(_project(tmp_path), [PhaseDefinition(id="px", title="Other", branch="feat/x")])

        orphan = _attempts(store, "orphan_lease_release")
        assert len(orphan) == 1 and orphan[0]["task_id"] == "t-orphan"
        assert orphan[0]["status"] == "INCONCLUSIVE" and orphan[0]["verification_method"] is None
        assert next(a for a in IncidentLog(store).list_attempts() if a["id"] == stale)["status"] == "INCONCLUSIVE"


# ---- governance protection ------------------------------------------------------------------------------

PROTECTED = [
    "backend/nightshift/engine/state_machine.py",
    "backend/nightshift/engine/pipeline_contracts.py",
    "backend/nightshift/engine/pipeline_orchestrator.py",
    "backend/nightshift/engine/pipeline_review.py",
    "backend/nightshift/engine/pipeline_evidence.py",
    "backend/nightshift/engine/pipeline_economics.py",
    "backend/nightshift/engine/guardrails.py",
    "backend/nightshift/engine/recovery_policy.py",
    "backend/nightshift/incidents.py",
]


@pytest.mark.parametrize("path", PROTECTED)
def test_authorization_and_recovery_code_is_governance(path: str) -> None:
    assert path in GOVERNANCE_PATH_GLOBS
    assert is_governance_path(path)
    assert is_governance_path(path.upper(), case_fold=True)


@pytest.mark.parametrize("path", PROTECTED)
def test_an_ai_diff_touching_protected_code_is_classified_governance(path: str) -> None:
    risk = classify_task_risk([DiffPathEntry(status="M", path=path)])
    assert risk.risk_class == "governance"
    assert any("Protected governance path touched" in r for r in risk.reasons)


def test_renaming_protected_code_away_still_counts_and_mixed_diffs_must_split() -> None:
    entries = [
        DiffPathEntry(status="R", old_path="backend/nightshift/engine/state_machine.py", path="backend/nightshift/engine/sm_copy.py"),
        DiffPathEntry(status="M", path="backend/nightshift/ledger.py"),
    ]
    findings, touches = check_contract_path_guards(entries, allowed_globs=["backend/nightshift/**"])
    assert touches is True
    assert any(f.guard == "governance_split_required" for f in findings)
    assert classify_task_risk(entries[:1]).risk_class == "governance"
