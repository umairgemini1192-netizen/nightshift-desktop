"""Tests for raising default review-fix rounds to 4 and one-click retry of unresolved_p1_findings."""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

from nightshift.bridge import BridgeAPI
from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.deck import generate_deck_data
from nightshift.engine.pipeline_contracts import DiffPathEntry
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.pipeline_orchestrator import TaskOrchestrator
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.vcs import FakeGitGh
from nightshift.engine.verify import RiskAssessment
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store


def _seed_project_plan_phase(store: Store, *, project_id: str = "proj-1", plan_id: str = "plan-1", phase_id: str = "p1"):
    store.create_project(project_id, "DriveLift", "owner/repo", "/tmp/repo")
    store.create_plan(plan_id, project_id, "Plan 1")
    store.upsert_phase(
        phase_id,
        plan_id,
        "Implement feature",
        "feat/p1",
        prompt="Write the feature cleanly.",
    )


def test_default_review_fix_rounds_is_four(tmp_path: Path) -> None:
    sig = inspect.signature(CiPipelineManager.watch_and_heal)
    assert sig.parameters["max_review_fix_rounds"].default == 4

    with Store(tmp_path / "test.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-p1",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
        )
        budget = json.loads(str(contract["budget_json"]))
        assert budget["max_review_fix_rounds"] == 4

        # Task without explicit max_review_fix_rounds in budget_json also defaults to 4 in PipelineEconomics.
        store.create_task_with_contract(
            task_id="task-legacy-budget",
            phase_id="p1",
            plan_id="plan-1",
            title="Legacy budget",
            branch="feat/legacy",
            budget={"max_tokens": 120000, "max_usd_est": 0.5, "max_attempts": 4, "max_ci_fix_rounds": 10},
        )
        econ = PipelineEconomics(store)
        for used in range(4):
            store.update_task_fields("task-legacy-budget", review_fix_rounds=used)
            chk = econ.check_hard_budgets(task_id="task-legacy-budget", role="review_fixer")
            assert chk.allowed is True, f"Expected review_fix_rounds={used} to be allowed under default 4"

        store.update_task_fields("task-legacy-budget", review_fix_rounds=4)
        chk_capped = econ.check_hard_budgets(task_id="task-legacy-budget", role="review_fixer")
        assert chk_capped.allowed is False
        assert "4/4" in chk_capped.reason


class _FakeVcsForReviewRounds(FakeGitGh):
    """Fake gh/vcs supporting multiple review cycles on a real git worktree."""

    def __init__(self, repo_dir: Path, branch: str) -> None:
        super().__init__()
        self.repo_dir = repo_dir
        self.branch = branch
        self.pr_number = 42
        self.add_pr(branch, number=42)

    def _head(self) -> str:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo_dir, text=True).strip()

    def remote_branch_sha(self, _local_repo: Path, branch: str) -> str:
        if branch == "main":
            return subprocess.check_output(["git", "rev-parse", "main"], cwd=self.repo_dir, text=True).strip()
        return self._head()

    def find_open_pr(self, _repo: str, _branch: str) -> dict[str, Any]:
        return {"number": self.pr_number, "url": "https://github.com/owner/repo/pull/42", "headRefOid": self._head()}

    def local_head_sha(self, _wt: Path) -> str:
        return self._head()

    def watch_pr_checks(self, _repo: str, _pr: int, _wt: Path, on_poll=None) -> tuple[bool, str]:
        if on_poll:
            on_poll([{"name": "ci/test", "state": "SUCCESS", "conclusion": "SUCCESS"}])
        return True, "All checks passed"

    def get_diff(self, _wt: Path, base: str = "main") -> str:
        return subprocess.check_output(["git", "diff", f"{base}..HEAD"], cwd=self.repo_dir, text=True)

    def list_changed_files(self, _wt: Path, base: str = "main") -> list[str]:
        return ["app.py"]

    def list_changed_entries(self, _wt: Path, base: str = "main") -> list[DiffPathEntry]:
        return [DiffPathEntry(status="M", path="app.py")]

    def push_branch(self, _wt: Path, _branch: str) -> None:
        return None


