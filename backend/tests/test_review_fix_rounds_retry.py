"""Tests for raising default review-fix rounds to 4 and one-click retry of unresolved_p1_findings."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from nightshift.bridge import BridgeAPI
from nightshift.engine.ci import CiPipelineManager, RiskAssessment
from nightshift.engine.deck import MAX_REVIEW_FIX_RETRIES, generate_deck_data
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.pipeline_orchestrator import TaskOrchestrator
from nightshift.engine.scheduler import Scheduler
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.base import RunnerResult
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store
from nightshift.engine.vcs import FakeGitGh


def test_default_review_fix_rounds_is_four(tmp_path: Path) -> None:
    sig = inspect.signature(CiPipelineManager.watch_and_heal)
    assert sig.parameters["max_review_fix_rounds"].default == 4

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "NightShift", "owner/nightshift-desktop", str(tmp_path))
        store.create_plan("plan-1", "proj-1", "Plan")
        store.upsert_phase("p1", "plan-1", "Phase 1", "feat/p1", status="pending", position=0)
        task, contract = store.create_task_with_contract(
            task_id="task-p1",
            phase_id="p1",
            plan_id="plan-1",
            title="Phase 1",
            branch="feat/p1",
        )
        budget = json.loads(str(contract["budget_json"]))
        assert budget["max_review_fix_rounds"] == 4

        # When a contract budget omits max_review_fix_rounds, PipelineEconomics defaults to 4.
        store.create_plan("plan-2", "proj-1", "Plan 2")
        store.upsert_phase("p2", "plan-2", "Phase 2", "feat/p2", status="pending", position=0)
        store.create_task_with_contract(
            task_id="task-p2",
            phase_id="p2",
            plan_id="plan-2",
            title="Phase 2",
            branch="feat/p2",
            budget={"max_tokens": 120000, "max_attempts": 4, "max_ci_fix_rounds": 10},
        )
        econ = PipelineEconomics(store)
        for _ in range(3):
            res = econ.check_hard_budgets(engine_id="agy", task_id="task-p2", role="review_fixer")
            assert res.allowed
            store.increment_task_counter("task-p2", "review_fix_rounds")
        res_4th = econ.check_hard_budgets(engine_id="agy", task_id="task-p2", role="review_fixer")
        assert res_4th.allowed
        store.increment_task_counter("task-p2", "review_fix_rounds")
        res_5th = econ.check_hard_budgets(engine_id="agy", task_id="task-p2", role="review_fixer")
        assert not res_5th.allowed
        assert "4/4" in res_5th.reason


@pytest.mark.asyncio
async def test_watch_and_heal_allows_four_review_fix_rounds_by_default(tmp_path: Path) -> None:
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "NightShift", "owner/nightshift-desktop", str(tmp_path))
        store.create_plan("plan-1", "proj-1", "Plan")
        store.upsert_phase("p1", "plan-1", "Phase 1", "feat/p1", status="watching_ci", position=0)
        task, contract = store.create_task_with_contract(
            task_id="task-p1",
            phase_id="p1",
            plan_id="plan-1",
            title="Phase 1",
            branch="feat/p1",
        )
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / "app.py").write_text("x = 1\n", encoding="utf-8")

        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=10, head_sha="sha-1")
        vcs.ci_results[10] = [True] * 6
        vcs.get_diff = lambda _d: "diff --git a/app.py b/app.py\n+x = 1\n"  # type: ignore[method-assign]
        vcs.list_changed_files = lambda _d: ["app.py"]  # type: ignore[method-assign]

        review_fix_calls = 0

        class CountingFixRunner(FakeRunner):
            async def run(self, instruction: str, workdir: Path, **kwargs: Any) -> RunnerResult:
                nonlocal review_fix_calls
                review_fix_calls += 1
                return RunnerResult(rc=0, stdout="fixed", stderr="")

        class P1Reviewer(FakeRunner):
            async def run(self, instruction: str, workdir: Path, **kwargs: Any) -> RunnerResult:
                payload = json.dumps({
                    "verdict": "CHANGES",
                    "summary": "P1 remains",
                    "findings": [{
                        "priority": "P1",
                        "kind": "defect",
                        "file": "app.py",
                        "line": 1,
                        "message": "Null check missing",
                    }],
                })
                return RunnerResult(rc=0, stdout=payload, stderr="")

        runners = {"agy": CountingFixRunner("agy"), "codex": P1Reviewer("codex")}
        sched = Scheduler(store, QuotaLedger(store), runners=runners)
        sched.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
        ci_mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=sched, runners=runners)

        res = await ci_mgr.watch_and_heal(
            repo="owner/nightshift-desktop",
            local_repo=wt,
            worktree_dir=wt,
            phase_id="p1",
            phase_title="Phase 1",
            branch="feat/p1",
            pr_number=10,
            initial_engine="agy",
            risk=RiskAssessment(level="low", reasons=[]),
            max_retries=10,
            task_contract=contract,
            require_independent_reviewer=True,
        )
        assert not res.passed
        assert res.block_reason == "unresolved_p1_findings"
        assert review_fix_calls == 4
        assert store.get_task("task-p1")["review_fix_rounds"] == 4


def _setup_blocked_p1_task(
    store: Store,
    tmp_path: Path,
    *,
    task_id: str = "task-j2-0",
    phase_id: str = "jarvis-j2-0",
    review_fix_rounds: int = 2,
    old_max_review_fix: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    store.create_project("proj-1", "JARVIS", "owner/jarvis", str(tmp_path))
    store.create_plan("plan-1", "proj-1", "JARVIS Plan")
    store.upsert_phase(
        phase_id,
        "plan-1",
        "Voice Router",
        "feat/jarvis-j2-0",
        prompt="Implement voice router.",
        status="parked",
        position=0,
    )
    task, contract = store.create_task_with_contract(
        task_id=task_id,
        phase_id=phase_id,
        plan_id="plan-1",
        title="Voice Router",
        branch="feat/jarvis-j2-0",
        budget={
            "max_tokens": 120000,
            "max_usd_est": 0.0,
            "max_attempts": 4,
            "max_ci_fix_rounds": 10,
            "max_review_fix_rounds": old_max_review_fix,
            "max_wall_minutes": 90,
        },
    )
    orch = TaskOrchestrator(store)
    lease = orch.acquire_lease(task_id)
    orch.record_contributing_provider(task_id, "google")
    orch.transition(task_id, "RUNNING", idempotency_key=f"run:{task_id}", reason="start", lease_token=lease)
    orch.transition(task_id, "VERIFYING", idempotency_key=f"ver:{task_id}", reason="ci", lease_token=lease)
    orch.transition(task_id, "REVIEWING", idempotency_key=f"rev:{task_id}", reason="review", lease_token=lease)
    for _ in range(review_fix_rounds):
        store.increment_task_counter(task_id, "review_fix_rounds")
    orch.transition(
        task_id,
        "BLOCKED",
        idempotency_key=f"blk:{task_id}",
        reason="Unresolved P1 review findings: Handle empty audio buffer in router.py:42",
        updates={
            "blocked_from_status": "REVIEWING",
            "head_sha": "abc1234",
            "block_reason": "unresolved_p1_findings",
            "block_detail": "Unresolved P1 review findings: Handle empty audio buffer in router.py:42",
            "next_step": "Fix remaining CI or review failure",
        },
        lease_token=lease,
    )
    orch.release_lease(task_id, lease)
    store.park_phase(
        phase_id,
        reason="Unresolved P1 review findings: Handle empty audio buffer in router.py:42",
        next_step="Fix remaining CI or review failure",
    )
    return store.get_task(task_id) or task, contract


def test_retry_review_fix_resumes_blocked_task_preserves_v1_contract_and_feeds_findings(tmp_path: Path) -> None:
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        _, v1_contract = _setup_blocked_p1_task(store, tmp_path)
        events = EventBus(store=store)
        bridge = BridgeAPI(store=store, events=events, registry=ModuleRegistry())

        # Deck surfaces one-click retry action instead of Settings navigation
        deck = generate_deck_data(store, "proj-1")
        card = next(item for item in deck["needs_you"] if item.get("phase_id") == "jarvis-j2-0")
        assert card["action_kind"] == "retry_review_fix"
        assert card["action"] == "Retry review fixes"
        assert card["task_id"] == "task-j2-0"
        assert card["retry_count"] == 0
        assert card["max_retries"] == MAX_REVIEW_FIX_RETRIES

        res = bridge.call(
            "pipeline.retryReviewFix",
            {"taskId": "task-j2-0", "phaseId": "jarvis-j2-0", "projectId": "proj-1"},
        )
        assert res["ok"] is True

        # Task resumed via orchestrator to QUEUED, no owner-approval forging, providers preserved
        updated_task = store.get_task("task-j2-0")
        assert updated_task is not None
        assert updated_task["status"] == "QUEUED"
        assert updated_task["block_reason"] == ""
        assert updated_task["review_fix_retries"] == 1
        assert updated_task["owner_approved_by"] is None
        assert updated_task["owner_approved_sha"] is None
        assert json.loads(str(updated_task["contributing_providers_json"])) == ["google"]

        # Existing v1 frozen contract is completely untouched
        v1_after = store.get_task_contract(str(v1_contract["id"]))
        assert v1_after is not None
        assert v1_after["canonical_json"] == v1_contract["canonical_json"]
        assert v1_after["contract_sha256"] == v1_contract["contract_sha256"]

        # New v2 contract was appended with fresh review-fix rounds (2 used + 4 fresh = 6)
        v2_contract = store.get_latest_task_contract("task-j2-0")
        assert v2_contract is not None
        assert v2_contract["version"] == 2
        assert updated_task["contract_id"] == v2_contract["id"]
        v2_budget = json.loads(str(v2_contract["budget_json"]))
        assert v2_budget["max_review_fix_rounds"] == 6

        # Economics allows review_fixer again for 4 fresh rounds
        econ = PipelineEconomics(store)
        assert econ.check_hard_budgets(engine_id="agy", task_id="task-j2-0", role="review_fixer").allowed

        # Phase is unparked, re-queued as pending, and prompt includes the reviewer's findings
        assert store.get_parked("jarvis-j2-0") is None
        phase_row = store.get_phase("jarvis-j2-0")
        assert phase_row is not None
        assert phase_row["status"] == "pending"
        assert "Handle empty audio buffer in router.py:42" in phase_row["prompt"]


def test_retry_review_fix_capped_at_three_retries(tmp_path: Path) -> None:
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        _setup_blocked_p1_task(store, tmp_path)
        for _ in range(MAX_REVIEW_FIX_RETRIES):
            store.increment_task_counter("task-j2-0", "review_fix_retries")

        deck = generate_deck_data(store, "proj-1")
        card = next(item for item in deck["needs_you"] if item.get("phase_id") == "jarvis-j2-0")
        assert card["action_kind"] == "open_runs"
        assert card["action"] == "Inspect runs"
        assert "3" in card["headline"]
        assert "stays parked" in card["detail"]

        bridge = BridgeAPI(store=store, events=EventBus(store=store), registry=ModuleRegistry())
        res = bridge.call(
            "pipeline.retryReviewFix",
            {"taskId": "task-j2-0", "phaseId": "jarvis-j2-0", "projectId": "proj-1"},
        )
        assert res["ok"] is False
        assert "3" in res["error"]
        assert "stays parked" in res["error"]
        assert store.get_task("task-j2-0")["status"] == "BLOCKED"
        assert store.get_parked("jarvis-j2-0") is not None


def test_retry_review_fix_refuses_governance_or_other_blocks(tmp_path: Path) -> None:
    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "JARVIS", "owner/jarvis", str(tmp_path))
        store.create_plan("plan-1", "proj-1", "JARVIS Plan")
        store.upsert_phase("p-gov", "plan-1", "Gov", "feat/gov", status="parked", position=0)
        store.create_task_with_contract(
            task_id="task-gov",
            phase_id="p-gov",
            plan_id="plan-1",
            title="Gov",
            branch="feat/gov",
            risk_class="governance",
            owner_approval_required=True,
        )
        orch = TaskOrchestrator(store)
        lease = orch.acquire_lease("task-gov")
        orch.transition("task-gov", "RUNNING", idempotency_key="r1", reason="run", lease_token=lease)
        orch.transition("task-gov", "VERIFYING", idempotency_key="v1", reason="ver", lease_token=lease)
        orch.transition("task-gov", "REVIEWING", idempotency_key="rev1", reason="rev", lease_token=lease)
        orch.transition(
            "task-gov",
            "BLOCKED",
            idempotency_key="b1",
            reason="awaiting_owner_approval",
            updates={"blocked_from_status": "REVIEWING", "block_reason": "awaiting_owner_approval"},
            lease_token=lease,
        )
        orch.release_lease("task-gov", lease)

        bridge = BridgeAPI(store=store, events=EventBus(store=store), registry=ModuleRegistry())
        res = bridge.call("pipeline.retryReviewFix", {"taskId": "task-gov", "projectId": "proj-1"})
        assert res["ok"] is False
        assert "unresolved_p1_findings" in res["error"]
        assert store.get_task("task-gov")["status"] == "BLOCKED"


def test_migration_019_adds_review_fix_retries_to_existing_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing DBs that already recorded migration 9 get tasks.review_fix_retries from migration 19."""
    import sqlite3
    import nightshift.store as store_mod

    db_path = tmp_path / "legacy.db"
    # Build a DB at migration 18 where migration 9 ran without review_fix_retries
    monkeypatch.setattr(store_mod, "MIGRATIONS", store_mod.MIGRATIONS[:18])
    with Store(db_path) as legacy_store:
        legacy_store.migrate()
        # Simulate an older schema before review_fix_retries was added to migration 5/9
        cols = [r["name"] for r in legacy_store.connection.execute("PRAGMA table_info(tasks)").fetchall()]
        if "review_fix_retries" in cols:
            legacy_store.connection.execute("PRAGMA foreign_keys = OFF")
            legacy_store.connection.execute("ALTER TABLE tasks DROP COLUMN review_fix_retries")
            legacy_store.connection.execute("PRAGMA foreign_keys = ON")
            legacy_store.connection.commit()

    monkeypatch.undo()
    with Store(db_path) as upgraded:
        applied = upgraded.migrate()
        assert 19 in applied
        cols_after = {r["name"] for r in upgraded.connection.execute("PRAGMA table_info(tasks)").fetchall()}
        assert "review_fix_retries" in cols_after
        _setup_blocked_p1_task(upgraded, tmp_path)
        bridge = BridgeAPI(store=upgraded, events=EventBus(store=upgraded), registry=ModuleRegistry())
        res = bridge.call(
            "pipeline.retryReviewFix",
            {"taskId": "task-j2-0", "phaseId": "jarvis-j2-0", "projectId": "proj-1"},
        )
        assert res["ok"] is True
        assert upgraded.get_task("task-j2-0")["review_fix_retries"] == 1


