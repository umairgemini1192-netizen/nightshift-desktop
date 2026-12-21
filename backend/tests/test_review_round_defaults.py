"""Regression coverage for review-fix round defaults and frozen contracts."""

import inspect
import json
from pathlib import Path
from unittest.mock import patch

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.pipeline_contracts import verify_contract_integrity
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine
from nightshift.store import Store


def _setup(store: Store, tmp_path: Path, phases: list[str]) -> None:
    store.create_project("project", "Project", "o/r", str(tmp_path))
    store.create_plan("plan", "project", "Plan")
    for phase in phases:
        store.upsert_phase(phase, "plan", phase, f"feat/{phase}")


def test_ci_review_fix_default_is_ten() -> None:
    parameter = inspect.signature(CiPipelineManager.watch_and_heal).parameters["max_review_fix_rounds"]
    assert parameter.default == 10


def test_economics_default_and_explicit_limit(tmp_path: Path) -> None:
    with Store(tmp_path / "budget.db") as store:
        store.migrate()
        _setup(store, tmp_path, ["phase"])
        task, contract = store.create_task_with_contract(
            task_id="task", phase_id="phase", plan_id="plan", title="Task", branch="feat/task"
        )
        economics = PipelineEconomics(store)
        for limit, rounds, expected in [(None, 9, True), (None, 10, False), (2, 2, False)]:
            budget = {} if limit is None else {"max_review_fix_rounds": limit}
            with patch.object(store, "get_task", return_value={**task, "review_fix_rounds": rounds}), patch.object(
                store, "get_task_contract", return_value={**contract, "budget_json": json.dumps(budget)}
            ):
                assert economics.check_hard_budgets(task_id="task", role="review_fixer").allowed is expected


def test_new_contract_freezes_default_and_preserves_explicit_limit(tmp_path: Path) -> None:
    with Store(tmp_path / "new.db") as store:
        store.migrate()
        _setup(store, tmp_path, ["default", "partial", "explicit"])
        for suffix, budget, expected in [("default", None, 10), ("partial", {"max_attempts": 3}, 10),
                                         ("explicit", {"max_review_fix_rounds": 2}, 2)]:
            task, contract = store.create_task_with_contract(
                task_id=suffix, phase_id=suffix, plan_id="plan", title=suffix, branch=f"feat/{suffix}", budget=budget
            )
            assert json.loads(contract["budget_json"])["max_review_fix_rounds"] == expected
            assert json.loads(contract["canonical_json"])["budget"]["max_review_fix_rounds"] == expected
            assert verify_contract_integrity(contract, task["contract_sha256"])[0]


def test_existing_frozen_contract_is_untouched_on_resume(tmp_path: Path) -> None:
    with Store(tmp_path / "existing.db") as store:
        store.migrate()
        _setup(store, tmp_path, ["phase"])
        task, before = store.create_task_with_contract(
            task_id="task-phase", phase_id="phase", plan_id="plan", title="Old", branch="feat/old",
            budget={"max_review_fix_rounds": 2},
        )
        engine = object.__new__(EngineStateMachine)
        engine.store = store
        resumed, after = engine._ensure_pipeline_task(
            None, PhaseDefinition(id="phase", title="Old", branch="feat/old"), "plan"
        )
        assert after == before == store.get_task_contract(task["contract_id"])
        assert resumed["contract_sha256"] == task["contract_sha256"]
        assert verify_contract_integrity(after, task["contract_sha256"])[0]