def test_ci_pipeline_uses_four_review_fix_rounds_with_fake_runner_and_fake_gh(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "-b", "feat/p1"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=repo_dir, check=True, capture_output=True)

    def _commit_fix(_prompt: str, workdir: Path, _model: str | None, _effort: str) -> None:
        p = workdir / "app.py"
        p.write_text(p.read_text(encoding="utf-8") + "# fixed\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=workdir, check=True)
        subprocess.run(["git", "commit", "-m", "fix review finding"], cwd=workdir, check=True, capture_output=True)

    p1_payload = json.dumps({
        "verdict": "CHANGES",
        "summary": "Missing docstring",
        "findings": [{"priority": "P1", "file": "app.py", "line": 1, "message": "Add docstring"}],
    })
    approve_payload = json.dumps({
        "verdict": "APPROVE",
        "summary": "Looks good",
        "findings": [],
    })

    # Coder/fixer uses agy (google); independent reviewer uses codex (openai).
    # Reviewer rejects 3 times (requiring 3 fix rounds) and approves on the 4th review;
    # under the old default of 2 this would stop, under 4 it succeeds.
    fixer_runner = FakeRunner(
        name="agy",
        responses=[
            RunnerResult(rc=0, stdout="fixed 1", stderr=""),
            RunnerResult(rc=0, stdout="fixed 2", stderr=""),
            RunnerResult(rc=0, stdout="fixed 3", stderr=""),
        ],
        on_call=_commit_fix,
    )
    reviewer_runner = FakeRunner(
        name="codex",
        responses=[
            RunnerResult(rc=0, stdout=p1_payload, stderr=""),
            RunnerResult(rc=0, stdout=p1_payload, stderr=""),
            RunnerResult(rc=0, stdout=p1_payload, stderr=""),
            RunnerResult(rc=0, stdout=approve_payload, stderr=""),
        ],
    )

    with Store(tmp_path / "ci.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-p1",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
        )
        events = EventBus(store=store)
        quota = QuotaLedger(store)
        sched = Scheduler(store, quota)
        vcs = _FakeVcsForReviewRounds(repo_dir, "feat/p1")
        mgr = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {"agy": fixer_runner, "codex": reviewer_runner},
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
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=contract,
                contributing_providers={"google"},
            )
        )
        assert res.passed is True
        assert res.reviewer_provider == "openai"
        assert res.reviewer_provider not in {"google"}