def test_retry_review_fix_is_atomic_on_failure(tmp_path: Path) -> None:
    """If any step fails during retryReviewFix, all state changes roll back together."""
    import sqlite3

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        _, v1_contract = _setup_blocked_p1_task(store, tmp_path)
        store.connection.execute(
            """
            CREATE TRIGGER fail_phase_update BEFORE UPDATE ON phases
            BEGIN
                SELECT RAISE(ABORT, 'simulated phase update failure');
            END;
            """
        )
        store.connection.commit()

        bridge = BridgeAPI(store=store, events=EventBus(store=store), registry=ModuleRegistry())
        with pytest.raises(sqlite3.DatabaseError, match="simulated phase update failure"):
            bridge.call(
                "pipeline.retryReviewFix",
                {"taskId": "task-j2-0", "phaseId": "jarvis-j2-0", "projectId": "proj-1"},
            )

        task_after = store.get_task("task-j2-0")
        assert task_after is not None
        assert task_after["status"] == "BLOCKED"
        assert task_after["block_reason"] == "unresolved_p1_findings"
        assert task_after["review_fix_retries"] == 0
        assert task_after["contract_id"] == v1_contract["id"]
        assert store.get_latest_task_contract("task-j2-0")["version"] == 1
        assert store.get_parked("jarvis-j2-0") is not None
        assert store.get_phase("jarvis-j2-0")["status"] == "parked"


