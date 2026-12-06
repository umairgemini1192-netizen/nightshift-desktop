"""The daily call limit an engine budget really allows is shown, and named when it blocks routing."""

from __future__ import annotations

from pathlib import Path

from nightshift.engine.ci import _actionable_route_reasons
from nightshift.quota.ledger import QuotaLedger
from nightshift.store import Store


def test_allowance_matches_the_budget_check(tmp_path: Path) -> None:
    with Store(tmp_path / "b.db") as store:
        store.migrate()
        quota = QuotaLedger(store)
        budget = '{"weekly_percent": 20, "max_runs_today": 5}'
        assert quota.daily_run_allowance("claude", budget) == {"allowed": 1, "used": 0}
        assert quota.check_budget_cap("claude", budget) is True
        quota.record_usage("claude", "sonnet")
        assert quota.daily_run_allowance("claude", budget) == {"allowed": 1, "used": 1}
        assert quota.check_budget_cap("claude", budget) is False, "1 call allowed and 1 used: blocked"
        assert quota.daily_run_allowance("claude", '{"weekly_percent": 100, "max_runs_today": 5}')["allowed"] == 5
        assert quota.daily_run_allowance("claude", '{"weekly_percent": 30, "max_runs_today": 5}')["allowed"] == 2
        assert quota.check_budget_cap("claude", '{"weekly_percent": 30, "max_runs_today": 5}') is True
        assert quota.daily_run_allowance("claude", "{}")["allowed"] is None


def test_router_names_the_daily_limit(tmp_path: Path) -> None:
    from nightshift.engine.router import Router

    with Store(tmp_path / "r.db") as store:
        store.migrate()
        quota = QuotaLedger(store)
        quota.record_usage("claude", "sonnet")
        router = Router.__new__(Router)
        router.quota_ledger = quota
        reason = router._budget_limit_reason("claude", '{"weekly_percent": 20, "max_runs_today": 5}')
        assert reason == "claude used its daily limit (1 call, 1 used today); raise it on the Engines page"


def test_parked_card_keeps_only_the_blockers_the_owner_can_act_on() -> None:
    reason = (
        "No eligible engine for reviewer/high_risk (agy-gemini-4-hydrogen: not in allowed ladder; "
        "claude: claude used its daily limit (1 call, 1 used today); raise it on the Engines page; "
        "codex: not in allowed ladder; gemini: gemini is disabled by owner)"
    )
    assert _actionable_route_reasons(reason) == (
        "claude: claude used its daily limit (1 call, 1 used today); raise it on the Engines page"
    )