def test_retry_blocked_review_findings_preserves_frozen_contract_and_caps_at_three(tmp_path: Path) -> None:
    with Store(tmp_path / "retry.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, v1_contract = store.create_task_with_contract(
            task_id="task-p1",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 10, "max_review_fix_rounds": 2},
        )
        v1_canonical = v1_contract["canonical_json"]
        v1_sha = v1_contract["contract_sha256"]

        orch = TaskOrchestrator(store)
        events = EventBus(store=store)
        bridge = BridgeAPI(store=store, events=events, registry=ModuleRegistry())
        bridge.call("projects.select", {"projectId": "proj-1"})

        def _block_on_p1(round_label: str) -> None:
            cur = store.get_task("task-p1")
            assert cur is not None
            if cur["status"] == "QUEUED":
                orch.transition("task-p1", "RUNNING", idempotency_key=f"run-{round_label}", reason="start", actor="owner")
                orch.transition("task-p1", "VERIFYING", idempotency_key=f"ver-{round_label}", reason="verify", actor="owner")
                orch.transition("task-p1", "REVIEWING", idempotency_key=f"rev-{round_label}", reason="review", actor="owner")
            store.update_task_fields("task-p1", review_fix_rounds=4, head_sha="abc1234", pr_number=99)
            orch.transition(
                "task-p1",
                "BLOCKED",
                idempotency_key=f"blk-{round_label}",
                reason=f"Unresolved P1 review findings: Null check missing ({round_label})",
                actor="owner",
                updates={
                    "blocked_from_status": "REVIEWING",
                    "block_reason": "unresolved_p1_findings",
                    "block_detail": f"Unresolved P1 review findings: Null check missing ({round_label})",
                },
            )
            store.park_phase("p1", reason=f"Unresolved P1 review findings: Null check missing ({round_label})", next_step="Fix remaining CI or review failure")

        # 1st block -> deck shows one-click retry button
        _block_on_p1("r1")
        deck = generate_deck_data(store, "proj-1")
        assert len(deck["needs_you"]) == 1
        item = deck["needs_you"][0]
        assert item["action_kind"] == "retry_review_findings"
        assert item["action"] == "Retry with review fixes"
        assert item["task_id"] == "task-p1"
        assert item["retry_count"] == 0
        assert item["max_retries"] == 3

        # Retry 1 via bridge
        res1 = bridge.call("pipeline.retryReviewFindings", {"taskId": "task-p1", "projectId": "proj-1"})
        assert res1["ok"] is True
        assert res1["data"]["status"] == "QUEUED"
        assert res1["data"]["review_fix_rounds"] == 0
        assert res1["data"]["retry_count"] == 1

        # Existing frozen v1 contract is untouched; v2 appended with max_review_fix_rounds=4
        v1_after = store.get_task_contract("task-p1-v1")
        assert v1_after is not None
        assert v1_after["canonical_json"] == v1_canonical
        assert v1_after["contract_sha256"] == v1_sha
        v2_after = store.get_task_contract("task-p1-v2")
        assert v2_after is not None
        assert json.loads(str(v2_after["budget_json"]))["max_review_fix_rounds"] == 4

        # Phase is unparked, pending, and has the reviewer findings fed into its prompt
        assert store.get_parked("p1") is None
        phase_row = store.get_phase("p1")
        assert phase_row is not None
        assert phase_row["status"] == "pending"
        assert "Null check missing (r1)" in str(phase_row["prompt"])

        # Retries 2 and 3 succeed
        _block_on_p1("r2")
        res2 = bridge.call("pipeline.retryReviewFindings", {"taskId": "task-p1", "projectId": "proj-1"})
        assert res2["ok"] is True
        assert res2["data"]["retry_count"] == 2

        _block_on_p1("r3")
        res3 = bridge.call("pipeline.retryReviewFindings", {"taskId": "task-p1", "projectId": "proj-1"})
        assert res3["ok"] is True
        assert res3["data"]["retry_count"] == 3

        # 4th block: cap (3 retries) reached -> stays parked and says so plainly
        _block_on_p1("r4")
        deck_capped = generate_deck_data(store, "proj-1")
        assert len(deck_capped["needs_you"]) == 1
        capped_item = deck_capped["needs_you"][0]
        assert "stayed parked after 3 review retries" in capped_item["headline"]
        assert "All 3 review-fix retries were used" in capped_item["detail"]
        assert capped_item["action_kind"] == "open_runs"
        assert capped_item["retry_count"] == 3

        res4 = bridge.call("pipeline.retryReviewFindings", {"taskId": "task-p1", "projectId": "proj-1"})
        assert res4["ok"] is False
        assert "All 3 review-fix retries have been used" in res4["error"]
        assert store.get_task("task-p1")["status"] == "BLOCKED"
        assert store.get_parked("p1") is not None


