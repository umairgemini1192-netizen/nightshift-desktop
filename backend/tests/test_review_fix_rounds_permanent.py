"""Regression tests for permanent review-fix rounds (default 10, +3 blocks to 20, plain-English park)."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from nightshift.engine.ci import CiPipelineManager, _review_improved
from nightshift.engine.pipeline_contracts import verify_contract_integrity
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.verify import RiskAssessment
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.vcs import FakeGitGh
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.base import RunnerResult
from nightshift.runners.fake import FakeRunner
from nightshift.store import (
    DEFAULT_REVIEW_FIX_ROUNDS,
    REVIEW_FIX_EXTENSION_BLOCK,
    REVIEW_FIX_MAX_CEILING,
    Store,
)


def _make_findings(p1_count: int, p2_count: int = 0) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for i in range(p1_count):
        findings.append(
            {
                "priority": "P1",
                "kind": "defect",
                "file": "app.py",
                "line": i + 1,
                "message": f"Blocking issue {i + 1}",
            }
        )
    for j in range(p2_count):
        findings.append(
            {
                "priority": "P2",
                "kind": "style",
                "file": "app.py",
                "line": j + 1,
                "message": f"Minor note {j + 1}",
            }
        )
    return findings


def _setup_task(
    tmp_path: Path,
    *,
    task_id: str = "t-rev-perm",
    budget: dict[str, Any] | None = None,
) -> tuple[Store, dict[str, Any], dict[str, Any], Path, FakeGitGh]:
    store = Store(tmp_path / "nightshift.db")
    store.migrate()
    store.create_project("proj-1", "NightShift", "owner/nightshift-desktop", str(tmp_path))
    store.create_plan("plan-1", "proj-1", "Review Fix Plan")
    store.upsert_phase("p1", "plan-1", "Phase 1", "feat/rev-perm")
    task, contract = store.create_task_with_contract(
        task_id=task_id,
        phase_id="p1",
        plan_id="plan-1",
        title="Review Fix Task",
        branch="feat/rev-perm",
        risk_class="business_logic",
        require_codex_review=True,
        budget=budget,
    )
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    (wt / "app.py").write_text(
        "\n".join(f"x_{i} = {i}" for i in range(1, 35)) + "\n",
        encoding="utf-8",
    )

    vcs = FakeGitGh()
    vcs.add_pr("feat/rev-perm", number=42, head_sha="sha-rev-perm")
    vcs.ci_results[42] = [True] * 30
    vcs.local_head_sha = lambda _d: str(
        (vcs.find_open_pr("owner/nightshift-desktop", "feat/rev-perm") or {}).get("headRefOid") or "sha-rev-perm"
    )  # type: ignore[method-assign]
    vcs.get_diff = lambda _d: "diff --git a/app.py b/app.py\n+x = 1\n"  # type: ignore[method-assign]
    vcs.list_changed_files = lambda _d: ["app.py"]  # type: ignore[method-assign]
    return store, task, contract, wt, vcs


class _SequenceReviewer(FakeRunner):
    def __init__(self, name: str, sequence: list[tuple[str, int, int]]) -> None:
        super().__init__(name=name)
        self._sequence = list(sequence)
        self.calls = 0

    async def run(self, instruction: str, workdir: Path, **kwargs: Any) -> RunnerResult:
        idx = min(self.calls, len(self._sequence) - 1)
        self.calls += 1
        verdict, p1_count, p2_count = self._sequence[idx]
        payload = json.dumps(
            {
                "verdict": verdict,
                "summary": "Approved" if verdict == "APPROVE" else "Changes needed",
                "findings": _make_findings(p1_count, p2_count),
            }
        )
        return RunnerResult(rc=0, stdout=payload, stderr="")


class _CountingFixer(FakeRunner):
    def __init__(self, name: str = "agy") -> None:
        super().__init__(name=name)
        self.calls = 0

    async def run(self, instruction: str, workdir: Path, **kwargs: Any) -> RunnerResult:
        self.calls += 1
        return RunnerResult(rc=0, stdout="applied fix", stderr="")


def test_default_cap_is_ten_everywhere(tmp_path: Path) -> None:
    assert DEFAULT_REVIEW_FIX_ROUNDS == 10
    assert REVIEW_FIX_EXTENSION_BLOCK == 3
    assert REVIEW_FIX_MAX_CEILING == 20

    param = inspect.signature(CiPipelineManager.watch_and_heal).parameters["max_review_fix_rounds"]
    assert param.default == 10

    store, task, contract, _, _ = _setup_task(tmp_path)
    try:
        assert json.loads(contract["budget_json"])["max_review_fix_rounds"] == 10
        assert json.loads(contract["canonical_json"])["budget"]["max_review_fix_rounds"] == 10

        economics = PipelineEconomics(store)
        with patch.object(store, "get_task", return_value={**task, "review_fix_rounds": 9}):
            assert economics.check_hard_budgets(task_id=task["id"], role="review_fixer").allowed is True
        with patch.object(store, "get_task", return_value={**task, "review_fix_rounds": 10}):
            assert economics.check_hard_budgets(task_id=task["id"], role="review_fixer").allowed is False
    finally:
        store.close()


def test_missing_extra_counter_handled_gracefully(tmp_path: Path) -> None:
    store, task, contract, _, _ = _setup_task(tmp_path)
    try:
        legacy_task = dict(task)
        legacy_task.pop("review_fix_extra_rounds", None)
        legacy_task["review_fix_rounds"] = 9
        economics = PipelineEconomics(store)
        with patch.object(store, "get_task", return_value=legacy_task), patch.object(
            store, "get_task_contract", return_value=contract
        ):
            assert economics.check_hard_budgets(task_id=task["id"], role="review_fixer").allowed is True
    finally:
        store.close()


def test_review_improved_helper() -> None:
    assert _review_improved(None, (2, 2, "CHANGES")) is False
    assert _review_improved((3, 3, "CHANGES"), (2, 3, "CHANGES")) is False
    assert _review_improved((2, 4, "CHANGES"), (2, 2, "CHANGES")) is True
    assert _review_improved((2, 2, "INVALID"), (2, 2, "CHANGES")) is True
    assert _review_improved((2, 2, "CHANGES"), (2, 2, "CHANGES")) is False
    assert _review_improved((2, 2, "CHANGES"), (3, 3, "CHANGES")) is False


@pytest.mark.asyncio
async def test_extends_in_blocks_of_three_while_improving_without_altering_contract_hash(
    tmp_path: Path,
) -> None:
    budget = {
        "max_tokens": 5_000_000,
        "max_usd_est": 10.0,
        "max_attempts": 4,
        "max_ci_fix_rounds": 10,
        "max_review_fix_rounds": 10,
        "max_wall_minutes": 90,
    }
    store, task, contract, wt, vcs = _setup_task(tmp_path, budget=budget)
    try:
        # 13 rounds of decreasing P1 findings (13 -> 1), then APPROVE on 14th review check.
        seq = [("CHANGES", n, 0) for n in range(13, 0, -1)] + [("APPROVE", 0, 0)]
        fixer = _CountingFixer("agy")
        reviewer = _SequenceReviewer("codex", seq)
        runners = {"agy": fixer, "codex": reviewer}
        sched = Scheduler(store, QuotaLedger(store), runners=runners, max_run_invocations=50)
        sched.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
        ci_mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=sched, runners=runners)

        res = await ci_mgr.watch_and_heal(
            repo="owner/nightshift-desktop",
            local_repo=wt,
            worktree_dir=wt,
            phase_id="p1",
            phase_title="Phase 1",
            branch="feat/rev-perm",
            pr_number=42,
            initial_engine="agy",
            risk=RiskAssessment(level="low", reasons=[]),
            task_contract=contract,
            require_independent_reviewer=True,
        )

        assert res.passed is True
        assert fixer.calls == 13
        updated_task = store.get_task(task["id"])
        assert updated_task is not None
        assert updated_task["review_fix_rounds"] == 13
        assert store.get_review_fix_extra_rounds(task["id"]) == 3
        # Frozen contract hash must remain completely untouched.
        fresh_contract = store.get_task_contract(str(task["contract_id"]))
        assert fresh_contract == contract
        assert verify_contract_integrity(fresh_contract, updated_task["contract_sha256"])[0]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_no_extension_when_not_improving(tmp_path: Path) -> None:
    budget = {
        "max_tokens": 5_000_000,
        "max_usd_est": 10.0,
        "max_attempts": 4,
        "max_ci_fix_rounds": 10,
        "max_review_fix_rounds": 10,
        "max_wall_minutes": 90,
    }
    store, task, contract, wt, vcs = _setup_task(tmp_path, budget=budget)
    try:
        seq = [("CHANGES", 2, 0)] * 15
        fixer = _CountingFixer("agy")
        reviewer = _SequenceReviewer("codex", seq)
        runners = {"agy": fixer, "codex": reviewer}
        sched = Scheduler(store, QuotaLedger(store), runners=runners, max_run_invocations=50)
        sched.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
        ci_mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=sched, runners=runners)

        res = await ci_mgr.watch_and_heal(
            repo="owner/nightshift-desktop",
            local_repo=wt,
            worktree_dir=wt,
            phase_id="p1",
            phase_title="Phase 1",
            branch="feat/rev-perm",
            pr_number=42,
            initial_engine="agy",
            risk=RiskAssessment(level="low", reasons=[]),
            task_contract=contract,
            require_independent_reviewer=True,
        )

        assert res.passed is False
        assert fixer.calls == 10
        updated_task = store.get_task(task["id"])
        assert updated_task is not None
        assert updated_task["review_fix_rounds"] == 10
        assert store.get_review_fix_extra_rounds(task["id"]) == 0
        assert "10 of 10 rounds" in res.detail
        assert "fresh attempt" in res.detail.lower()
        assert "No engine available for review fix" not in res.detail
        assert "!" not in res.detail
    finally:
        store.close()


@pytest.mark.asyncio
async def test_hard_ceiling_of_twenty_and_plain_english_park_message(tmp_path: Path) -> None:
    budget = {
        "max_tokens": 10_000_000,
        "max_usd_est": 20.0,
        "max_attempts": 4,
        "max_ci_fix_rounds": 10,
        "max_review_fix_rounds": 10,
        "max_wall_minutes": 180,
    }
    store, task, contract, wt, vcs = _setup_task(tmp_path, budget=budget)
    try:
        # Continuously improving (25 -> 4 P1s), should extend 10 -> 13 -> 16 -> 19 -> 20 and stop at 20.
        seq = [("CHANGES", n, 0) for n in range(25, 3, -1)]
        fixer = _CountingFixer("agy")
        reviewer = _SequenceReviewer("codex", seq)
        runners = {"agy": fixer, "codex": reviewer}
        sched = Scheduler(store, QuotaLedger(store), runners=runners, max_run_invocations=50)
        sched.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
        ci_mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=sched, runners=runners)

        res = await ci_mgr.watch_and_heal(
            repo="owner/nightshift-desktop",
            local_repo=wt,
            worktree_dir=wt,
            phase_id="p1",
            phase_title="Phase 1",
            branch="feat/rev-perm",
            pr_number=42,
            initial_engine="agy",
            risk=RiskAssessment(level="low", reasons=[]),
            task_contract=contract,
            require_independent_reviewer=True,
        )

        assert res.passed is False
        assert fixer.calls == 20
        updated_task = store.get_task(task["id"])
        assert updated_task is not None
        assert updated_task["review_fix_rounds"] == 20
        assert store.get_review_fix_extra_rounds(task["id"]) == 10
        assert "20 of 20 rounds" in res.detail
        assert "fresh attempt" in res.detail.lower()
        assert "Start a fresh attempt to continue" in res.next_step
        assert "No engine available for review fix" not in res.detail
        assert "!" not in res.detail
    finally:
        store.close()


def test_respects_free_only_mode_and_engine_budgets(tmp_path: Path) -> None:
    store, task, contract, _, _ = _setup_task(
        tmp_path,
        budget={
            "max_tokens": 500,
            "max_usd_est": 0.0,
            "max_attempts": 4,
            "max_ci_fix_rounds": 10,
            "max_review_fix_rounds": 10,
            "max_wall_minutes": 90,
        },
    )
    try:
        store.increment_review_fix_extra_rounds(task["id"], 3)
        economics = PipelineEconomics(store)

        # Free-only mode blocks paid API engines even when review-fix rounds have extra allowance.
        store.set_setting("free_only_mode", "true")
        free_check = economics.check_hard_budgets(
            task_id=task["id"], role="review_fixer", engine_id="deepseek", runner="deepseek", cost_tier="economy"
        )
        assert free_check.allowed is False
        assert free_check.details.get("free_only_mode") is True
        assert "free-only mode" in free_check.reason.lower()

        # Token budget still enforces hard stop even with extra review-fix rounds.
        store.set_setting("free_only_mode", "false")
        economics.record_ledger_event(
            task_id=task["id"],
            role="fixer",
            engine_id="agy",
            model="agy",
            risk_class="business_logic",
            tokens_in=400,
            tokens_out=200,
            wall_seconds=1.0,
            outcome="ok",
        )
        tok_check = economics.check_hard_budgets(
            task_id=task["id"], role="review_fixer", engine_id="agy", runner="agy", cost_tier="standard"
        )
        assert tok_check.allowed is False
        assert "token budget exceeded" in tok_check.reason.lower()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_failover_at_cap_reports_rounds_without_dispatch(tmp_path: Path) -> None:
    store, task, _, wt, vcs = _setup_task(tmp_path)
    try:
        for _ in range(20):
            store.increment_task_counter(task["id"], "review_fix_rounds")
        fixer = _CountingFixer()
        runners = {"agy": fixer}
        sched = Scheduler(store, QuotaLedger(store), runners=runners)
        manager = CiPipelineManager(vcs=vcs, store=store, scheduler=sched, runners=runners)
        ok, _, detail, reason = await manager._run_review_fix_with_failover(
            phase_id="p1", branch="feat/rev-perm", round_num=20, worktree_dir=wt,
            fix_review_prompt="Fix findings", active_engine="agy", task_id_val=task["id"],
            risk_class="business_logic", allowed_runner_ids=None, contributing_engines=[],
            all_contributing_providers=set(), before_push=None, record_ledger=True, review_round_cap=20,
        )
        assert not ok
        assert fixer.calls == 0
        assert "20 of 20 rounds" in detail
        assert "fresh attempt" in detail
        assert reason == "unresolved_p1_findings"
    finally:
        store.close()
