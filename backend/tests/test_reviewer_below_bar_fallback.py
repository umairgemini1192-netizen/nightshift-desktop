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


def _phase(phase_id: str = "w1") -> PhaseDefinition:
    return PhaseDefinition(id=phase_id, title="Phase", branch=f"feat/{phase_id}")


def test_every_reviewer_wait_reason_is_not_a_failure(tmp_path: Path) -> None:
    assert REVIEWER_WAIT_BLOCK_REASONS == {"no_independent_reviewer", "codex_review_required", "no_look_reviewer"}
    for reason in sorted(REVIEWER_WAIT_BLOCK_REASONS):
        with _store(tmp_path / reason) as store:
            engine = _engine(store)
            phase = _phase()
            engine._note_park_cause(phase, reason)
            assert engine._parked_waiting_for_reviewer(phase) is True, reason


def test_real_failures_still_count(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        engine = _engine(store)
        phase = _phase("f1")
        for reason in ("diff_guard_failed", "review_rejected", "ci_failed", ""):
            engine._note_park_cause(phase, reason)
            assert engine._parked_waiting_for_reviewer(phase) is False, reason
        assert engine._parked_waiting_for_reviewer(_phase("never-parked")) is False


def test_a_later_real_failure_replaces_an_earlier_reviewer_wait(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        engine = _engine(store)
        phase = _phase("s1")
        engine._note_park_cause(phase, "no_independent_reviewer")
        assert engine._parked_waiting_for_reviewer(phase) is True
        engine._note_park_cause(phase, "diff_guard_failed")  # the retry failed for a real reason
        assert engine._parked_waiting_for_reviewer(phase) is False


def test_the_real_codex_wait_wording_does_not_matter(tmp_path: Path) -> None:
    """The cause comes from the block reason, not from the park message, so any wording is covered."""
    with _store(tmp_path) as store:
        engine = _engine(store)
        phase = _phase("c1")
        engine._note_park_cause(phase, "codex_review_required")
        assert engine._parked_waiting_for_reviewer(phase) is True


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
        number, body, repo = vcs.pr_comments[0]
        assert number == 7 and repo == "o/r"
        assert "below the usual reliability bar" in body and "claude (60%)" in body
        assert "is being done by claude" in body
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


def test_breaker_still_trips_on_three_counted_parks() -> None:
    breaker = CircuitBreaker()
    for _ in range(3):
        breaker.record_phase_result(parked=True)
    assert breaker.is_tripped


def test_comment_on_pr_runs_gh_safely(monkeypatch) -> None:
    from nightshift.engine import vcs as vcs_module

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return 0, "", "", False

    monkeypatch.setattr(vcs_module, "run_subprocess_with_timeout", fake_run)
    client = vcs_module.SubprocessGitGh()
    assert client.comment_on_pr("o/r", 7, "hello; rm -rf /") is True
    assert calls[0][:3] == ["gh", "pr", "comment"]
    assert calls[0][-2:] == ["--", "7"]  # the number is after --, and the body is one argument
    assert "hello; rm -rf /" in calls[0]

    assert client.comment_on_pr("o/r", 0, "x") is False
    assert client.comment_on_pr("o/r", -3, "x") is False
    assert client.comment_on_pr("o/r", "7; x", "x") is False  # type: ignore[arg-type]
    assert len(calls) == 1  # refused numbers never reach gh

    monkeypatch.setattr(vcs_module, "run_subprocess_with_timeout", lambda cmd, **k: (1, "", "not found", False))
    assert client.comment_on_pr("o/r", 7, "x") is False

    def boom(cmd, **k):
        raise OSError("gh missing")

    monkeypatch.setattr(vcs_module, "run_subprocess_with_timeout", boom)
    assert client.comment_on_pr("o/r", 7, "x") is False


def test_a_failed_post_is_retried_on_the_next_try(tmp_path: Path) -> None:
    from nightshift.engine.ci import CiPipelineManager
    from nightshift.engine.scheduler import Scheduler

    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        results = iter([False, True])
        vcs.comment_on_pr = lambda repo, n, body: next(results)  # type: ignore[method-assign]
        ci = CiPipelineManager(vcs, store, Scheduler(store, QuotaLedger(store)), runners={})
        ci.last_reviewer_below_bar = "note"
        ci._note_reviewer_below_bar("o/r", 7, "sha1", "claude")  # refused: not remembered
        ci._note_reviewer_below_bar("o/r", 7, "sha1", "claude")  # retried and accepted
        ci._note_reviewer_below_bar("o/r", 7, "sha1", "claude")  # now remembered: no third call
        assert next(results, "done") == "done"