def test_retry_blocked_review_findings_is_atomic_on_failure(tmp_path: Path) -> None:
    """If any step of retry_blocked_review_findings fails, all state changes roll back cleanly."""
    import pytest

    with Store(tmp_path / "atomic.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, v1_contract = store.create_task_with_contract(
            task_id="task-atomic",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 10, "max_review_fix_rounds": 2},
        )
        orch = TaskOrchestrator(store)
        orch.transition("task-atomic", "RUNNING", idempotency_key="run-1", reason="start", actor="owner")
        orch.transition("task-atomic", "VERIFYING", idempotency_key="ver-1", reason="verify", actor="owner")
        orch.transition("task-atomic", "REVIEWING", idempotency_key="rev-1", reason="review", actor="owner")
        store.update_task_fields("task-atomic", review_fix_rounds=2, head_sha="deadbeef", pr_number=77)
        orch.transition(
            "task-atomic",
            "BLOCKED",
            idempotency_key="blk-1",
            reason="Unresolved P1 review findings: Null check missing",
            actor="owner",
            updates={
                "blocked_from_status": "REVIEWING",
                "block_reason": "unresolved_p1_findings",
                "block_detail": "Unresolved P1 review findings: Null check missing",
            },
        )
        store.park_phase("p1", reason="Unresolved P1 review findings: Null check missing", next_step="Retry")

        # Inject a failure at the final unpark step inside the transaction.
        with store.connection:
            store.connection.execute(
                """
                CREATE TRIGGER fail_unpark BEFORE DELETE ON parked
                BEGIN
                    SELECT RAISE(ABORT, 'simulated crash during unpark');
                END;
                """
            )

        with pytest.raises(Exception, match="simulated crash during unpark"):
            orch.retry_blocked_review_findings("task-atomic", actor="owner")

        # Every piece of state must remain untouched (task still BLOCKED, contract still v1, phase still parked).
        task_after = store.get_task("task-atomic")
        assert task_after is not None
        assert task_after["status"] == "BLOCKED"
        assert task_after["block_reason"] == "unresolved_p1_findings"
        assert task_after["review_fix_rounds"] == 2
        assert task_after["contract_id"] == v1_contract["id"]
        assert store.get_task_contract("task-atomic-v2") is None
        assert orch.get_review_findings_retry_count("task-atomic") == 0
        assert orch.get_pending_review_findings("task-atomic") == ("", "")
        assert store.get_parked("p1") is not None
        phase_after = store.get_phase("p1")
        assert phase_after is not None
        assert phase_after["status"] == "parked"

        # Once the transient failure is gone, a subsequent retry succeeds.
        with store.connection:
            store.connection.execute("DROP TRIGGER fail_unpark")

        res = orch.retry_blocked_review_findings("task-atomic", actor="owner")
        assert res["task"]["status"] == "QUEUED"
        assert res["task"]["review_fix_rounds"] == 0
        assert res["retry_count"] == 1
        assert store.get_parked("p1") is None
        assert orch.get_pending_review_findings("task-atomic") == (
            "Unresolved P1 review findings: Null check missing",
            "deadbeef",
        )


