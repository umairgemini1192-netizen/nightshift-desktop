"""Regression tests for s6d review-fix rounds audit."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.pipeline_contracts import DiffPathEntry, MergeGate
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.pipeline_orchestrator import InvalidTransitionError, TaskOrchestrator
from nightshift.engine.verify import RiskAssessment
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store


def _seed_project(store: Store, *, project_id: str = "proj-1", plan_id: str = "plan-1", phase_id: str = "p1") -> None:
    store.create_project(project_id, "DriveLift", "owner/repo", "/tmp/repo")
    store.create_plan(plan_id, project_id, "Plan 1")
    store.upsert_phase(phase_id, plan_id, "Implement feature", "feat/p1", prompt="Write the feature cleanly.")


def test_retry_with_empty_block_detail_blocks_when_no_findings_and_recovers_when_recorded(tmp_path: Path) -> None:
    """When block_detail is empty, retry recovers actual findings from records or keeps the task BLOCKED."""
    with Store(tmp_path / "test.db") as store:
        store.migrate()
        _seed_project(store)
        _task, v1 = store.create_task_with_contract(
            task_id="task-empty-detail",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            risk_class="low_risk",
        )
        orch = TaskOrchestrator(store)
        orch.transition("task-empty-detail", "RUNNING", idempotency_key="k1", reason="start", actor="owner")
        orch.transition("task-empty-detail", "VERIFYING", idempotency_key="k2", reason="verify", actor="owner")
        orch.transition("task-empty-detail", "REVIEWING", idempotency_key="k3", reason="review", actor="owner")
        orch.transition(
            "task-empty-detail",
            "BLOCKED",
            idempotency_key="k4",
            reason="unresolved p1",
            actor="owner",
            updates={
                "blocked_from_status": "REVIEWING",
                "block_reason": "unresolved_p1_findings",
                "block_detail": "",
                "head_sha": "sha-blocked-1",
            },
            allow_unleased=True,
        )

        # Case A: No actual findings anywhere -> task stays BLOCKED.
        with pytest.raises(InvalidTransitionError, match="no confirmed P1 review findings"):
            orch.retry_blocked_review_findings("task-empty-detail", actor="owner")
        still_blocked = store.get_task("task-empty-detail")
        assert still_blocked is not None
        assert still_blocked["status"] == "BLOCKED"
        assert orch.get_pending_review_findings("task-empty-detail") == ("", "")

        # Case B: Actual findings exist in review evidence -> retry recovers them and resumes.
        store.record_evidence(
            task_id="task-empty-detail",
            contract_sha256=str(v1["contract_sha256"]),
            commit_sha="sha-blocked-1",
            kind="review",
            source="review:codex",
            metadata={
                "verdict": "CHANGES",
                "summary": "Null check missing",
                "p1_count": 1,
                "p1_findings": ["app.py:2 Null check missing"],
            },
            verified=False,
            rejection_reason="unresolved_p1_findings",
        )

        res = orch.retry_blocked_review_findings("task-empty-detail", actor="owner")
        assert res["retry_count"] == 1
        assert res["findings_fed"] is True

        findings, blocked_sha = orch.get_pending_review_findings("task-empty-detail")
        assert findings == "Unresolved P1 review findings: app.py:2 Null check missing"
        assert blocked_sha == "sha-blocked-1"

        # Old frozen contract remains untouched; v2 is appended.
        v1_after = store.get_task_contract(str(v1["id"]))
        assert v1_after is not None
        assert v1_after["contract_sha256"] == v1["contract_sha256"]

        # MergeGate must still require independent review even on low_risk.
        gate = MergeGate(require_independent_reviewer=False, autonomous_merge_enabled=True)
        task_after = store.get_task("task-empty-detail")
        assert task_after is not None
        v2 = store.get_task_contract(str(task_after["contract_id"]))
        assert v2 is not None
        auth = gate.authorize_merge(
            task=task_after,
            contract=v2,
            head_sha="sha-new-2",
            expected_base_sha="base-1",
            current_base_sha="base-1",
            has_pending_review_findings=True,
        )
        assert auth.allowed is False
        assert auth.block_reason == "no_independent_reviewer"


def test_review_fix_round_uses_review_round_number_in_commit_message(tmp_path: Path) -> None:
    """_run_review_fix_round labels commits with the review-fix round number, not ci_fix_rounds_used + 1."""
    with Store(tmp_path / "test.db") as store:
        store.migrate()
        _seed_project(store)
        task, contract = store.create_task_with_contract(
            task_id="task-rev-msg",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
        )
        events = EventBus(store=store)
        quota = QuotaLedger(store)
        scheduler = Scheduler(store, quota)
        economics = PipelineEconomics(store)
        vcs = FakeGitGh()
        runners = {
            "codex": FakeRunner("codex", [RunnerResult(rc=0, stdout="fixed", stderr="")]),
        }
        ci = CiPipelineManager(
            vcs,  # type: ignore[arg-type]
            store,
            scheduler,
            runners,
            events,
        )
        recorded_messages: list[str] = []

        def fake_push(wt: Path, branch: str, msg: str, before_push: Any = None) -> tuple[bool, str]:
            recorded_messages.append(msg)
            return True, "ok"

        ci.push_fixer_work = fake_push  # type: ignore[method-assign]
        wt = tmp_path / "wt"
        wt.mkdir()

        _eng, err = asyncio.run(
            ci._run_review_fix_round(
                worktree_dir=wt,
                phase_id="p1",
                branch="feat/p1",
                guardrail_header="GUARDRAIL",
                findings_text="- [P1] Fix null check",
                reviewer_label="claude",
                changed_files=["a.py"],
                round_num=0,
                review_round_num=3,
                active_engine="codex",
                task_id_val=str(task["id"]),
                effective_risk_class=str(contract["risk_class"]),
                allowed_runner_ids={"codex"},
                contributing_engines=["codex"],
                all_contributing_providers={"openai"},
                review_findings=[],
                on_status_change=None,
                before_push=None,
            )
        )
        assert err is None
        assert recorded_messages == ["review fix round 3"]


class _LocalGitVcs(FakeGitGh):
    def __init__(self, repo_dir: Path, branch: str) -> None:
        super().__init__()
        self.repo_dir = repo_dir
        self.branch = branch

    def local_head_sha(self, worktree: Path) -> str:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=worktree, check=True, capture_output=True, text=True
        ).stdout.strip()

    def remote_branch_sha(self, repo_dir: Path, branch: str) -> str:
        return subprocess.run(
            ["git", "rev-parse", branch], cwd=repo_dir, check=True, capture_output=True, text=True
        ).stdout.strip()

    def find_open_pr(self, repo: str, branch: str) -> dict[str, Any]:
        return {"number": 42, "headRefOid": self.local_head_sha(self.repo_dir)}

    def watch_checks(self, repo: str, pr_number: int) -> tuple[bool, str]:
        return True, "ok"

    def get_diff(self, worktree: Path, base: str = "main") -> str:
        return subprocess.run(
            ["git", "diff", f"{base}...HEAD"], cwd=worktree, check=True, capture_output=True, text=True
        ).stdout

    def list_changed_files(self, worktree: Path, base: str = "main") -> list[str]:
        out = subprocess.run(
            ["git", "diff", "--name-only", f"{base}...HEAD"], cwd=worktree, check=True, capture_output=True, text=True
        ).stdout
        return [line.strip() for line in out.splitlines() if line.strip()]

    def list_changed_entries(self, worktree: Path, base: str = "main") -> list[DiffPathEntry]:
        return [DiffPathEntry(status="M", path=p) for p in self.list_changed_files(worktree, base)]


def test_watch_and_heal_empty_blocked_sha_captures_head_and_blocks_unchanged_approval(tmp_path: Path) -> None:
    """When saved blocked_sha is empty, a failed/no-op fixer must not let the unchanged head pass review."""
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
    unchanged_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    reviewer_prompts: list[str] = []

    def _capture_review(prompt: str, _workdir: Path, _model: str | None, _effort: str) -> None:
        reviewer_prompts.append(prompt)

    approve_payload = json.dumps({"verdict": "APPROVE", "summary": "Looks good", "findings": []})

    with Store(tmp_path / "empty_sha.db") as store:
        store.migrate()
        _seed_project(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-empty-sha",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            budget={
                "max_tokens": 120000,
                "max_usd_est": 0.0,
                "max_attempts": 4,
                "max_ci_fix_rounds": 10,
                "max_review_fix_rounds": 1,
            },
        )
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))
        vcs = _LocalGitVcs(repo_dir, "feat/p1")

        # Fixer fails and produces no commit; HEAD stays at unchanged_sha.
        fixer = FakeRunner(name="agy", responses=[RunnerResult(rc=1, stdout="", stderr="failed")])
        reviewer = FakeRunner(
            name="codex",
            responses=[RunnerResult(rc=0, stdout=approve_payload, stderr="")],
            on_call=_capture_review,
        )
        ci = CiPipelineManager(vcs, store, sched, {"agy": fixer, "codex": reviewer}, events)  # type: ignore[arg-type]
        ci.push_fixer_work = lambda *_a, **_kw: (False, "nothing to commit")  # type: ignore[method-assign]

        res = asyncio.run(
            ci.watch_and_heal(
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
                max_review_fix_rounds=1,
                prior_review_findings="Unresolved P1 review findings: Fix null check",
                prior_review_blocked_sha="",
            )
        )
        assert res.passed is False
        assert res.block_reason == "unresolved_p1_findings"
        assert res.checked_sha == unchanged_sha
        assert reviewer_prompts == []


def test_current_run_p1_noop_fixer_does_not_allow_subsequent_reviewer_approval_on_unchanged_head(tmp_path: Path) -> None:
    """When a reviewer reports a P1 in the current run, a no-op fixer must not let a second reviewer approve the same HEAD."""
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
    unchanged_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    p1_payload = json.dumps({
        "verdict": "CHANGES",
        "summary": "Null check missing",
        "findings": [{"priority": "P1", "file": "app.py", "line": 1, "message": "Add null check"}],
    })
    approve_payload = json.dumps({"verdict": "APPROVE", "summary": "Looks good", "findings": []})
    reviewer_calls = 0

    def _count_review(_prompt: str, _workdir: Path, _model: str | None, _effort: str) -> None:
        nonlocal reviewer_calls
        reviewer_calls += 1

    with Store(tmp_path / "current_run_noop.db") as store:
        store.migrate()
        _seed_project(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-current-noop",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            budget={
                "max_tokens": 120000,
                "max_usd_est": 0.0,
                "max_attempts": 4,
                "max_ci_fix_rounds": 10,
                "max_review_fix_rounds": 2,
            },
        )
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))
        vcs = _LocalGitVcs(repo_dir, "feat/p1")

        # Fixer makes no changes (no-op) so HEAD stays unchanged; push_fixer_work returns True.
        fixer = FakeRunner(
            name="agy",
            responses=[
                RunnerResult(rc=0, stdout="no-op 1", stderr=""),
                RunnerResult(rc=0, stdout="no-op 2", stderr=""),
            ],
        )
        reviewer = FakeRunner(
            name="codex",
            responses=[
                RunnerResult(rc=0, stdout=p1_payload, stderr=""),
                RunnerResult(rc=0, stdout=approve_payload, stderr=""),
            ],
            on_call=_count_review,
        )
        ci = CiPipelineManager(vcs, store, sched, {"agy": fixer, "codex": reviewer}, events)  # type: ignore[arg-type]
        ci.push_fixer_work = lambda *_a, **_kw: True  # type: ignore[method-assign]

        res = asyncio.run(
            ci.watch_and_heal(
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
                max_review_fix_rounds=2,
            )
        )
        assert res.passed is False
        assert res.block_reason == "unresolved_p1_findings"
        assert res.checked_sha == unchanged_sha
        # Only the initial review ran; the second APPROVE review was never called on the unchanged HEAD.
        assert reviewer_calls == 1
        saved_pending = json.loads(store.get_setting("task.pending_review_findings.task-current-noop", "{}") or "{}")
        assert saved_pending.get("blocked_sha") == unchanged_sha
        assert "Add null check" in str(saved_pending.get("findings") or "")


def test_current_run_p1_failed_push_stops_without_re_review(tmp_path: Path) -> None:
    """When push_fixer_work returns False after a P1 review fix attempt, watch_and_heal fails closed."""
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
    unchanged_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    p1_payload = json.dumps({
        "verdict": "CHANGES",
        "summary": "Null check missing",
        "findings": [{"priority": "P1", "file": "app.py", "line": 1, "message": "Add null check"}],
    })
    approve_payload = json.dumps({"verdict": "APPROVE", "summary": "Looks good", "findings": []})
    reviewer_calls = 0

    def _count_review(_prompt: str, _workdir: Path, _model: str | None, _effort: str) -> None:
        nonlocal reviewer_calls
        reviewer_calls += 1

    with Store(tmp_path / "current_run_push_fail.db") as store:
        store.migrate()
        _seed_project(store)
        _task, contract = store.create_task_with_contract(
            task_id="task-push-fail",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            allowed_globs=["app.py"],
            budget={
                "max_tokens": 120000,
                "max_usd_est": 0.0,
                "max_attempts": 4,
                "max_ci_fix_rounds": 10,
                "max_review_fix_rounds": 2,
            },
        )
        events = EventBus(store=store)
        sched = Scheduler(store, QuotaLedger(store))
        vcs = _LocalGitVcs(repo_dir, "feat/p1")

        fixer = FakeRunner(name="agy", responses=[RunnerResult(rc=1, stdout="", stderr="push failed")])
        reviewer = FakeRunner(
            name="codex",
            responses=[
                RunnerResult(rc=0, stdout=p1_payload, stderr=""),
                RunnerResult(rc=0, stdout=approve_payload, stderr=""),
            ],
            on_call=_count_review,
        )
        ci = CiPipelineManager(vcs, store, sched, {"agy": fixer, "codex": reviewer}, events)  # type: ignore[arg-type]
        ci.push_fixer_work = lambda *_a, **_kw: False  # type: ignore[method-assign]

        res = asyncio.run(
            ci.watch_and_heal(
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
                max_review_fix_rounds=2,
            )
        )
        assert res.passed is False
        assert res.block_reason == "unresolved_p1_findings"
        assert res.checked_sha == unchanged_sha
        assert reviewer_calls == 1


def test_finding_recovery_matches_blocked_sha_and_ignores_invalid_or_nonblocking_reviews(tmp_path: Path) -> None:
    """_recover_review_findings_locked must ignore older commits and invalid/non-blocking review summaries."""
    with Store(tmp_path / "recover_sha.db") as store:
        store.migrate()
        _seed_project(store)
        _task, v1 = store.create_task_with_contract(
            task_id="task-recover-sha",
            phase_id="p1",
            plan_id="plan-1",
            title="Implement feature",
            branch="feat/p1",
            risk_class="low_risk",
        )
        orch = TaskOrchestrator(store)
        orch.transition("task-recover-sha", "RUNNING", idempotency_key="r1", reason="start", actor="owner")
        orch.transition("task-recover-sha", "VERIFYING", idempotency_key="r2", reason="verify", actor="owner")
        orch.transition("task-recover-sha", "REVIEWING", idempotency_key="r3", reason="review", actor="owner")
        orch.transition(
            "task-recover-sha",
            "BLOCKED",
            idempotency_key="r4",
            reason="unresolved p1",
            actor="owner",
            updates={
                "blocked_from_status": "REVIEWING",
                "block_reason": "unresolved_p1_findings",
                "block_detail": "",
                "head_sha": "sha-current",
            },
            allow_unleased=True,
        )

        # Older commit's blocking review should NOT be recovered for sha-current.
        store.record_evidence(
            task_id="task-recover-sha",
            contract_sha256=str(v1["contract_sha256"]),
            commit_sha="sha-older",
            kind="review",
            source="review:codex",
            metadata={
                "verdict": "CHANGES",
                "summary": "Old commit issue",
                "p1_count": 1,
                "p1_findings": ["old.py:1 Old P1"],
            },
            verified=False,
            rejection_reason="unresolved_p1_findings",
        )
        # Invalid review on sha-current should NOT be recovered.
        store.record_evidence(
            task_id="task-recover-sha",
            contract_sha256=str(v1["contract_sha256"]),
            commit_sha="sha-current",
            kind="review",
            source="review:codex",
            metadata={
                "verdict": "INVALID",
                "summary": "Invalid reviewer JSON",
                "p1_count": 0,
                "p1_findings": [],
                "errors": ["invalid json"],
            },
            verified=False,
            rejection_reason="invalid_review_output",
        )
        # Non-blocking unverified review on sha-current should NOT be recovered.
        store.record_evidence(
            task_id="task-recover-sha",
            contract_sha256=str(v1["contract_sha256"]),
            commit_sha="sha-current",
            kind="review",
            source="review:codex",
            metadata={
                "verdict": "APPROVE",
                "summary": "Non-blocking summary",
                "p1_count": 0,
                "p1_findings": [],
            },
            verified=False,
            rejection_reason="no_independent_reviewer",
        )

        with pytest.raises(InvalidTransitionError, match="no confirmed P1 review findings"):
            orch.retry_blocked_review_findings("task-recover-sha", actor="owner")

        # Now record a confirmed blocking review for sha-current -> recovery succeeds with the real P1.
        store.record_evidence(
            task_id="task-recover-sha",
            contract_sha256=str(v1["contract_sha256"]),
            commit_sha="sha-current",
            kind="review",
            source="review:codex",
            metadata={
                "verdict": "CHANGES",
                "summary": "Current P1 summary",
                "p1_count": 1,
                "p1_findings": ["current.py:5 Fix real P1"],
            },
            verified=False,
            rejection_reason="unresolved_p1_findings",
        )

        res = orch.retry_blocked_review_findings("task-recover-sha", actor="owner")
        assert res["findings_fed"] is True
        findings, blocked_sha = orch.get_pending_review_findings("task-recover-sha")
        assert findings == "Unresolved P1 review findings: current.py:5 Fix real P1"
        assert blocked_sha == "sha-current"
