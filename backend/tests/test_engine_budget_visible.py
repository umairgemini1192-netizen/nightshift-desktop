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


def test_unloaded_reviewer_at_its_cap_is_named(tmp_path: Path) -> None:
    """Codex wrote the branch; Claude is at its daily cap, so it is never loaded as a runner.
    The parked card must still say Claude's budget is the blocker."""
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.scheduler import Scheduler
    from nightshift.engine.vcs import FakeGitGh
    from nightshift.runners.fake import FakeRunner

    with Store(tmp_path / "rev.db") as store:
        store.migrate()
        store.upsert_engine("claude", "claude", "sonnet", budget_json='{"weekly_percent": 20, "max_runs_today": 5}')
        quota = QuotaLedger(store)
        quota.record_usage("claude", "sonnet")
        ci = CiPipelineManager(FakeGitGh(), store, Scheduler(store, quota), {"codex": FakeRunner.success("codex")})
        name, runner = ci.select_reviewer("codex", contributing_providers={"openai", "google"}, risk_class="high_risk")
        assert name is None and runner is None
        assert "claude: claude used its daily limit (1 call, 1 used today)" in ci.last_reviewer_block


def test_engines_list_shows_the_stricter_runner_wide_cap(tmp_path: Path) -> None:
    from nightshift.bridge import BridgeAPI
    from nightshift.events import EventBus
    from nightshift.modules.registry import ModuleRegistry

    with Store(tmp_path / "list.db") as store:
        store.migrate()
        store.upsert_engine("claude", "claude", "sonnet", budget_json='{"weekly_percent": 100, "max_runs_today": 5}')
        store.upsert_engine("claude-any", "claude", "", budget_json='{"weekly_percent": 20, "max_runs_today": 5}')
        bridge = BridgeAPI(store, EventBus(), ModuleRegistry())
        rows = {e["id"]: e for e in bridge.call("engines.list")["data"]}
        assert rows["claude"]["runsAllowedToday"] == 1, "the runner-wide row allows 1, so 1 applies"
        assert rows["claude"]["runnerCapAllowedToday"] == 1
        assert rows["claude"]["runsUsedToday"] == 0


def test_token_budget_and_zero_percent_are_named_correctly(tmp_path: Path) -> None:
    from nightshift.engine.router import Router

    with Store(tmp_path / "t.db") as store:
        store.migrate()
        quota = QuotaLedger(store)
        router = Router.__new__(Router)
        router.quota_ledger = quota
        quota.record_usage("claude", "sonnet", tokens_in=600, tokens_out=600)
        both = '{"weekly_percent": 100, "max_runs_today": 5, "max_tokens_today": 1000}'
        assert quota.check_budget_cap("claude", both) is False
        assert router._budget_limit_reason("claude", both) == (
            "claude reached its token budget for today; raise it on the Engines page"
        ), "1 of 5 calls used: the token budget is what blocked it"
        zero = '{"weekly_percent": 0}'
        assert quota.check_budget_cap("claude", zero) is False
        assert quota.daily_run_allowance("claude", zero)["allowed"] == 0, "0% allows no calls, even with no run cap"


def test_blocker_is_named_with_no_runner_loaded(tmp_path: Path) -> None:
    """After a restart that resumes an open PR, no runner is loaded; the card still names Claude's cap."""
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.scheduler import Scheduler
    from nightshift.engine.vcs import FakeGitGh

    with Store(tmp_path / "empty.db") as store:
        store.migrate()
        store.upsert_engine("claude", "claude", "sonnet", budget_json='{"weekly_percent": 20, "max_runs_today": 5}')
        quota = QuotaLedger(store)
        quota.record_usage("claude", "sonnet")
        ci = CiPipelineManager(FakeGitGh(), store, Scheduler(store, quota), {})
        name, runner = ci.select_reviewer("codex", contributing_providers={"openai", "google"}, risk_class="high_risk")
        assert name is None and runner is None
        assert "claude: claude used its daily limit (1 call, 1 used today)" in ci.last_reviewer_block
