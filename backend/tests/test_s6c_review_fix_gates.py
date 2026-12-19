"""Tests for s6c review-fix gates: pending P1 approval enforcement and independent CI/review budgets."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import DiffPathEntry, MergeGate
from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.pipeline_orchestrator import TaskOrchestrator
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh
from nightshift.engine.verify import RiskAssessment
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store


def _seed_project_plan_phase(
    store: Store,
    *,
    project_id: str = "proj-1",
    plan_id: str = "plan-1",
    phase_id: str = "p1",
    branch: str = "feat/p1",
) -> None:
    store.create_project(project_id, "DriveLift", "owner/repo", "/tmp/repo")
    store.create_plan(plan_id, project_id, "Plan 1")
    store.upsert_phase(phase_id, plan_id, "Implement feature", branch, prompt="Write the feature cleanly.")


def _init_git_repo(tmp_path: Path, *, file_name: str = "app.py", initial_text: str = "def run():\n    return 0\n",
                   branch_text: str = "def run():\n    return 1\n", branch: str = "feat/p1") -> tuple[Path, str]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / file_name).write_text(initial_text, encoding="utf-8")
    subprocess.run(["git", "add", file_name], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / file_name).write_text(branch_text, encoding="utf-8")
    subprocess.run(["git", "add", file_name], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feature"], cwd=repo_dir, check=True, capture_output=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()
    return repo_dir, head_sha


class _FakeVcs(FakeGitGh):
    """Fake gh/vcs with scripted CI check outcomes on a real git repo."""

    def __init__(self, repo_dir: Path, branch: str, *, ci_outcomes: list[bool] | None = None,
                 changed_files: list[str] | None = None) -> None:
        super().__init__()
        self.repo_dir = repo_dir
        self.branch = branch
        self.pr_number = 42
        self.add_pr(branch, number=42)
        self._ci_outcomes = list(ci_outcomes) if ci_outcomes is not None else []
        self._changed_files = changed_files or ["app.py"]

    def _head(self) -> str:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo_dir, text=True).strip()

    def remote_branch_sha(self, _local_repo: Path, branch: str) -> str:
        if branch == "main":
            return subprocess.check_output(["git", "rev-parse", "main"], cwd=self.repo_dir, text=True).strip()
        return self._head()

    def local_head_sha(self, _worktree: Path) -> str:
        return self._head()

    def find_open_pr(self, repo: str, branch: str) -> dict[str, Any] | None:
        return {
            "number": self.pr_number,
            "url": f"https://github.com/{repo}/pull/{self.pr_number}",
            "headRefOid": self._head(),
        }

    def get_diff(self, _worktree: Path) -> str:
        return subprocess.check_output(["git", "diff", "main..HEAD"], cwd=self.repo_dir, text=True)

    def list_changed_files(self, _worktree: Path, base: str = "main") -> list[str]:
        return list(self._changed_files)

    def list_changed_entries(self, _worktree: Path, base: str = "main") -> list[DiffPathEntry]:
        return [DiffPathEntry(status="M", path=f) for f in self._changed_files]

    def get_test_file_snapshots(self, _worktree: Path, _entries: Any) -> dict[str, tuple[str | None, str | None]]:
        return {}

    def watch_pr_checks(self, _repo: str, _pr_number: int, _worktree: Path, **_kwargs: Any) -> tuple[bool, str]:
        if self._ci_outcomes:
            ok = self._ci_outcomes.pop(0)
            return (True, "All checks passed") if ok else (False, "Unit test failed")
        return True, "All checks passed"

    def get_commit_ci_checks(self, _repo: str, _commit_sha: str, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"name": "ci/test", "status": "completed", "conclusion": "success"}]

    def merge_main_into_branch(self, _worktree: Path) -> tuple[bool, str]:
        return True, "Already up to date"

    def push_fixer_work(self, worktree: Path, _branch: str, message: str, **_kwargs: Any) -> bool:
        target = worktree / "app.py"
        if target.exists():
            cur = target.read_text(encoding="utf-8")
            target.write_text(cur + f"# {message}\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=worktree, check=True)
            subprocess.run(["git", "commit", "-m", message], cwd=worktree, check=True, capture_output=True)
        return True

    def create_checkpoint_commit_and_push(self, worktree: Path, branch: str, message: str) -> str | None:
        self.push_fixer_work(worktree, branch, message)
        return self._head()


def _setup_blocked_and_retried_task(
    store: Store,
    *,
    task_id: str,
    phase_id: str,
    branch: str,
    blocked_sha: str,
    allowed_globs: list[str],
    risk_class: str,
) -> dict[str, Any]:
    _task, _v1 = store.create_task_with_contract(
        task_id=task_id,
        phase_id=phase_id,
        plan_id="plan-1",
        title="Implement feature",
        branch=branch,
        allowed_globs=allowed_globs,
        risk_class=risk_class,
        budget={
            "max_tokens": 120000,
            "max_usd_est": 0.0,
            "max_attempts": 4,
            "max_ci_fix_rounds": 10,
            "max_review_fix_rounds": 4,
        },
    )
    orch = TaskOrchestrator(store)
    orch.transition(task_id, "RUNNING", idempotency_key=f"run-{task_id}", reason="start", actor="owner")
    orch.transition(task_id, "VERIFYING", idempotency_key=f"ver-{task_id}", reason="verify", actor="owner")
    orch.transition(task_id, "REVIEWING", idempotency_key=f"rev-{task_id}", reason="review", actor="owner")
    store.update_task_fields(task_id, head_sha=blocked_sha, pr_number=42)
    orch.transition(
        task_id,
        "BLOCKED",
        idempotency_key=f"blk-{task_id}",
        reason="Unresolved P1 review findings: Null check missing",
        actor="owner",
        updates={
            "blocked_from_status": "REVIEWING",
            "block_reason": "unresolved_p1_findings",
            "block_detail": "Unresolved P1 review findings: Null check missing",
        },
    )
    res = orch.retry_blocked_review_findings(task_id, actor="owner")
    contract = store.get_task_contract(str(res["task"]["contract_id"]))
    assert contract is not None
    return contract


def _approve_json(file_path: str) -> str:
    return json.dumps({
        "verdict": "APPROVE",
        "summary": f"Verified fix in {file_path}",
        "findings": [],
    })


def _p1_changes_json(file_path: str, line: int = 1, msg: str = "Bug still present") -> str:
    return json.dumps({
        "verdict": "CHANGES",
        "summary": msg,
        "findings": [
            {
                "priority": "P1",
                "file": file_path,
                "line": line,
                "kind": "defect",
                "message": msg,
                "evidence_quote": "def run():",
                "acceptance_criteria_id": "AC-1",
            }
        ],
    })


def test_pending_findings_require_independent_approval_even_when_disabled_or_docs(tmp_path: Path) -> None:
    """P1 gate: changed head with pending P1 findings must require independent approval regardless of toggle or risk."""
    repo_dir, blocked_sha = _init_git_repo(tmp_path)
    (repo_dir / "app.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "fix attempt"], cwd=repo_dir, check=True, capture_output=True)

    with Store(tmp_path / "gate.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        v2_contract = _setup_blocked_and_retried_task(
            store,
            task_id="task-disabled",
            phase_id="p1",
            branch="feat/p1",
            blocked_sha=blocked_sha,
            allowed_globs=["app.py"],
            risk_class="business_logic",
        )
        orch = TaskOrchestrator(store)
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))
        vcs = _FakeVcs(repo_dir, "feat/p1")

        # 1a. Independent review disabled AND no independent reviewer available -> MUST fail, NOT pass.
        mgr_no_rev = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {"agy": FakeRunner(name="agy", responses=[])},
            events,
        )
        res_no_rev = asyncio.run(
            mgr_no_rev.watch_and_heal(
                repo="owner/repo",
                local_repo=repo_dir,
                worktree_dir=repo_dir,
                phase_id="p1",
                phase_title="Implement feature",
                branch="feat/p1",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_contract,
                contributing_providers={"google"},
                require_independent_reviewer=False,
            )
        )
        assert res_no_rev.passed is False
        assert res_no_rev.block_reason == "no_independent_reviewer"
        assert orch.get_pending_review_findings("task-disabled")[0] != ""

        # 1b. Independent review disabled, but independent reviewer approves -> passes and clears pending findings.
        mgr_with_rev = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[]),
                "codex": FakeRunner(name="codex", responses=[RunnerResult(0, _approve_json("app.py"), "")]),
            },
            events,
        )
        res_approved = asyncio.run(
            mgr_with_rev.watch_and_heal(
                repo="owner/repo",
                local_repo=repo_dir,
                worktree_dir=repo_dir,
                phase_id="p1",
                phase_title="Implement feature",
                branch="feat/p1",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_contract,
                contributing_providers={"google"},
                require_independent_reviewer=False,
            )
        )
        assert res_approved.passed is True
        assert res_approved.reviewer_provider == "openai"
        assert res_approved.review_result is not None
        assert res_approved.review_result.verdict == "APPROVE"
        # Pending findings are retained by watch_and_heal until caller records review evidence and passes MergeGate.
        assert orch.get_pending_review_findings("task-disabled")[0] != ""

        # 2. Docs-only risk class (policy.requires_independent_review=False) also requires independent approval.
        docs_dir, docs_blocked_sha = _init_git_repo(
            tmp_path / "docs",
            file_name="README.md",
            initial_text="# Docs\n",
            branch_text="# Docs\nv1\n",
            branch="feat/docs",
        )
        (docs_dir / "README.md").write_text("# Docs\nv2\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=docs_dir, check=True)
        subprocess.run(["git", "commit", "-m", "docs fix"], cwd=docs_dir, check=True, capture_output=True)

        store.upsert_phase("p-docs", "plan-1", "Docs phase", "feat/docs", prompt="Update docs.")
        v2_docs = _setup_blocked_and_retried_task(
            store,
            task_id="task-docs",
            phase_id="p-docs",
            branch="feat/docs",
            blocked_sha=docs_blocked_sha,
            allowed_globs=["README.md"],
            risk_class="docs",
        )
        vcs_docs = _FakeVcs(docs_dir, "feat/docs", changed_files=["README.md"])
        mgr_docs = CiPipelineManager(
            vcs_docs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[]),
                "codex": FakeRunner(name="codex", responses=[RunnerResult(0, _approve_json("README.md"), "")]),
            },
            events,
        )
        res_docs = asyncio.run(
            mgr_docs.watch_and_heal(
                repo="owner/repo",
                local_repo=docs_dir,
                worktree_dir=docs_dir,
                phase_id="p-docs",
                phase_title="Docs phase",
                branch="feat/docs",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_docs,
                contributing_providers={"google"},
                risk_class="docs",
                require_independent_reviewer=True,
            )
        )
        assert res_docs.passed is True
        assert res_docs.reviewer_provider == "openai"
        assert orch.get_pending_review_findings("task-docs")[0] != ""


def test_merge_gate_blocks_pending_findings_without_independent_review_evidence(tmp_path: Path) -> None:
    """MergeGate must require independent review approval & evidence when pending P1 findings exist."""
    with Store(tmp_path / "merge_gate.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        task, contract = store.create_task_with_contract(
            task_id="task-mg",
            phase_id="p1",
            plan_id="plan-1",
            title="Docs fix",
            branch="feat/p1",
            allowed_globs=["README.md"],
            risk_class="docs",
        )
        store.record_task_contributing_provider("task-mg", "google")
        task = store.get_task("task-mg") or task
        head_sha = "abc1234567890"
        contract_sha = str(contract["contract_sha256"])

        store.record_evidence(
            task_id="task-mg",
            contract_sha256=contract_sha,
            commit_sha=head_sha,
            kind="ci_check",
            source="ci:ci/test",
            duration_seconds=12.0,
            metadata={"job_name": "ci/test"},
            verified=True,
        )
        ci_only_evidence = store.list_evidence_records("task-mg", commit_sha=head_sha)

        gate_disabled = MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False)
        # Missing reviewer -> blocked
        auth_no_rev = gate_disabled.authorize_merge(
            task=task,
            contract=contract,
            head_sha=head_sha,
            diff_entries=[DiffPathEntry(status="M", path="README.md")],
            evidence_records=ci_only_evidence,
            require_review_evidence=True,
            has_pending_review_findings=True,
        )
        assert auth_no_rev.allowed is False
        assert auth_no_rev.block_reason == "no_independent_reviewer"

        # Self-review (google) -> blocked
        auth_self = gate_disabled.authorize_merge(
            task=task,
            contract=contract,
            head_sha=head_sha,
            diff_entries=[DiffPathEntry(status="M", path="README.md")],
            evidence_records=ci_only_evidence,
            require_review_evidence=True,
            reviewer_provider="google",
            has_pending_review_findings=True,
        )
        assert auth_self.allowed is False
        assert auth_self.block_reason == "reviewer_not_independent"

        # Independent reviewer without verified review evidence -> blocked
        auth_no_ev = gate_disabled.authorize_merge(
            task=task,
            contract=contract,
            head_sha=head_sha,
            diff_entries=[DiffPathEntry(status="M", path="README.md")],
            evidence_records=ci_only_evidence,
            require_review_evidence=True,
            reviewer_provider="openai",
            has_pending_review_findings=True,
        )
        assert auth_no_ev.allowed is False
        assert auth_no_ev.block_reason == "missing_verified_review"

        # Also check docs risk class with require_independent_reviewer=True
        gate_enabled = MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True)
        auth_docs_blocked = gate_enabled.authorize_merge(
            task=task,
            contract=contract,
            head_sha=head_sha,
            diff_entries=[DiffPathEntry(status="M", path="README.md")],
            evidence_records=ci_only_evidence,
            require_review_evidence=True,
            reviewer_provider="openai",
            has_pending_review_findings=True,
        )
        assert auth_docs_blocked.allowed is False
        assert auth_docs_blocked.block_reason == "missing_verified_review"

        # Independent reviewer + verified independent APPROVE evidence -> allowed
        store.record_evidence(
            task_id="task-mg",
            contract_sha256=contract_sha,
            commit_sha=head_sha,
            kind="review",
            source="review:codex",
            duration_seconds=5.0,
            metadata={
                "reviewer_provider": "openai",
                "reviewer_engine": "codex",
                "reviewer_tier": "standard",
                "verdict": "APPROVE",
                "p1_count": 0,
            },
            verified=True,
        )
        full_evidence = store.list_evidence_records("task-mg", commit_sha=head_sha)
        auth_ok = gate_disabled.authorize_merge(
            task=task,
            contract=contract,
            head_sha=head_sha,
            diff_entries=[DiffPathEntry(status="M", path="README.md")],
            evidence_records=full_evidence,
            require_review_evidence=True,
            reviewer_provider="openai",
            has_pending_review_findings=True,
        )
        assert auth_ok.allowed is True


def test_ci_and_review_budgets_are_tracked_and_enforced_independently(tmp_path: Path) -> None:
    """Exhausting CI-fix rounds (or a low max_retries) must never consume the 4 review-fix rounds."""
    repo_dir, _ = _init_git_repo(tmp_path)

    with Store(tmp_path / "budgets.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-indep",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            risk_class="business_logic",
            budget={
                "max_tokens": 120000,
                "max_usd_est": 0.0,
                "max_attempts": 4,
                "max_ci_fix_rounds": 2,
                "max_review_fix_rounds": 4,
            },
        )
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))

        # 2 CI failures (plus 1 flaky re-check on first failure) -> 2 CI fixes -> CI passes
        # -> 4 P1 reviews -> 4 review fixes -> 5th review approves!
        vcs = _FakeVcs(repo_dir, "feat/p1", ci_outcomes=[False, False, False, True, True, True, True, True])

        agy_responses = [RunnerResult(0, "fixed", "") for _ in range(10)]
        codex_responses = [
            RunnerResult(0, _p1_changes_json("app.py", msg="P1 #1"), ""),
            RunnerResult(0, _p1_changes_json("app.py", msg="P1 #2"), ""),
            RunnerResult(0, _p1_changes_json("app.py", msg="P1 #3"), ""),
            RunnerResult(0, _p1_changes_json("app.py", msg="P1 #4"), ""),
            RunnerResult(0, _approve_json("app.py"), ""),
        ]
        mgr = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=agy_responses),
                "codex": FakeRunner(name="codex", responses=list(codex_responses)),
                "claude": FakeRunner(name="claude", responses=list(codex_responses)),
            },
            events,
        )
        res = asyncio.run(
            mgr.watch_and_heal(
                repo="owner/repo",
                local_repo=repo_dir,
                worktree_dir=repo_dir,
                phase_id="p1",
                phase_title="Implement feature",
                branch="feat/p1",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="medium", reasons=[]),
                max_retries=2,
                max_review_fix_rounds=4,
                task_contract=contract,
                contributing_providers={"google"},
                require_independent_reviewer=True,
                no_progress_rounds=0,
            )
        )
        assert res.passed is True
        assert res.rounds_used == 2
        persisted = store.get_task("task-indep")
        assert persisted is not None
        assert int(persisted["ci_fix_rounds"]) == 2
        assert int(persisted["review_fix_rounds"]) == 4

        # Now verify low max_retries=1 still allows all 4 review-fix rounds before blocking on the 5th P1.
        repo_dir2, _ = _init_git_repo(tmp_path / "repo2", branch="feat/p2")
        store.upsert_phase("p2", "plan-1", "Implement feature 2", "feat/p2", prompt="Write feature 2.")
        _task2, contract2 = store.create_task_with_contract(
            task_id="task-low-ci",
            phase_id="p2",
            plan_id="plan-1",
            title="Implement feature 2",
            branch="feat/p2",
            allowed_globs=["app.py"],
            risk_class="business_logic",
            budget={
                "max_tokens": 120000,
                "max_usd_est": 0.0,
                "max_attempts": 4,
                "max_ci_fix_rounds": 1,
                "max_review_fix_rounds": 4,
            },
        )
        vcs2 = _FakeVcs(repo_dir2, "feat/p2", ci_outcomes=[True, True, True, True, True])
        codex_always_p1 = [
            RunnerResult(0, _p1_changes_json("app.py", msg=f"Still P1 #{i}"), "")
            for i in range(1, 6)
        ]
        mgr2 = CiPipelineManager(
            vcs2,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[RunnerResult(0, "fixed", "") for _ in range(4)]),
                "codex": FakeRunner(name="codex", responses=codex_always_p1),
            },
            events,
        )
        res2 = asyncio.run(
            mgr2.watch_and_heal(
                repo="owner/repo",
                local_repo=repo_dir2,
                worktree_dir=repo_dir2,
                phase_id="p2",
                phase_title="Implement feature 2",
                branch="feat/p2",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="medium", reasons=[]),
                max_retries=1,
                max_review_fix_rounds=4,
                task_contract=contract2,
                contributing_providers={"google"},
                require_independent_reviewer=True,
                no_progress_rounds=0,
            )
        )
        assert res2.passed is False
        assert res2.block_reason == "unresolved_p1_findings"
        persisted2 = store.get_task("task-low-ci")
        assert persisted2 is not None
        assert int(persisted2["review_fix_rounds"]) == 4


def test_run_review_fix_round_budget_and_unavailable_fixer_return_watch_result(tmp_path: Path) -> None:
    """P1 regression: _run_review_fix_round must use round_num (not undefined ci_fix_rounds_used) on early returns."""
    repo_dir, _ = _init_git_repo(tmp_path)
    with Store(tmp_path / "fix_round_errors.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-err",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            risk_class="business_logic",
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 4, "max_review_fix_rounds": 4},
        )
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))
        vcs = _FakeVcs(repo_dir, "feat/p1")
        mgr = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {"agy": FakeRunner(name="agy", responses=[]), "codex": FakeRunner(name="codex", responses=[])},
            events,
        )

        # 1. Exhausted invocation budget -> budget_exhausted without NameError
        sched.max_run_invocations = 0
        _eng, res_budget = asyncio.run(
            mgr._run_review_fix_round(
                worktree_dir=repo_dir,
                phase_id="p1",
                branch="feat/p1",
                guardrail_header="GUARDRAIL",
                findings_text="- [P1] app.py:1 Bug",
                reviewer_label="codex",
                changed_files=["app.py"],
                round_num=2,
                active_engine="agy",
                task_id_val="task-err",
                effective_risk_class="business_logic",
                allowed_runner_ids={"agy", "codex"},
                contributing_engines=["agy"],
                all_contributing_providers={"google"},
                review_findings=[],
                on_status_change=None,
                before_push=None,
            )
        )
        assert res_budget is not None
        assert res_budget.passed is False
        assert res_budget.block_reason == "budget_exhausted"
        assert res_budget.rounds_used == 2

        # 2. No eligible fixer -> no_fixer_available without NameError
        sched.max_run_invocations = 10
        _eng2, res_no_choice = asyncio.run(
            mgr._run_review_fix_round(
                worktree_dir=repo_dir,
                phase_id="p1",
                branch="feat/p1",
                guardrail_header="GUARDRAIL",
                findings_text="- [P1] app.py:1 Bug",
                reviewer_label="codex",
                changed_files=["app.py"],
                round_num=1,
                active_engine="agy",
                task_id_val="task-err",
                effective_risk_class="business_logic",
                allowed_runner_ids=set(),
                contributing_engines=["agy"],
                all_contributing_providers={"google"},
                review_findings=[],
                on_status_change=None,
                before_push=None,
            )
        )
        assert res_no_choice is not None
        assert res_no_choice.passed is False
        assert res_no_choice.block_reason == "no_fixer_available"
        assert res_no_choice.rounds_used == 1

        # 3. Selected runner missing -> no_fixer_available without NameError
        mgr_missing = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {},
            events,
        )
        orig_select = sched.select_engine
        sched.select_engine = lambda **_kw: type("Choice", (), {"engine": "agy", "model": "", "effort": "low"})()  # type: ignore[method-assign,assignment]
        try:
            _eng3, res_missing = asyncio.run(
                mgr_missing._run_review_fix_round(
                    worktree_dir=repo_dir,
                    phase_id="p1",
                    branch="feat/p1",
                    guardrail_header="GUARDRAIL",
                    findings_text="- [P1] app.py:1 Bug",
                    reviewer_label="codex",
                    changed_files=["app.py"],
                    round_num=3,
                    active_engine="agy",
                    task_id_val="task-err",
                    effective_risk_class="business_logic",
                    allowed_runner_ids={"agy"},
                    contributing_engines=["agy"],
                    all_contributing_providers={"google"},
                    review_findings=[],
                    on_status_change=None,
                    before_push=None,
                )
            )
        finally:
            sched.select_engine = orig_select  # type: ignore[method-assign]
        assert res_missing is not None
        assert res_missing.passed is False
        assert res_missing.block_reason == "no_fixer_available"
        assert res_missing.rounds_used == 3


def test_pending_findings_retained_until_merge_gate_and_blocks_resumed_low_risk_skip(tmp_path: Path) -> None:
    """P1 regression: watch_and_heal must retain pending findings until evidence + MergeGate complete."""
    docs_dir, blocked_sha = _init_git_repo(
        tmp_path / "docs",
        file_name="README.md",
        initial_text="# Docs\n",
        branch_text="# Docs\nv1\n",
        branch="feat/docs",
    )
    (docs_dir / "README.md").write_text("# Docs\nv2\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=docs_dir, check=True)
    subprocess.run(["git", "commit", "-m", "docs fix"], cwd=docs_dir, check=True, capture_output=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=docs_dir, text=True).strip()

    with Store(tmp_path / "durable_pending.db") as store:
        store.migrate()
        _seed_project_plan_phase(store, phase_id="p-docs", branch="feat/docs")
        v2_docs = _setup_blocked_and_retried_task(
            store,
            task_id="task-durable",
            phase_id="p-docs",
            branch="feat/docs",
            blocked_sha=blocked_sha,
            allowed_globs=["README.md"],
            risk_class="docs",
        )
        orch = TaskOrchestrator(store)
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))
        vcs = _FakeVcs(docs_dir, "feat/docs", changed_files=["README.md"])

        # 1. watch_and_heal passes with independent reviewer, but must NOT delete pending findings yet.
        mgr_rev = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[]),
                "codex": FakeRunner(name="codex", responses=[RunnerResult(0, _approve_json("README.md"), "")]),
            },
            events,
        )
        res = asyncio.run(
            mgr_rev.watch_and_heal(
                repo="owner/repo",
                local_repo=docs_dir,
                worktree_dir=docs_dir,
                phase_id="p-docs",
                phase_title="Docs phase",
                branch="feat/docs",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_docs,
                contributing_providers={"google"},
                risk_class="docs",
                require_independent_reviewer=True,
            )
        )
        assert res.passed is True
        assert res.checked_sha == new_sha
        assert orch.get_pending_review_findings("task-durable")[0] != ""

        # 2. If process stops before recording evidence & passing MergeGate, a resumed low-risk run
        # without an independent reviewer MUST still be blocked (cannot skip independent review).
        mgr_no_rev = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {"agy": FakeRunner(name="agy", responses=[])},
            events,
        )
        res_resumed = asyncio.run(
            mgr_no_rev.watch_and_heal(
                repo="owner/repo",
                local_repo=docs_dir,
                worktree_dir=docs_dir,
                phase_id="p-docs",
                phase_title="Docs phase",
                branch="feat/docs",
                pr_number=42,
                initial_engine="agy",
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_docs,
                contributing_providers={"google"},
                risk_class="docs",
                require_independent_reviewer=False,
            )
        )
        assert res_resumed.passed is False
        assert res_resumed.block_reason == "no_independent_reviewer"

        # 3. Once review + CI evidence are recorded and MergeGate authorizes, clear_pending_review_findings clears it.
        store.record_evidence(
            task_id="task-durable",
            contract_sha256=str(v2_docs["contract_sha256"]),
            commit_sha=new_sha,
            kind="ci_check",
            source="ci:build",
            duration_seconds=12.0,
            metadata={"job_name": "build"},
            verified=True,
        )
        store.record_evidence(
            task_id="task-durable",
            contract_sha256=str(v2_docs["contract_sha256"]),
            commit_sha=new_sha,
            kind="review",
            source="review:codex",
            metadata={"reviewer_engine": "codex", "reviewer_provider": "openai", "verdict": "APPROVE"},
            verified=True,
        )
        task_row = store.get_task("task-durable")
        assert task_row is not None
        gate = MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True)
        pending_text, _ = orch.get_pending_review_findings("task-durable")
        auth = gate.authorize_merge(
            task=task_row,
            contract=v2_docs,
            head_sha=new_sha,
            diff_entries=[DiffPathEntry(status="M", path="README.md")],
            diff_content="diff --git a/README.md b/README.md",
            evidence_records=store.list_evidence_records("task-durable", commit_sha=new_sha),
            required_ci_jobs=["build"],
            require_review_evidence=True,
            reviewer_provider="openai",
            reviewer_engine="codex",
            has_pending_review_findings=bool(pending_text),
        )
        assert auth.allowed is True
        orch.clear_pending_review_findings("task-durable")
        assert orch.get_pending_review_findings("task-durable") == ("", "")


def _seed_pending_findings_for_state_machine(
    store: Store,
    *,
    task_id: str,
    phase_id: str,
    branch: str,
    blocked_sha: str,
) -> None:
    """Create a task that was blocked on unresolved_p1_findings and retried."""
    store.create_task_with_contract(
        task_id=task_id,
        phase_id=phase_id,
        plan_id="plan-1",
        title="Task pending",
        branch=branch,
        allowed_globs=["README.md"],
        risk_class="docs",
    )
    orch = TaskOrchestrator(store)
    tok = orch.acquire_lease(task_id, worker_pid=101, lease_seconds=600)
    orch.transition(task_id, "RUNNING", idempotency_key=f"r-{task_id}", reason="start", lease_token=tok)
    orch.transition(task_id, "VERIFYING", idempotency_key=f"v-{task_id}", reason="verify", lease_token=tok)
    orch.transition(
        task_id,
        "BLOCKED",
        idempotency_key=f"b-{task_id}",
        reason="Unresolved P1 findings",
        updates={
            "blocked_from_status": "VERIFYING",
            "block_reason": "unresolved_p1_findings",
            "block_detail": "[P1] Fix missing validation",
            "head_sha": blocked_sha,
        },
        lease_token=tok,
    )
    orch.release_lease(task_id, tok)
    orch.retry_blocked_review_findings(task_id, actor="owner")


def _valid_ci_jobs(sha: str, branch: str) -> list[CiJobCheck]:
    return [
        CiJobCheck(
            name="build",
            status="success",
            commit_sha=sha,
            build_id="b-1",
            duration_seconds=5.0,
            is_gate_job=True,
            branch=branch,
            artifacts=[CiArtifact(path="README.md", size_bytes=10, build_id="b-1")],
        )
    ]


def test_state_machine_retains_pending_findings_until_merge_confirmed(tmp_path: Path) -> None:
    """P1 regression: base_moved / merge_failed must NOT clear pending_review_findings; only confirmed MERGED does."""
    ok_login = lambda cmd, timeout: (0, '{"loggedIn": true}\nLogged in to github.com\nOK', "", False)

    # Case 1: base_moved during merge reconciliation retains pending_review_findings.
    with Store(tmp_path / "sm_base_moved.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test", "owner/repo", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Plan 1")
        store.upsert_phase("p1", "plan-1", "Docs phase", "feat/p1", status="pending")
        _seed_pending_findings_for_state_machine(
            store, task_id="task-p1", phase_id="p1", branch="feat/p1", blocked_sha="old_sha_1"
        )
        project = ProjectConfig(
            id="proj-1",
            name="Test",
            repo="owner/repo",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["build"],
        )
        phase = PhaseDefinition(
            id="p1",
            title="Docs phase",
            branch="feat/p1",
            auto_merge=True,
            require_codex_review=False,
        )
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=101, head_sha="head_101")
        vcs.commit_ci_checks["head_101"] = _valid_ci_jobs("head_101", "feat/p1")
        vcs.changed_files["feat/p1"] = ["README.md"]

        def moving_base_sha(*_a: Any, **_k: Any) -> str:
            t = store.get_task("task-p1")
            return "main_sha_2" if t and t.get("status") == "APPROVED" else "main_sha_1"

        vcs.remote_branch_sha = moving_base_sha  # type: ignore[method-assign]
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=ok_login)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, _approve_json("README.md"), "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                res = asyncio.run(engine.execute_plan(project, [phase], plan_id="plan-1"))
        assert res[0]["status"] == "PARKED"
        task_row = store.get_task("task-p1")
        assert task_row is not None
        assert task_row["status"] == "VERIFYING"
        assert task_row["approved_sha"] == "head_101"
        assert TaskOrchestrator(store).get_pending_review_findings("task-p1")[0] != ""

    # Case 2: merge_pr failure retains pending_review_findings.
    with Store(tmp_path / "sm_merge_fail.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test", "owner/repo", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Plan 1")
        store.upsert_phase("p2", "plan-1", "Docs phase 2", "feat/p2", status="pending")
        _seed_pending_findings_for_state_machine(
            store, task_id="task-p2", phase_id="p2", branch="feat/p2", blocked_sha="old_sha_2"
        )
        project = ProjectConfig(
            id="proj-1",
            name="Test",
            repo="owner/repo",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["build"],
        )
        phase = PhaseDefinition(
            id="p2",
            title="Docs phase 2",
            branch="feat/p2",
            auto_merge=True,
            require_codex_review=False,
        )
        vcs = FakeGitGh()
        vcs.add_pr("feat/p2", number=102, head_sha="head_102")
        vcs.commit_ci_checks["head_102"] = _valid_ci_jobs("head_102", "feat/p2")
        vcs.changed_files["feat/p2"] = ["README.md"]
        vcs.merge_pr = lambda *_a, **_k: (False, "merge conflict")  # type: ignore[method-assign]
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=ok_login)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, _approve_json("README.md"), "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt2"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                res = asyncio.run(engine.execute_plan(project, [phase], plan_id="plan-1"))
        assert res[0]["status"] == "PARKED"
        task_row = store.get_task("task-p2")
        assert task_row is not None
        assert task_row["status"] == "BLOCKED"
        assert task_row["approved_sha"] == "head_102"
        assert TaskOrchestrator(store).get_pending_review_findings("task-p2")[0] != ""

    # Case 3: confirmed merge clears pending_review_findings.
    with Store(tmp_path / "sm_merged.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test", "owner/repo", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Plan 1")
        store.upsert_phase("p3", "plan-1", "Docs phase 3", "feat/p3", status="pending")
        _seed_pending_findings_for_state_machine(
            store, task_id="task-p3", phase_id="p3", branch="feat/p3", blocked_sha="old_sha_3"
        )
        project = ProjectConfig(
            id="proj-1",
            name="Test",
            repo="owner/repo",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["build"],
        )
        phase = PhaseDefinition(
            id="p3",
            title="Docs phase 3",
            branch="feat/p3",
            auto_merge=True,
            require_codex_review=False,
        )
        vcs = FakeGitGh()
        vcs.add_pr("feat/p3", number=103, head_sha="head_103")
        vcs.commit_ci_checks["head_103"] = _valid_ci_jobs("head_103", "feat/p3")
        vcs.commit_ci_checks["sha_merge_123"] = _valid_ci_jobs("sha_merge_123", "main")
        vcs.changed_files["feat/p3"] = ["README.md"]
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=ok_login)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, _approve_json("README.md"), "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt3"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                res = asyncio.run(engine.execute_plan(project, [phase], plan_id="plan-1"))
        assert res[0]["status"] == "COMPLETED"
        task_row = store.get_task("task-p3")
        assert task_row is not None
        assert task_row["status"] == "MERGED"
        assert TaskOrchestrator(store).get_pending_review_findings("task-p3") == ("", "")
