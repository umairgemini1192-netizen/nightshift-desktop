"""Issue #96: a task that needs an independent Codex review never routes Codex as coder or fixer."""

from __future__ import annotations

from pathlib import Path

from nightshift.engine.router import Router, required_review_providers
from nightshift.engine.scheduler import Scheduler
from nightshift.quota.ledger import QuotaLedger
from nightshift.store import Store

AGY = "agy-gemini-4-hydrogen"


def _store(tmp_path: Path, *, require_codex: bool = True) -> Store:
    store = Store(tmp_path / "ns.db")
    store.migrate()
    store.create_project("proj", "P", "o/r", str(tmp_path))
    store.create_plan("plan", "proj", "Plan")
    store.upsert_phase("p1", "plan", "Phase", "feat/p1")
    store.create_task_with_contract(task_id="t1", phase_id="p1", plan_id="plan", title="T", branch="feat/p1")
    store.update_task_fields("t1", require_codex_review=1 if require_codex else 0)
    return store


def _router(store: Store) -> Router:
    router = Router(store, QuotaLedger(store))
    router.is_engine_installed = lambda _runner: True  # type: ignore[method-assign]
    return router


def _scheduler(store: Store) -> Scheduler:
    sched = Scheduler(store, QuotaLedger(store))
    sched.is_engine_available = lambda engine, model="": True  # type: ignore[method-assign]
    sched.router.is_engine_installed = lambda _runner: True  # type: ignore[method-assign]
    return sched


def test_required_review_providers_reads_the_task_flag(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        assert required_review_providers(store.get_task("t1")) == {"openai"}
        store.update_task_fields("t1", require_codex_review=0)
        assert required_review_providers(store.get_task("t1")) == set()
        assert required_review_providers(None) == set()


def test_router_never_gives_a_reserved_provider_a_branch_writing_role(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        router = _router(store)
        for role in ("coder", "fixer", "review_fixer"):
            pinned = router.route_pipeline_task(
                role=role, risk_class="business_logic", owner_override="codex",
                free_only_mode=True, reserved_providers={"openai"},
            )
            assert pinned.blocked, role
            assert "reserved for the required independent review" in pinned.reason
            auto = router.route_pipeline_task(
                role=role, risk_class="business_logic", free_only_mode=True,
                allowed_engines={"codex", AGY}, reserved_providers={"openai"},
            )
            assert not auto.blocked and auto.provider != "openai", role
        # Only Codex allowed: blocked, and the reason names the role and the reservation.
        only_codex = router.route_pipeline_task(
            role="coder", risk_class="business_logic", free_only_mode=True,
            allowed_engines={"codex"}, reserved_providers={"openai"},
        )
        assert only_codex.blocked
        assert "reserved" in only_codex.excluded_reasons["codex"]
        assert "coder" in only_codex.excluded_reasons["codex"]


def test_reservation_leaves_review_and_triage_alone(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        router = _router(store)
        review = router.route_pipeline_task(
            role="reviewer", risk_class="business_logic", contributing_providers={"google"},
            owner_override="codex", free_only_mode=True, reserved_providers={"openai"},
        )
        assert not review.blocked and review.chosen_id == "codex"
        triage = router.route_pipeline_task(
            role="triage", risk_class="business_logic", allowed_engines={"codex"},
            free_only_mode=True, reserved_providers={"openai"},
        )
        assert not triage.blocked and triage.chosen_id == "codex"


def test_scheduler_reserves_codex_for_coders_and_fixers_when_review_is_required(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        sched = _scheduler(store)
        for role, kind in (("coder", "implement"), ("fixer", "fix_ci"), ("review_fixer", "fix_ci")):
            choice = sched.select_engine(
                "p1", kind, task_id="t1", role=role, allowed_engines={"codex", AGY},
                enforce_pipeline_safeguards=True,
            )
            assert choice is not None and not choice.engine.startswith("codex"), role
            # When Antigravity is out (quota failover), Codex steps in rather than stopping the work,
            # and the reason says another independent AI will review.
            failover = sched.select_engine(
                "p1", kind, current_engine="agy", exclude_engines={"agy", AGY}, task_id="t1", role=role,
                allowed_engines={"codex", AGY}, enforce_pipeline_safeguards=True,
            )
            assert failover is not None and failover.engine.startswith("codex"), role
            assert "another independent AI will review" in failover.reason


def test_owner_pin_to_codex_is_honoured_even_when_codex_review_is_preferred(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        sched = _scheduler(store)
        store.upsert_phase_assignment("p1", override_engine="codex")
        choice = sched.select_engine(
            "p1", "implement", task_id="t1", role="coder", allowed_engines={"codex", AGY},
            enforce_pipeline_safeguards=True,
        )
        assert choice is not None and choice.engine == "codex"


def test_claude_code_may_review_under_free_only_mode_but_not_code(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        router = _router(store)
        review = router.route_pipeline_task(
            role="reviewer", risk_class="business_logic", contributing_providers={"openai", "google"},
            free_only_mode=True,
        )
        assert not review.blocked and review.chosen_id == "claude"
        code = router.route_pipeline_task(
            role="coder", risk_class="business_logic", owner_override="claude", free_only_mode=True,
        )
        assert code.blocked and "free_only_mode" in code.reason


def test_scheduler_allows_codex_to_code_when_no_codex_review_is_required(tmp_path: Path) -> None:
    with _store(tmp_path, require_codex=False) as store:
        sched = _scheduler(store)
        choice = sched.select_engine(
            "p1", "implement", task_id="t1", role="coder", allowed_engines={"codex"},
            enforce_pipeline_safeguards=True,
        )
        assert choice is not None and choice.engine == "codex"


def test_phase_setting_wins_over_the_task_flag(tmp_path: Path) -> None:
    """Turning the Codex review off in Plan Builder (phase) takes effect for an existing task."""
    with _store(tmp_path) as store:
        task = store.get_task("t1")
        assert required_review_providers(task, {"require_codex_review": 0}) == set()
        assert required_review_providers({"require_codex_review": 0}, {"require_codex_review": 1}) == {"openai"}
        assert required_review_providers(task, {}) == {"openai"}


def test_claude_code_review_counts_no_paid_spend(tmp_path: Path) -> None:
    from nightshift.engine.pipeline_economics import compute_entry_paid_api_cost_usd_est

    with _store(tmp_path) as store:
        review = {"role": "reviewer", "engine_id": "claude", "est_token_cost_usd": 0.23}
        assert compute_entry_paid_api_cost_usd_est(review, store) == 0.0
        code = {"role": "coder", "engine_id": "claude", "est_token_cost_usd": 0.23}
        assert compute_entry_paid_api_cost_usd_est(code, store) == 0.23
