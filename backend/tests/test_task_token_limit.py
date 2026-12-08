"""The stock 120k per-task token budget is raised by a setting; explicit tighter budgets are kept."""

from __future__ import annotations

from pathlib import Path

from nightshift.engine.pipeline_economics import PipelineEconomics
from tests.test_p8f_triage_economics_routing import _make_store_with_task


def _spend(econ: PipelineEconomics, task_id: str, tokens: int) -> None:
    econ.record_ledger_event(
        task_id=task_id,
        role="coder",
        engine_id="agy",
        model="gemini",
        risk_class="business_logic",
        tokens_in=tokens,
        tokens_out=0,
        est_token_cost_usd=0.0,
        outcome="retry",
        recompute=False,
    )


def _check(econ: PipelineEconomics, task_id: str):
    return econ.check_hard_budgets(task_id=task_id, engine_id="agy", runner="agy", cost_tier="standard")


def test_stock_budget_gets_the_raised_limit(tmp_path: Path) -> None:
    store, _ = _make_store_with_task(tmp_path, task_id="t-stock", budget={"max_tokens": 120000, "max_attempts": 4})
    econ = PipelineEconomics(store)
    _spend(econ, "t-stock", 133_278)
    assert _check(econ, "t-stock").allowed
    _spend(econ, "t-stock", 300_000)
    blocked = _check(econ, "t-stock")
    assert not blocked.allowed and "400,000" in blocked.reason


def test_setting_changes_the_limit_and_cannot_lower_it_below_stock(tmp_path: Path) -> None:
    store, _ = _make_store_with_task(tmp_path, task_id="t-set", budget={"max_tokens": 120000})
    econ = PipelineEconomics(store)
    store.set_setting("budget.taskTokenLimit", "200000")
    assert econ.get_task_token_limit() == 200_000
    store.set_setting("budget.taskTokenLimit", "5")
    assert econ.get_task_token_limit() == 120_000
    store.set_setting("budget.taskTokenLimit", "garbage")
    assert econ.get_task_token_limit() == 400_000


def test_explicit_tighter_budget_is_never_raised(tmp_path: Path) -> None:
    store, _ = _make_store_with_task(tmp_path, task_id="t-tight", budget={"max_tokens": 10000})
    econ = PipelineEconomics(store)
    _spend(econ, "t-tight", 11_000)
    assert not _check(econ, "t-tight").allowed
