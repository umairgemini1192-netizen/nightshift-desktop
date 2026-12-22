"""Tests for extra review-fix rounds without modifying frozen contract caps."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nightshift.engine.ci import CiPipelineManager, _ReviewProgressSnapshot, _review_improved
from nightshift.engine.pipeline_contracts import verify_contract_integrity
from nightshift.engine.pipeline_economics import (
    PipelineEconomics,
    effective_review_fix_limit,
    get_review_fix_extra_rounds,
    review_fix_extra_rounds_key,
)
from nightshift.engine.pipeline_orchestrator import TaskOrchestrator
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.verify import RiskAssessment
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.base import RunnerResult
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store


class FakeGitGh:
    """Minimal fake gh/git client for review-fix extra round tests."""

    def __init__(self, branch: str = "feat/rev", head_sha: str = "sha-rev") -> None:
        self.branch = branch
        self.head_sha = head_sha
        self.checkpoints: list[dict[str, str]] = []

    def remote_branch_sha(self, _local_repo: Path, _branch: str) -> str:
        return self.head_sha

    def find_open_pr(self, _repo: str, _branch: str) -> dict[str, Any]:
        return {"number": 11, "headRefOid": self.head_sha}

    def local_head_sha(self, _worktree_dir: Path) -> str:
        return self.head_sha

    def watch_pr_checks(self, _repo: str, _pr_number: int, _worktree_dir: Path, **_kwargs: Any) -> tuple[bool, str]:
        return True, "ok"

    def get_commit_ci_checks(self, _repo: str, _sha: str, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"name": "build", "conclusion": "SUCCESS", "status": "COMPLETED"}]

    def get_diff(self, _worktree_dir: Path) -> str:
        return "diff --git a/app.py b/app.py\n+x = 1\n"

    def list_changed_files(self, _worktree_dir: Path) -> list[str]:
        return ["app.py"]

    def list_changed_entries(self, _worktree_dir: Path) -> list[Any]:
        return []

    def get_test_file_snapshots(
        self, _worktree_dir: Path, _entries: list[Any], base: str = "origin/main"
    ) -> dict[str, tuple[str | None, str | None]]:
        return {}

    def get_pr_body(self, _repo: str, _pr_number: int) -> str:
        return ""

    def update_pr_body(self, _repo: str, _pr_number: int, _body: str) -> None:
        return None

    def checkpoint_and_push(self, worktree_dir: Path, branch: str, message: str) -> tuple[bool, str]:
        self.checkpoints.append({"worktree": str(worktree_dir), "branch": branch, "message": message})
        return True, "pushed"

    def push_branch(self, _worktree_dir: Path, _branch: str) -> tuple[bool, str]:
        return True, "pushed"


def _make_store_with_task(
    tmp_path: Path,
    *,
    task_id: str = "t-extra-1",
    budget: dict[str, Any] | None = None,
) -> tuple[Store, dict[str, Any], dict[str, Any]]:
    store = Store(tmp_path / "nightshift.db")
    store.migrate()
    store.create_project("proj-1", "NightShift", "owner/nightshift-desktop", str(tmp_path))
    store.create_plan("plan-1", "proj-1", "Plan")
    store.upsert_phase("phase-1", "plan-1", "Phase 1", "feat/rev")
    task, contract = store.create_task_with_contract(
        task_id=task_id,
        phase_id="phase-1",
        plan_id="plan-1",
        title="Review Extra Rounds",
        branch="feat/rev",
        budget=budget,
    )
    return store, task, contract


def _make_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "app.py").write_text("x = 1\n", encoding="utf-8")
    return wt


class _CountingFixer(FakeRunner):
    def __init__(self, name: str = "agy") -> None:
        super().__init__(name)
        self.calls = 0

    async def run(self, instruction: str, workdir: Path, **kwargs: Any) -> RunnerResult:
        self.calls += 1
        return RunnerResult(rc=0, stdout=f"fixed {self.calls}", stderr="")


class _SequenceReviewer(FakeRunner):
    """Emits a sequence of P1 finding counts per review call, repeating the last if exhausted."""

    def __init__(self, finding_counts: list[int], name: str = "codex") -> None:
        super().__init__(name)
        self.finding_counts = finding_counts
        self.calls = 0

    async def run(self, instruction: str, workdir: Path, **kwargs: Any) -> RunnerResult:
        idx = min(self.calls, len(self.finding_counts) - 1)
        count = self.finding_counts[idx]
        self.calls += 1
        if count <= 0:
            payload = {"verdict": "APPROVE", "summary": "Looks good", "findings": []}
        else:
            payload = {
                "verdict": "CHANGES",
                "summary": f"{count} P1 issues remain",
                "findings": [
                    {
                        "priority": "P1",
                        "kind": "defect",
                        "file": "app.py",
                        "line": 1,
                        "message": f"Issue {i + 1}",
                    }
                    for i in range(count)
                ],
            }
        return RunnerResult(rc=0, stdout=json.dumps(payload), stderr="")


def _build_ci_manager(
    store: Store,
    fixer: FakeRunner,
    reviewer: FakeRunner,
    vcs: FakeGitGh,
) -> CiPipelineManager:
    runners = {fixer.name: fixer, reviewer.name: reviewer}
    sched = Scheduler(store, QuotaLedger(store), runners=runners, max_run_invocations=60)
    sched.is_engine_available = lambda _e, _m="": True  # type: ignore[method-assign]
    return CiPipelineManager(vcs=vcs, store=store, scheduler=sched, runners=runners)


@pytest.mark.asyncio
async def test_auto_grant_to_10_and_frozen_contract_unchanged(tmp_path: Path) -> None:
    store, task, contract = _make_store_with_task(tmp_path, task_id="t-auto10", budget=None)
    orig_sha = task["contract_sha256"]
    orig_budget_json = contract["budget_json"]
    wt = _make_worktree(tmp_path)
    fixer = _CountingFixer("agy")
    # 10 rounds of 1 P1 finding (not improving beyond 10) -> stops at 10
    reviewer = _SequenceReviewer([1] * 12)
    ci_mgr = _build_ci_manager(store, fixer, reviewer, FakeGitGh())

    res = await ci_mgr.watch_and_heal(
        repo="owner/nightshift-desktop",
        local_repo=wt,
        worktree_dir=wt,
        phase_id="phase-1",
        phase_title="Auto 10",
        branch="feat/rev",
        pr_number=11,
        initial_engine="agy",
        risk=RiskAssessment(level="low", reasons=[]),
        max_retries=4,
        task_contract=contract,
        require_independent_reviewer=True,
    )

    assert not res.passed
    assert fixer.calls == 10
    updated_task = store.get_task("t-auto10")
    assert updated_task is not None
    assert updated_task["review_fix_rounds"] == 10
    assert store.get_setting(review_fix_extra_rounds_key("t-auto10")) == "6"

    # Frozen contract and hash must remain completely untouched
    after_contract = store.get_task_contract(str(task["contract_id"]))
    assert after_contract is not None
    assert after_contract["budget_json"] == orig_budget_json
    assert updated_task["contract_sha256"] == orig_sha
    assert verify_contract_integrity(after_contract, orig_sha)[0]

    # Plain-English park message (DESIGN_SYSTEM section 5)
    assert "10 rounds" in res.detail
    assert "fresh attempt" in res.detail.lower()
    assert "fresh attempt" in res.next_step.lower()
    assert "!" not in res.detail


@pytest.mark.asyncio
async def test_explicit_cap_respected(tmp_path: Path) -> None:
    store, task, contract = _make_store_with_task(
        tmp_path, task_id="t-explicit", budget={"max_review_fix_rounds": 2}
    )
    orig_sha = task["contract_sha256"]
    wt = _make_worktree(tmp_path)
    fixer = _CountingFixer("agy")
    reviewer = _SequenceReviewer([3, 2, 1, 0])
    ci_mgr = _build_ci_manager(store, fixer, reviewer, FakeGitGh())

    res = await ci_mgr.watch_and_heal(
        repo="owner/nightshift-desktop",
        local_repo=wt,
        worktree_dir=wt,
        phase_id="phase-1",
        phase_title="Explicit Cap",
        branch="feat/rev",
        pr_number=11,
        initial_engine="agy",
        risk=RiskAssessment(level="low", reasons=[]),
        max_retries=10,
        task_contract=contract,
        require_independent_reviewer=True,
    )

    assert not res.passed
    assert fixer.calls == 2
    assert store.get_task("t-explicit")["review_fix_rounds"] == 2
    assert store.get_setting(review_fix_extra_rounds_key("t-explicit")) is None
    assert verify_contract_integrity(store.get_task_contract(str(task["contract_id"])), orig_sha)[0]
    assert "2 rounds" in res.detail
    assert "fresh attempt" in res.detail.lower()


@pytest.mark.asyncio
async def test_improving_extension_blocks_of_3_up_to_ceiling_20(tmp_path: Path) -> None:
    store, task, contract = _make_store_with_task(tmp_path, task_id="t-ceil20", budget=None)
    orig_sha = task["contract_sha256"]
    wt = _make_worktree(tmp_path)
    fixer = _CountingFixer("agy")
    # Strictly decreasing findings from 25 down to 4 -> improves every round, hits hard ceiling of 20
    reviewer = _SequenceReviewer(list(range(25, 0, -1)))
    ci_mgr = _build_ci_manager(store, fixer, reviewer, FakeGitGh())

    res = await ci_mgr.watch_and_heal(
        repo="owner/nightshift-desktop",
        local_repo=wt,
        worktree_dir=wt,
        phase_id="phase-1",
        phase_title="Ceiling 20",
        branch="feat/rev",
        pr_number=11,
        initial_engine="agy",
        risk=RiskAssessment(level="low", reasons=[]),
        max_retries=10,
        task_contract=contract,
        require_independent_reviewer=True,
    )

    assert not res.passed
    assert fixer.calls == 20
    assert store.get_task("t-ceil20")["review_fix_rounds"] == 20
    assert store.get_setting(review_fix_extra_rounds_key("t-ceil20")) == "16"
    assert verify_contract_integrity(store.get_task_contract(str(task["contract_id"])), orig_sha)[0]
    assert "20 rounds" in res.detail
    assert "fresh attempt" in res.detail.lower()


@pytest.mark.asyncio
async def test_no_extension_beyond_10_when_not_improving(tmp_path: Path) -> None:
    store, _task, contract = _make_store_with_task(tmp_path, task_id="t-stall10", budget=None)
    wt = _make_worktree(tmp_path)
    fixer = _CountingFixer("agy")
    # Improves early (5 -> 3), then stalls at 3 from round 2..11 -> must stop at 10
    reviewer = _SequenceReviewer([5] + [3] * 15)
    ci_mgr = _build_ci_manager(store, fixer, reviewer, FakeGitGh())

    res = await ci_mgr.watch_and_heal(
        repo="owner/nightshift-desktop",
        local_repo=wt,
        worktree_dir=wt,
        phase_id="phase-1",
        phase_title="No Progress Beyond 10",
        branch="feat/rev",
        pr_number=11,
        initial_engine="agy",
        risk=RiskAssessment(level="low", reasons=[]),
        max_retries=10,
        task_contract=contract,
        require_independent_reviewer=True,
    )

    assert not res.passed
    assert fixer.calls == 10
    assert store.get_task("t-stall10")["review_fix_rounds"] == 10
    assert store.get_setting(review_fix_extra_rounds_key("t-stall10")) == "6"
    assert "10 rounds" in res.detail
    assert "did not reduce" in res.detail
    assert "fresh attempt" in res.detail.lower()


def test_resumed_blocked_cap4_task_gets_auto_grant_to_10(tmp_path: Path) -> None:
    store, task, _contract = _make_store_with_task(tmp_path, task_id="t-resume", budget=None)
    orch = TaskOrchestrator(store)
    orch.transition("t-resume", "RUNNING", idempotency_key="k1", reason="run", allow_unleased=True)
    orch.transition("t-resume", "VERIFYING", idempotency_key="k2", reason="verify", allow_unleased=True)
    orch.transition("t-resume", "REVIEWING", idempotency_key="k3", reason="review", allow_unleased=True)
    for _ in range(4):
        store.increment_task_counter("t-resume", "review_fix_rounds")
    orch.transition(
        "t-resume",
        "BLOCKED",
        idempotency_key="k4",
        reason="No fixer available",
        updates={
            "blocked_from_status": "REVIEWING",
            "block_reason": "no_fixer_available",
            "head_sha": "sha-rev",
        },
        allow_unleased=True,
    )

    economics = PipelineEconomics(store)
    assert economics.check_hard_budgets(task_id="t-resume", role="review_fixer").allowed is False

    resumed = orch.resume_from_blocked("t-resume", actor="owner", allow_unleased=True)
    assert resumed["status"] == "REVIEWING"
    assert store.get_setting(review_fix_extra_rounds_key("t-resume")) == "6"
    assert effective_review_fix_limit(store, "t-resume", 4) == 10
    assert economics.check_hard_budgets(task_id="t-resume", role="review_fixer").allowed is True


def test_fresh_attempt_resets_extra_counter(tmp_path: Path) -> None:
    store, _task, _contract = _make_store_with_task(tmp_path, task_id="t-reset", budget=None)
    orch = TaskOrchestrator(store)
    orch.transition("t-reset", "RUNNING", idempotency_key="r1", reason="run", allow_unleased=True)
    orch.transition("t-reset", "FAILED", idempotency_key="r2", reason="fail", allow_unleased=True)
    store.set_setting(review_fix_extra_rounds_key("t-reset"), "12")
    for _ in range(16):
        store.increment_task_counter("t-reset", "review_fix_rounds")

    retried = orch.retry_failed_task("t-reset", actor="owner", reset_counters=True, allow_unleased=True)
    assert retried["status"] == "QUEUED"
    assert retried["review_fix_rounds"] == 0
    assert store.get_setting(review_fix_extra_rounds_key("t-reset")) == "0"
    assert effective_review_fix_limit(store, "t-reset", 4) == 4


def test_invalid_counters_and_free_only_mode_respected(tmp_path: Path) -> None:
    store, _task, _contract = _make_store_with_task(tmp_path, task_id="t-edge", budget=None)
    store.set_setting(review_fix_extra_rounds_key("t-edge"), "not-a-number")
    assert get_review_fix_extra_rounds(store, "t-edge") == 0
    store.set_setting(review_fix_extra_rounds_key("t-edge"), "-7")
    assert get_review_fix_extra_rounds(store, "t-edge") == 0

    # Verdict improvement helper
    assert _review_improved(
        _ReviewProgressSnapshot(p1_count=2, total_count=2, verdict="CHANGES"),
        _ReviewProgressSnapshot(p1_count=2, total_count=2, verdict="APPROVE"),
    )
    assert not _review_improved(
        _ReviewProgressSnapshot(p1_count=2, total_count=2, verdict="CHANGES"),
        _ReviewProgressSnapshot(p1_count=2, total_count=2, verdict="CHANGES"),
    )

    # Free-only mode still blocks paid engines even when extra rounds are granted
    store.set_setting(review_fix_extra_rounds_key("t-edge"), "6")
    store.set_setting("pipeline.freeOnlyMode", "1")
    economics = PipelineEconomics(store)
    paid_check = economics.check_hard_budgets(
        task_id="t-edge", role="review_fixer", engine_id="deepseek", runner="template", cost_tier="economy"
    )
    assert not paid_check.allowed
    assert paid_check.details.get("free_only_mode") is True