def test_active_run_reconsiders_phase_requeued_via_retry_review_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A phase parked earlier in an active run is re-executed in the same run when retried."""
    import asyncio
    from nightshift.engine.planner import PhaseDefinition
    from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig

    with Store(tmp_path / "nightshift.db") as store:
        store.migrate()
        store.create_project("proj-1", "JARVIS", "owner/jarvis", str(tmp_path))
        store.create_plan("plan-1", "proj-1", "JARVIS Plan")
        store.upsert_phase("p1", "plan-1", "Phase 1", "feat/p1", prompt="Initial prompt", status="pending", position=0)
        store.upsert_phase("p2", "plan-1", "Phase 2", "feat/p2", prompt="Phase 2 prompt", status="pending", position=1)

        events = EventBus(store=store)
        vcs = FakeGitGh()
        engine = EngineStateMachine(
            store=store,
            event_bus=events,
            quota_ledger=QuotaLedger(store),
            vcs=vcs,
            runners={"codex": FakeRunner("codex"), "claude": FakeRunner("claude")},
        )
        engine._park_retry_delays = ()
        monkeypatch.setattr(engine, "pre_flight_checks", lambda _proj: (True, "ok"))

        seen_prompts: list[tuple[str, str]] = []
        p1_calls = 0

        async def fake_execute_phase(
            project: ProjectConfig,
            phase: PhaseDefinition,
            plan_id: str,
            base_branch: str,
            *,
            dependencies_merged: bool = True,
        ) -> dict[str, Any]:
            nonlocal p1_calls
            seen_prompts.append((phase.id, phase.prompt))
            if phase.id == "p1":
                p1_calls += 1
                if p1_calls == 1:
                    store.create_task_with_contract(
                        task_id="task-p1",
                        phase_id="p1",
                        plan_id="plan-1",
                        title="Phase 1",
                        branch="feat/p1",
                    )
                    orch = TaskOrchestrator(store)
                    lease = orch.acquire_lease("task-p1")
                    orch.transition("task-p1", "RUNNING", idempotency_key="r1", reason="run", lease_token=lease)
                    orch.transition("task-p1", "VERIFYING", idempotency_key="v1", reason="ver", lease_token=lease)
                    orch.transition("task-p1", "REVIEWING", idempotency_key="rev1", reason="rev", lease_token=lease)
                    orch.transition(
                        "task-p1",
                        "BLOCKED",
                        idempotency_key="b1",
                        reason="unresolved_p1_findings",
                        updates={
                            "blocked_from_status": "REVIEWING",
                            "block_reason": "unresolved_p1_findings",
                            "block_detail": "Fix null check in router.py",
                        },
                        lease_token=lease,
                    )
                    orch.release_lease("task-p1", lease)
                    store.park_phase("p1", reason="Unresolved P1 review findings: Fix null check in router.py", next_step="Retry")
                    return {"phase_id": "p1", "title": phase.title, "runner": "codex", "status": "PARKED", "detail": "p1"}
                store.update_phase("p1", status="merged")
                return {"phase_id": "p1", "title": phase.title, "runner": "codex", "status": "MERGED", "detail": "ok"}

            # While p2 is running in the active run, owner retries p1
            orch = TaskOrchestrator(store)
            orch.retry_review_fix(
                "task-p1",
                max_retries=MAX_REVIEW_FIX_RETRIES,
                phase_id="p1",
                findings_detail="Fix null check in router.py",
                actor="owner",
            )
            engine.notify_phase_requeued("p1")
            store.update_phase("p2", status="merged")
            return {"phase_id": "p2", "title": phase.title, "runner": "codex", "status": "MERGED", "detail": "ok"}

        monkeypatch.setattr(engine, "_execute_phase", fake_execute_phase)

        from dataclasses import replace
        project = replace(ProjectConfig.from_dict(store.get_project("proj-1")), required_ci_jobs=["ci/test"])
        phases = [PhaseDefinition.from_dict(p) for p in store.list_phases("plan-1")]
        asyncio.run(engine.execute_plan(project, phases, plan_id="plan-1", reset_breaker=True))

        assert p1_calls == 2
        assert seen_prompts[0] == ("p1", "Initial prompt")
        assert seen_prompts[1] == ("p2", "Phase 2 prompt")
        assert seen_prompts[2][0] == "p1"
        assert "Fix null check in router.py" in seen_prompts[2][1]
