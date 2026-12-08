"""The wider classifier must not change anything the old rules already decided."""

from __future__ import annotations

from pathlib import Path

import pytest

from nightshift import ledger
from nightshift.engine import state_machine
from nightshift.events import Event, EventBus
from nightshift.ledger import classify_error, classify_errors, record_run_lesson_occurrences
from nightshift.lessons import ERROR_TAXONOMY, LessonsLibrary
from nightshift.store import Store


def _old_classify(value: str, source: str = "") -> str:
    """The classifier exactly as it was before the incident log."""
    normalized = value.strip().casefold().replace(".", "_").replace("-", "_").replace(" ", "_")
    for category, aliases in ledger._ERROR_ALIASES.items():
        if normalized in aliases:
            return category
    if source == "guard" and normalized:
        return "gate_blocked"
    return "unclassified"


LIVE_VALUES = [
    "phase.parked", "task.recovered", "token_optimizer.warning", "routing.conflict", "preflight.backoff",
    "circuit_breaker.tripped", "digest.failed", "no_independent_reviewer", "owner_pause", "quota.exhausted",
    "no_deleted_tests", "outside_allowed_globs", "assertion_relaxation", "no_weakened_ci", "branch_protection.missing",
    "governance_split_required", "evidence:missing_required_job", "suspicious_zero_duration_check", "",
    "PR lookup ambiguous due to API error: gh pr list failed for feat/x",
    "Independent review output invalid: Reviewer output is not valid JSON matching the required schema",
    "CI evidence rejected (missing_required_job): Required CI job 'desktop-gates' was not found",
    "Risk class 'high_risk' requires explicit owner approval for commit 533505d.",
]


@pytest.mark.parametrize("source", ["", "event", "guard", "outcome", "transition", "block_reason"])
def test_nothing_classified_before_changes_category(source: str) -> None:
    corpus = [a for aliases in ledger._ERROR_ALIASES.values() for a in aliases] + LIVE_VALUES + ["random words", "TIMEOUT", "Timed Out"]
    for value in corpus:
        before = _old_classify(value, source)
        if before != "unclassified":
            assert classify_error(value, source=source) == before, (value, source)
            assert classify_error(value, source=source, detail="no eligible engine independent reviewer") == before


def test_every_old_alias_keeps_its_category() -> None:
    for category, aliases in ledger._ERROR_ALIASES.items():
        for alias in aliases:
            assert classify_error(alias) == category


def test_new_rules_do_not_overlap_the_old_aliases() -> None:
    old = {a for aliases in ledger._ERROR_ALIASES.values() for a in aliases}
    new = {a for table in (ledger._SPECIFIC_ALIASES, ledger._GENERIC_ALIASES) for aliases in table.values() for a in aliases}
    assert not old & new
    assert set(ledger._ERROR_ALIASES) <= set(ERROR_TAXONOMY)
    for category in list(ledger._SPECIFIC_ALIASES) + list(ledger._GENERIC_ALIASES) + [c for c, _ in ledger._TEXT_RULES]:
        assert category in ERROR_TAXONOMY


def test_guard_rule_still_wins_over_new_rules() -> None:
    assert classify_error("no_independent_reviewer", source="guard") == "gate_blocked"
    assert classify_error("anything_new", source="guard") == "gate_blocked"
    assert classify_error("", source="guard") == "unclassified"


@pytest.mark.parametrize(
    "value,detail,expected",
    [
        ("phase.parked", "Parked X: No eligible engine available: cooldown", "quota"),
        ("phase.parked", "Parked X: Pre-flight failed: git ls-remote", "internet"),
        ("phase.parked", "Parked X: No independent reviewer is available for this exact head", "gate_blocked"),
        ("phase.parked", "Parked X: something else entirely", "parked"),
        ("task.recovered", "Recovered orphaned task t after previous worker exit.", "recovery"),
        ("circuit_breaker.tripped", "", "circuit_breaker"),
        ("routing.conflict", "", "configuration"),
        ("no_independent_reviewer", "", "gate_blocked"),
        ("invalid_review_output", "", "invalid_output"),
        ("Independent review output invalid: Reviewer output is not valid JSON", "", "invalid_output"),
        ("unknown.problem", "", "unclassified"),
    ],
)
def test_newly_classified_values(value: str, detail: str, expected: str) -> None:
    assert classify_error(value, source="event", detail=detail) == expected


