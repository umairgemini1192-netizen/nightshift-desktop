"""Regression tests for s6d review-fix rounds audit."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.pipeline_contracts import MergeGate
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.pipeline_orchestrator import TaskOrchestrator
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


def test_retry_with_empty_block_detail_still_records_pending_findings_and_requires_review(tmp_path: Path) -> None:
    """Even if block_detail is empty, retrying unresolved_p1_findings keeps pending_review_findings set."""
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

        res = orch.retry_blocked_review_findings("task-empty-detail", actor="owner")
        assert res["retry_count"] == 1
        assert res["findings_fed"] is False

        findings, blocked_sha = orch.get_pending_review_findings("task-empty-detail")
        assert findings != ""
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
