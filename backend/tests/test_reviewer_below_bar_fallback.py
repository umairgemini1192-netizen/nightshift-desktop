"""A reviewer is never refused only because no independent engine reaches the reliability bar.

Writing roles keep the hard block. A governance or high-risk review falls back to the best engine that
did not write the branch, says so, and a park that only waits for a reviewer never trips the circuit breaker.
"""

from __future__ import annotations

from pathlib import Path

from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.router import Router
from nightshift.engine.scheduler import CircuitBreaker
from nightshift.engine.state_machine import REVIEWER_WAIT_BLOCK_REASONS, EngineStateMachine
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.store import Store

CLAUDE_MODEL = "claude-3-7-sonnet"


def _router(store: Store) -> Router:
    router = Router(store, QuotaLedger(store))
    router.is_engine_installed = lambda _runner: True  # type: ignore[method-assign]
    return router


def _score(store: Store, role: str, accepted: int, total: int = 5, risk: str = "governance") -> None:
    store.upsert_model_score(
        engine_id="claude", model=CLAUDE_MODEL, role=role, risk_class=risk,
        sample_tasks=total, accepted_tasks=accepted, total_attempts=total, regression_count=0,
        avg_retries=0.0, avg_turnaround_min=1.0, total_cost_usd_est=0.0, cost_per_accepted_usd_est=0.0,
        benchmark_graduated=False,
    )


def _store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "ns.db")
    store.migrate()
    return store


AUTHORS = {"google", "openai"}  # agy/Gemini and Codex wrote the branch; only Claude is independent


def test_reviewer_falls_back_below_the_bar_and_says_so(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        _score(store, "reviewer", accepted=3)  # 60%, under the 90% governance bar
        route = _router(store).route_pipeline_task(
            role="reviewer", risk_class="governance", contributing_providers=AUTHORS,
        )
        assert not route.blocked, route.reason
        assert route.chosen_id == "claude"
        assert route.below_reliability_bar is True
        assert "did not write this branch" in route.warning
        assert "60%" in route.warning


def test_reviewer_fallback_never_picks_an_author(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        _score(store, "reviewer", accepted=3)
        route = _router(store).route_pipeline_task(
            role="reviewer", risk_class="governance", contributing_providers=AUTHORS | {"anthropic"},
        )
        assert route.blocked, route.reason  # google, openai and anthropic all wrote it: nobody independent is left
        assert route.below_reliability_bar is False
        assert route.chosen_id == ""

        # Only google and openai wrote it: the chosen reviewer is never one of them.
        only_two = _router(store).route_pipeline_task(
            role="reviewer", risk_class="governance", contributing_providers=AUTHORS,
        )
        assert only_two.provider not in AUTHORS


def test_a_reviewer_above_the_bar_is_not_flagged(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        _score(store, "reviewer", accepted=5)  # 100%
        route = _router(store).route_pipeline_task(
            role="reviewer", risk_class="governance", contributing_providers=AUTHORS,
        )
        assert not route.blocked
        assert route.chosen_id == "claude"
        assert route.below_reliability_bar is False


def test_writing_roles_still_block_below_the_bar(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        store.upsert_model_score(
            engine_id="agy-gemini-4-hydrogen", model="gemini-4-hydrogen", role="coder", risk_class="governance",
            sample_tasks=5, accepted_tasks=3, total_attempts=5, regression_count=0,
            avg_retries=0.0, avg_turnaround_min=1.0, total_cost_usd_est=0.0, cost_per_accepted_usd_est=0.0,
            benchmark_graduated=False,
        )
        route = _router(store).route_pipeline_task(
            role="coder", risk_class="governance", allowed_engines={"agy-gemini-4-hydrogen"},
        )
        assert route.blocked
        assert "reliability threshold" in route.reason


def _engine(store: Store) -> EngineStateMachine:
    return EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=FakeGitGh(), runners={})


def _park_task(
    store: Store, phase_id: str, branch: str, block_reason: str,
    parked_reason: str = "No independent reviewer is available for this exact head",
) -> PhaseDefinition:
    store.create_project("proj", "P", "o/r", "/tmp")
    store.create_plan("plan", "proj", "Plan")
    store.upsert_phase(phase_id, "plan", "Phase", branch)
    store.create_task_with_contract(task_id=f"task-{phase_id}", phase_id=phase_id, plan_id="plan", title="T", branch=branch)
    with store._conn:
        store._conn.execute(
            "UPDATE tasks SET status = 'BLOCKED', block_reason = ? WHERE id = ?", (block_reason, f"task-{phase_id}"),
        )
    store.park_phase(phase_id, reason=parked_reason, next_step="Wait for a reviewer")
    return PhaseDefinition(id=phase_id, title="Phase", branch=branch)


def test_every_reviewer_wait_reason_is_not_a_failure(tmp_path: Path) -> None:
    assert REVIEWER_WAIT_BLOCK_REASONS == {"no_independent_reviewer", "codex_review_required", "no_look_reviewer"}
    for reason in sorted(REVIEWER_WAIT_BLOCK_REASONS):
        with _store(tmp_path / reason) as store:
            engine = _engine(store)
            phase = _park_task(store, "w1", "feat/w1", reason)
            assert engine._parked_waiting_for_reviewer(phase) is True, reason


def test_a_stale_reviewer_block_cannot_hide_a_new_failure(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        engine = _engine(store)
        phase = _park_task(
            store, "s1", "feat/s1", "no_independent_reviewer", parked_reason="Diff guard failed: files outside the allowed list",
        )
        assert engine._parked_waiting_for_reviewer(phase) is False


def test_the_below_bar_note_is_posted_once_per_head(tmp_path: Path) -> None:
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.scheduler import Scheduler

    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        ci = CiPipelineManager(vcs, store, Scheduler(store, QuotaLedger(store)), runners={})
        ci.last_reviewer_below_bar = "No independent engine reached 90%; claude (60%) reviews instead."
        ci._note_reviewer_below_bar("o/r", 7, "sha1", "claude")
        ci._note_reviewer_below_bar("o/r", 7, "sha1", "claude")  # same head: no second comment
        assert len(vcs.pr_comments) == 1
        number, body = vcs.pr_comments[0]
        assert number == 7 and "below the usual reliability bar" in body and "claude (60%)" in body
        ci._note_reviewer_below_bar("o/r", 7, "sha2", "claude")  # a new head gets its own note
        assert len(vcs.pr_comments) == 2
        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert kinds.count("review.below_bar") == 2


def test_no_note_when_the_reviewer_is_above_the_bar(tmp_path: Path) -> None:
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.scheduler import Scheduler

    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        ci = CiPipelineManager(vcs, store, Scheduler(store, QuotaLedger(store)), runners={})
        ci._note_reviewer_below_bar("o/r", 7, "sha1", "claude")
        assert not getattr(vcs, "pr_comments", [])


def test_real_failures_still_count(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        engine = _engine(store)
        phase = _park_task(store, "f1", "feat/f1", "diff_guard_failed")
        assert engine._parked_waiting_for_reviewer(phase) is False
        assert engine._parked_waiting_for_reviewer(PhaseDefinition(id="none", title="x", branch="feat/none")) is False


def test_breaker_still_trips_on_three_counted_parks() -> None:
    breaker = CircuitBreaker()
    for _ in range(3):
        breaker.record_phase_result(parked=True)
    assert breaker.is_tripped