def test_detail_only_comes_from_event_text() -> None:
    records = [
        {"source": "event", "value": "phase.parked", "record": {"plain_text": "Parked X: No eligible engine"}},
        {"source": "transition", "value": "owner_pause", "record": {"plain_text": "No eligible engine"}},
    ]
    result = classify_errors(records)
    assert [r["error_type"] for r in result["classified"]] == ["quota"]
    assert [r["value"] for r in result["unclassified"]] == ["owner_pause"]


def test_repeat_mistake_rate_is_unchanged_by_the_wider_classifier(tmp_path: Path) -> None:
    stamp = lambda n: f"2026-11-30T00:00:{n:02d}+00:00"  # noqa: E731
    with Store(tmp_path / "rate.db") as store:
        store.migrate()
        with store.connection:
            store.connection.execute("INSERT INTO projects (id,name,repo,local_path,created_at,updated_at) VALUES ('p','P','r','x',?,?)", (stamp(0), stamp(0)))
            store.connection.execute("INSERT INTO plans (id,project_id,title,created_at,updated_at) VALUES ('plan','p','Plan',?,?)", (stamp(0), stamp(0)))
            store.connection.execute("INSERT INTO phases (id,plan_id,title,branch) VALUES ('phase','plan','Phase','branch')")
        library = LessonsLibrary(store)
        library.add(id="t", kind="lesson", text="Avoid timeouts", tags={"error_type": ["timeout"]}, replay={"x": 1}, created_at=stamp(0))
        bus = EventBus(store)
        start = bus.emit(Event(kind="run.started", plain_text="run.started", phase_id="phase", ts=stamp(1)))
        bus.emit(Event(kind="timeout", plain_text="timeout", level="error", phase_id="phase", ts=stamp(2)))
        bus.emit(Event(kind="phase.parked", plain_text="Parked: nothing recognisable", level="warn", phase_id="phase", ts=stamp(4)))
        bus.emit(Event(kind="run.finished", plain_text="run.finished", phase_id="phase", ts=stamp(5)))
        record_run_lesson_occurrences(store, start)
        # Old classifier: timeout + one unclassified. New: timeout + one 'parked'. Same count, same repeats.
        assert library.repeat_mistake_rate() == {"occurrences": 2, "repeats": 1, "rate": 0.5}


def _source_constant(name: str):
    """Read a module constant from the source, because conftest zeroes the retry delays for speed."""
    import ast
    tree = ast.parse(Path(state_machine.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == name:
            value = node.value
            if isinstance(value, ast.Call):  # frozenset({...})
                return frozenset(ast.literal_eval(value.args[0]))
            return ast.literal_eval(value)
    raise AssertionError(name)


def test_retry_eligibility_and_budget_constants_are_pinned() -> None:
    """Instrumentation must not widen what retries on its own. PR B changes these on purpose, in its own diff."""
    assert _source_constant("PARK_RETRY_DELAYS_SECONDS") == (300.0, 900.0, 2700.0)
    assert _source_constant("TRANSIENT_PARK_PREFIXES") == (
        "Pre-flight failed", "Worktree creation failed", "No open PR found after implementation delivery",
        "Merge failed", "No eligible engine available", "Hard guard: PR #",
    )
    assert _source_constant("TRANSIENT_BLOCK_REASONS") == frozenset({
        "pr_reconcile_blocked", "ambiguous_remote_operation", "ci_results_unreadable", "evidence_step_failed",
        "evidence_download_failed", "evidence_publish_failed", "evidence_body_failed", "evidence_rerun_failed",
        "look_review_failed", "no_look_reviewer", "no_independent_reviewer", "no_fixer_available",
        "invalid_review_output", "base_branch_moved",
    })