def test_retry_carries_findings_into_review_fix_path_and_blocks_unchanged_commit(tmp_path: Path) -> None:
    """On retry with an adopted PR, saved findings go to the review fixer & reviewer, and unchanged SHA cannot be approved."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "-b", "feat/p1"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=repo_dir, check=True, capture_output=True)
    blocked_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    fixer_prompts: list[str] = []
    reviewer_prompts: list[str] = []

    def _capture_and_commit_fix(prompt: str, workdir: Path, _model: str | None, _effort: str) -> None:
        fixer_prompts.append(prompt)
        p = workdir / "app.py"
        p.write_text(p.read_text(encoding="utf-8") + "# fixed null check\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=workdir, check=True)
        subprocess.run(["git", "commit", "-m", "fix prior p1"], cwd=workdir, check=True, capture_output=True)

    def _capture_review(prompt: str, _workdir: Path, _model: str | None, _effort: str) -> None:
        reviewer_prompts.append(prompt)

    approve_payload = json.dumps({
        "verdict": "APPROVE",
        "summary": "Prior P1 fixed and verified",
        "findings": [],
    })

    with Store(tmp_path / "retry_ci.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, _v1 = store.create_task_with_contract(
            task_id="task-p1",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 10, "max_review_fix_rounds": 2},
        )
        orch = TaskOrchestrator(store)
        orch.transition("task-p1", "RUNNING", idempotency_key="run-1", reason="start", actor="owner")
        orch.transition("task-p1", "VERIFYING", idempotency_key="ver-1", reason="verify", actor="owner")
        orch.transition("task-p1", "REVIEWING", idempotency_key="rev-1", reason="review", actor="owner")
        store.update_task_fields("task-p1", review_fix_rounds=2, head_sha=blocked_sha, pr_number=42)
        orch.transition(
            "task-p1",
            "BLOCKED",
            idempotency_key="blk-1",
            reason="Unresolved P1 review findings: Null check missing in app.py",
            actor="owner",
            updates={
                "blocked_from_status": "REVIEWING",
                "block_reason": "unresolved_p1_findings",
                "block_detail": "Unresolved P1 review findings: Null check missing in app.py",
            },
        )
        store.park_phase("p1", reason="Unresolved P1 review findings: Null check missing in app.py", next_step="Retry")

        retry_res = orch.retry_blocked_review_findings("task-p1", actor="owner")
        v2_contract = store.get_task_contract(str(retry_res["task"]["contract_id"]))
        assert v2_contract is not None

        events = EventBus(store=store)
        quota = QuotaLedger(store)
        sched = Scheduler(store, quota)
        vcs = _FakeVcsForReviewRounds(repo_dir, "feat/p1")

        # Negative check: if max_review_fix_rounds=0, the unchanged commit MUST NOT be approved by the reviewer.
        reviewer_no_fix = FakeRunner(
            name="codex",
            responses=[RunnerResult(rc=0, stdout=approve_payload, stderr="")],
            on_call=_capture_review,
        )
        mgr_no_fix = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {"agy": FakeRunner(name="agy", responses=[]), "codex": reviewer_no_fix},
            events,
        )
        blocked_again = asyncio.run(
            mgr_no_fix.watch_and_heal(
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
                max_review_fix_rounds=0,
            )
        )
        assert blocked_again.passed is False
        assert blocked_again.block_reason == "unresolved_p1_findings"
        assert len(reviewer_prompts) == 0

        # Positive check: with review_fix budget available, fixer receives saved findings,
        # pushes a new commit, and reviewer receives prior findings to verify before approving.
        fixer_runner = FakeRunner(
            name="agy",
            responses=[RunnerResult(rc=0, stdout="fixed", stderr="")],
            on_call=_capture_and_commit_fix,
        )
        reviewer_runner = FakeRunner(
            name="codex",
            responses=[RunnerResult(rc=0, stdout=approve_payload, stderr="")],
            on_call=_capture_review,
        )
        mgr = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {"agy": fixer_runner, "codex": reviewer_runner},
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
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_contract,
                contributing_providers={"google"},
            )
        )
        assert res.passed is True
        assert res.checked_sha != blocked_sha
        assert len(fixer_prompts) == 1
        assert "Null check missing in app.py" in fixer_prompts[0]
        assert len(reviewer_prompts) == 1
        assert "PRIOR BLOCKING REVIEW FINDINGS" in reviewer_prompts[0]
        assert "Null check missing in app.py" in reviewer_prompts[0]
        # Pending findings remain until the caller records verified review evidence and completes MergeGate.
        assert orch.get_pending_review_findings("task-p1") == (
            "Unresolved P1 review findings: Null check missing in app.py",
            blocked_sha,
        )


def _init_git_repo(tmp_path: Path) -> tuple[Path, str]:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "feat/p1"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=repo_dir, check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo_dir, sha


def test_pending_review_findings_not_cleared_without_independent_approval(tmp_path: Path) -> None:
    """P1 regression: pending findings must remain when no independent review approved them."""
    repo_dir, blocked_sha = _init_git_repo(tmp_path)
    # Advance the branch to a new commit so watch_and_heal does not short-circuit on blocked_sha.
    (repo_dir / "app.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "new commit"], cwd=repo_dir, check=True, capture_output=True)
    new_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert new_sha != blocked_sha

    with Store(tmp_path / "pending_keep.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, _v1 = store.create_task_with_contract(
            task_id="task-keep",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            risk_class="docs",
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 10, "max_review_fix_rounds": 4},
        )
        orch = TaskOrchestrator(store)
        orch.transition("task-keep", "RUNNING", idempotency_key="run-1", reason="start", actor="owner")
        orch.transition("task-keep", "VERIFYING", idempotency_key="ver-1", reason="verify", actor="owner")
        orch.transition("task-keep", "REVIEWING", idempotency_key="rev-1", reason="review", actor="owner")
        store.update_task_fields("task-keep", head_sha=blocked_sha, pr_number=42)
        orch.transition(
            "task-keep",
            "BLOCKED",
            idempotency_key="blk-1",
            reason="Unresolved P1 review findings: Null check missing in app.py",
            actor="owner",
            updates={
                "blocked_from_status": "REVIEWING",
                "block_reason": "unresolved_p1_findings",
                "block_detail": "Unresolved P1 review findings: Null check missing in app.py",
            },
        )
        retry_res = orch.retry_blocked_review_findings("task-keep", actor="owner")
        v2_contract = store.get_task_contract(str(retry_res["task"]["contract_id"]))
        assert v2_contract is not None

        events = EventBus(store=store)
        quota = QuotaLedger(store)
        sched = Scheduler(store, quota)
        vcs = _FakeVcsForReviewRounds(repo_dir, "feat/p1")
        reviewer_calls = 0

        def _count_review(*_args: Any) -> None:
            nonlocal reviewer_calls
            reviewer_calls += 1

        mgr = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[]),
                "codex": FakeRunner(name="codex", responses=[], on_call=_count_review),
            },
            events,
        )

        # 1. Independent review disabled: pending findings still require independent review; unapproved output fails.
        res_disabled = asyncio.run(
            mgr.watch_and_heal(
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
        assert res_disabled.passed is False
        assert reviewer_calls >= 1
        assert orch.get_pending_review_findings("task-keep") == (
            "Unresolved P1 review findings: Null check missing in app.py",
            blocked_sha,
        )

        # 2. Risk classification does not require independent review (docs-only diff): still NOT cleared.
        docs_dir = tmp_path / "docs_repo"
        docs_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=docs_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=docs_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=docs_dir, check=True)
        (docs_dir / "README.md").write_text("# Docs\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=docs_dir, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=docs_dir, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "-b", "feat/docs"], cwd=docs_dir, check=True, capture_output=True)
        (docs_dir / "README.md").write_text("# Docs\n\nUpdated.\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=docs_dir, check=True)
        subprocess.run(["git", "commit", "-m", "docs update"], cwd=docs_dir, check=True, capture_output=True)
        docs_blocked_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=docs_dir, check=True, capture_output=True, text=True
        ).stdout.strip()
        (docs_dir / "README.md").write_text("# Docs\n\nUpdated again.\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=docs_dir, check=True)
        subprocess.run(["git", "commit", "-m", "docs update 2"], cwd=docs_dir, check=True, capture_output=True)

        store.upsert_phase("p-docs", "plan-1", "Docs phase", "feat/docs", prompt="Update docs.")
        _task_d, _v1_d = store.create_task_with_contract(
            task_id="task-docs",
            phase_id="p-docs",
            plan_id="plan-1",
            title="Update docs",
            branch="feat/docs",
            allowed_globs=["README.md"],
            risk_class="docs",
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 10, "max_review_fix_rounds": 4},
        )
        orch.transition("task-docs", "RUNNING", idempotency_key="run-d1", reason="start", actor="owner")
        orch.transition("task-docs", "VERIFYING", idempotency_key="ver-d1", reason="verify", actor="owner")
        orch.transition("task-docs", "REVIEWING", idempotency_key="rev-d1", reason="review", actor="owner")
        store.update_task_fields("task-docs", head_sha=docs_blocked_sha, pr_number=43)
        orch.transition(
            "task-docs",
            "BLOCKED",
            idempotency_key="blk-d1",
            reason="Unresolved P1 review findings: Broken link in README.md",
            actor="owner",
            updates={
                "blocked_from_status": "REVIEWING",
                "block_reason": "unresolved_p1_findings",
                "block_detail": "Unresolved P1 review findings: Broken link in README.md",
            },
        )
        retry_docs = orch.retry_blocked_review_findings("task-docs", actor="owner")
        v2_docs_contract = store.get_task_contract(str(retry_docs["task"]["contract_id"]))
        assert v2_docs_contract is not None

        vcs_docs = _FakeVcsForReviewRounds(docs_dir, "feat/docs")
        vcs_docs.pr_number = 43
        vcs_docs.add_pr("feat/docs", number=43)
        vcs_docs.list_changed_files = lambda _wt, base="main": ["README.md"]  # type: ignore[method-assign]
        vcs_docs.list_changed_entries = lambda _wt, base="main": [DiffPathEntry(status="M", path="README.md")]  # type: ignore[method-assign]
        mgr_docs = CiPipelineManager(
            vcs_docs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[]),
                "codex": FakeRunner(name="codex", responses=[], on_call=_count_review),
            },
            events,
        )
        res_docs = asyncio.run(
            mgr_docs.watch_and_heal(
                repo="owner/repo",
                local_repo=docs_dir,
                worktree_dir=docs_dir,
                phase_id="p-docs",
                phase_title="Update docs",
                branch="feat/docs",
                pr_number=43,
                initial_engine="agy",
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=v2_docs_contract,
                contributing_providers={"google"},
                risk_class="docs",
                require_independent_reviewer=True,
            )
        )
        assert res_docs.passed is False
        assert reviewer_calls >= 2
        assert orch.get_pending_review_findings("task-docs") == (
            "Unresolved P1 review findings: Broken link in README.md",
            docs_blocked_sha,
        )


def test_persisted_review_fix_rounds_and_contract_limit_classify_as_unresolved_p1(tmp_path: Path) -> None:
    """P1 regression: persisted review_fix_rounds and contract limit must stop as unresolved_p1_findings."""
    repo_dir, _sha = _init_git_repo(tmp_path)
    changes_payload = json.dumps({
        "verdict": "CHANGES",
        "summary": "Still broken",
        "findings": [
            {
                "priority": "P1",
                "kind": "defect",
                "file": "app.py",
                "line": 1,
                "message": "Null check still missing",
            }
        ],
    })

    with Store(tmp_path / "persisted_rounds.db") as store:
        store.migrate()
        _seed_project_plan_phase(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-restart",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            budget={"max_tokens": 120000, "max_usd_est": 0.0, "max_attempts": 4, "max_ci_fix_rounds": 10, "max_review_fix_rounds": 2},
        )
        # Simulate a restart after 2 review-fix rounds were already persisted on the task.
        store.update_task_fields("task-restart", review_fix_rounds=2)

        events = EventBus(store=store)
        quota = QuotaLedger(store)
        sched = Scheduler(store, quota)
        vcs = _FakeVcsForReviewRounds(repo_dir, "feat/p1")
        fixer_calls = 0

        def _count_fix(*_args: Any) -> None:
            nonlocal fixer_calls
            fixer_calls += 1

        mgr = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            sched,
            {
                "agy": FakeRunner(name="agy", responses=[], on_call=_count_fix),
                "codex": FakeRunner(name="codex", responses=[RunnerResult(rc=0, stdout=changes_payload, stderr="")]),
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
                risk=RiskAssessment(level="low", reasons=[]),
                task_contract=contract,
                contributing_providers={"google"},
                max_review_fix_rounds=4,
            )
        )
        assert res.passed is False
        assert res.block_reason == "unresolved_p1_findings"
        assert fixer_calls == 0
