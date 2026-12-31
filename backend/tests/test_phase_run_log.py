from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from nightshift.bridge import BridgeAPI
from nightshift.engine.deck import generate_deck_data, write_morning_digest
from nightshift.events import Event, EventBus
from nightshift.incidents import IncidentLog
from nightshift.ledger import phase_run_records, record_run_lesson_occurrences, weekly_halt_report
from nightshift.modules.registry import ModuleRegistry
from nightshift.store import Store


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "run_log.db") as db:
        db.migrate()
        base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
        with db.connection:
            db.connection.execute(
                "INSERT INTO projects (id, name, repo, local_path, created_at, updated_at) "
                "VALUES ('proj-1', 'Demo', 'owner/repo', 'x', ?, ?)",
                (_ts(base), _ts(base)),
            )
            db.connection.execute(
                "INSERT INTO plans (id, project_id, title, status, created_at, updated_at) "
                "VALUES ('plan-1', 'proj-1', 'Plan 1', 'running', ?, ?)",
                (_ts(base), _ts(base)),
            )
            db.connection.execute(
                "INSERT INTO phases (id, plan_id, title, branch, status, attempt, position, started_at, finished_at) "
                "VALUES ('ph-1', 'plan-1', 'Phase 1: Backend', 'feat/p1', 'merged', 2, 0, ?, ?)",
                (_ts(base), _ts(base + timedelta(minutes=3))),
            )
            db.connection.execute(
                "INSERT INTO phases (id, plan_id, title, branch, status, attempt, position, started_at, finished_at) "
                "VALUES ('ph-2', 'plan-1', 'Phase 2: Frontend', 'feat/p2', 'parked', 1, 1, ?, ?)",
                (_ts(base + timedelta(minutes=3)), _ts(base + timedelta(minutes=5))),
            )
        db.create_task_with_contract(
            task_id="task-1", phase_id="ph-1", plan_id="plan-1", title="Backend", branch="feat/p1"
        )
        db.create_task_with_contract(
            task_id="task-2", phase_id="ph-2", plan_id="plan-1", title="Frontend", branch="feat/p2"
        )
        yield db


def test_phase_run_records_one_per_phase_from_existing_ledger_and_incidents(store):
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    bus = EventBus(store)
    run_id = bus.emit(
        Event(kind="run.started", plain_text="Started run for Demo (project proj-1).", ts=_ts(base))
    )
    bus.emit(Event(kind="phase.started", plain_text="p1", phase_id="ph-1", ts=_ts(base + timedelta(seconds=1))))
    store.record_task_attempt(
        task_id="task-1", stage="CODE", role="implementer", engine_id="codex", provider="openai",
        started_at=_ts(base + timedelta(seconds=10)), finished_at=_ts(base + timedelta(seconds=130)),
        outcome="ok", rc=0,
    )
    store.record_task_attempt(
        task_id="task-1", stage="FIX", role="coder", engine_id="codex", provider="openai",
        started_at=_ts(base + timedelta(seconds=130)), finished_at=_ts(base + timedelta(seconds=160)),
        outcome="retry", rc=1,
    )
    store.record_task_attempt(
        task_id="task-1", stage="REVIEW", role="reviewer", engine_id="claude", provider="anthropic",
        started_at=_ts(base + timedelta(seconds=160)), finished_at=_ts(base + timedelta(seconds=190)),
        outcome="ok", rc=0,
    )
    bus.emit(Event(kind="phase.started", plain_text="p2", phase_id="ph-2", ts=_ts(base + timedelta(seconds=195))))
    store.record_task_attempt(
        task_id="task-2", stage="CODE", role="implementer", engine_id="gemini", provider="google",
        started_at=_ts(base + timedelta(seconds=200)), finished_at=_ts(base + timedelta(seconds=260)),
        outcome="ci_failed", rc=1,
    )
    store.record_task_attempt(
        task_id="task-2", stage="REVIEW", role="reviewer", engine_id="codex", provider="openai",
        started_at=_ts(base + timedelta(seconds=260)), finished_at=_ts(base + timedelta(seconds=290)),
        outcome="ok", rc=0,
    )
    store.park_phase("ph-2", reason="ci_test_failure: unit tests failed", next_step="Fix tests")
    bus.emit(Event(kind="run.finished", plain_text="Finished run for Demo.", ts=_ts(base + timedelta(seconds=300))))

    record_run_lesson_occurrences(store, run_id)
    records = phase_run_records(store, run_start_id=run_id)
    assert [r["phase_id"] for r in records] == ["ph-1", "ph-2"]

    p1, p2 = records
    assert p1["engine"] == "codex"
    assert p1["reviewer"] == "claude"
    assert p1["retries"] >= 1
    assert p1["minutes"] == 3.23
    assert p1["halt_cause"] == ""

    assert p2["engine"] == "gemini"
    assert p2["reviewer"] == "codex"
    assert p2["retries"] >= 1
    assert p2["minutes"] == 1.75
    assert p2["halt_cause"] == "ci_test_failure: unit tests failed"
    assert p2["halt_category"] == "ci_test_failure"

    # Verify no parallel table was added.
    assert "phase_run_logs" not in store.list_tables()


def test_weekly_halt_report_top_3_with_proposed_fixes(store):
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    with store.connection:
        # Add a second project and phases to verify project scoping and affected_phases.
        store.connection.execute(
            "INSERT INTO projects (id, name, repo, local_path, created_at, updated_at) "
            "VALUES ('proj-2', 'Other', 'owner/other', 'y', ?, ?)",
            (_ts(now), _ts(now)),
        )
        store.connection.execute(
            "INSERT INTO plans (id, project_id, title, status, created_at, updated_at) "
            "VALUES ('plan-2', 'proj-2', 'Plan 2', 'running', ?, ?)",
            (_ts(now), _ts(now)),
        )
        store.connection.execute(
            "INSERT INTO phases (id, plan_id, title, branch, status, attempt, position, started_at, finished_at) "
            "VALUES ('ph-3', 'plan-2', 'Other Phase', 'feat/p3', 'parked', 1, 0, ?, ?)",
            (_ts(now - timedelta(days=1)), _ts(now - timedelta(days=1))),
        )
    store.create_task_with_contract(
        task_id="task-3", phase_id="ph-3", plan_id="plan-2", title="Other", branch="feat/p3"
    )

    def _add_transition(task_id: str, status: str, reason: str, days_ago: int, key: str) -> None:
        with store.connection:
            store.connection.execute(
                "INSERT INTO task_transitions (task_id, from_status, to_status, idempotency_key, reason, actor, created_at) "
                "VALUES (?, 'CODING', ?, ?, ?, 'engine', ?)",
                (task_id, status, key, reason, _ts(now - timedelta(days=days_ago))),
            )

    # 4 distinct halt categories within 7 days for proj-1:
    # ci_test_failure: 4 times across ph-1 and ph-2
    _add_transition("task-1", "FAILED", "ci_test_failure", 1, "k-ci-1")
    _add_transition("task-1", "FAILED", "ci_test_failure", 2, "k-ci-2")
    _add_transition("task-2", "FAILED", "ci_test_failure", 2, "k-ci-3")
    _add_transition("task-2", "FAILED", "ci_test_failure", 3, "k-ci-4")
    # quota: 3 times on ph-2
    _add_transition("task-2", "BLOCKED", "quota_waiting", 1, "k-q-1")
    _add_transition("task-2", "BLOCKED", "quota_waiting", 2, "k-q-2")
    _add_transition("task-2", "BLOCKED", "quota_waiting", 3, "k-q-3")
    # gate_blocked: 2 times on ph-2
    _add_transition("task-2", "BLOCKED", "independent reviewer missing", 4, "k-g-1")
    _add_transition("task-2", "BLOCKED", "owner approval required", 5, "k-g-2")
    # timeout: 1 time on ph-1
    _add_transition("task-1", "FAILED", "timed out after 600s", 4, "k-t-1")
    # Old halts outside the 7-day window must be excluded.
    for i in range(10):
        _add_transition("task-1", "BLOCKED", "login", 12, f"k-old-{i}")
    # Other project's halt must not leak into proj-1.
    for i in range(5):
        _add_transition("task-3", "FAILED", "merge conflict", 1, f"k-p2-{i}")

    # Transient warning incident and retried attempt must NOT count as halts or suppress real halts.
    log = IncidentLog(store)
    inc_warn = log.upsert_incident(
        "configuration", "token_optimizer_warning", project_id="proj-1", phase_id="ph-2",
        seen_at=_ts(now - timedelta(days=1)),
    )
    with store.connection:
        store.connection.execute("UPDATE incidents SET occurrence_count = 99 WHERE id = ?", (inc_warn,))

    report = weekly_halt_report(store, project_id="proj-1", days=7, now=now)
    assert report["window_days"] == 7
    assert len(report["causes"]) == 3
    assert [c["cause"] for c in report["causes"]] == ["ci_test_failure", "quota", "gate_blocked"]
    assert [c["count"] for c in report["causes"]] == [4, 3, 2]
    assert report["causes"][0]["affected_phases"] == 2
    for item in report["causes"]:
        assert item["title"]
        assert item["summary"]
        assert item["proposed_fix"]

    report_p2 = weekly_halt_report(store, project_id="proj-2", days=7, now=now)
    assert [c["cause"] for c in report_p2["causes"]] == ["merge_conflict"]
    assert report_p2["causes"][0]["count"] == 5


def test_running_or_pending_phase_does_not_inherit_stale_halt_cause(store):
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    # ph-2 was previously parked, then retried so its status is now 'running' while parked row lingers.
    store.park_phase("ph-2", reason="quota_exhausted", next_step="Wait for reset")
    with store.connection:
        store.connection.execute("UPDATE phases SET status = 'running' WHERE id = 'ph-2'")
        store.connection.execute("UPDATE phases SET status = 'pending' WHERE id = 'ph-1'")
        store.connection.execute(
            "INSERT INTO task_transitions (task_id, from_status, to_status, idempotency_key, reason, actor, created_at) "
            "VALUES ('task-1', 'CODING', 'FAILED', 'k-stale-1', 'ci_test_failure', 'engine', ?)",
            (_ts(now - timedelta(hours=2)),),
        )
    IncidentLog(store).upsert_incident(
        "configuration", "token_optimizer_warning", project_id="proj-1", phase_id="ph-1", seen_at=_ts(now)
    )
    records = phase_run_records(store, project_id="proj-1")
    assert [r["halt_cause"] for r in records] == ["", ""]
    assert [r["halt_category"] for r in records] == ["", ""]


def test_phase_run_records_filters_by_phase_id_and_night_date(store):
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    bus = EventBus(store)
    bus.emit(Event(kind="run.started", plain_text="Started run for Demo (project proj-1).", ts=_ts(base)))
    bus.emit(Event(kind="phase.started", plain_text="p1", phase_id="ph-1", ts=_ts(base + timedelta(seconds=1))))
    bus.emit(Event(kind="run.finished", plain_text="Finished run for Demo.", ts=_ts(base + timedelta(seconds=60))))

    by_phase = phase_run_records(store, phase_id="ph-2")
    assert [r["phase_id"] for r in by_phase] == ["ph-2"]

    by_night = phase_run_records(store, night_date="2026-12-20")
    assert [r["phase_id"] for r in by_night] == ["ph-1"]

    by_empty_night = phase_run_records(store, night_date="2026-01-01")
    assert by_empty_night == []


def test_bridge_and_digest_expose_phase_log_and_weekly_report(store, tmp_path):
    store.park_phase("ph-2", reason="quota_exhausted", next_step="Wait for reset")
    bridge = BridgeAPI(store, EventBus(), ModuleRegistry())

    log_res = bridge.call("ledger.phase_log", {"projectId": "proj-1"})
    assert log_res["ok"] is True
    assert len(log_res["data"]) == 2
    assert log_res["data"][1]["halt_cause"] == "quota_exhausted"

    weekly_res = bridge.call("ledger.weekly_report", {"projectId": "proj-1", "days": 7})
    assert weekly_res["ok"] is True
    assert len(weekly_res["data"]["causes"]) == 1
    assert weekly_res["data"]["causes"][0]["cause"] == "quota"

    run_res = bridge.call("runs.get", {"runId": "plan-1"})
    assert run_res["ok"] is True
    assert run_res["data"]["phases"][1]["halt_cause"] == "quota_exhausted"

    deck = generate_deck_data(store, "proj-1")
    digest_path = write_morning_digest(tmp_path, "Demo", [], deck=deck)
    digest_text = digest_path.read_text(encoding="utf-8")
    assert "## Phase Run Log" in digest_text
    assert "## Weekly Top Halt Causes" in digest_text
    assert "quota_exhausted" in digest_text


def test_weekly_halt_report_colon_in_title_and_repark_no_double_count(store):
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    parked_at = now - timedelta(minutes=10)
    bus = EventBus(store)
    # ph-1 has title 'Phase 1: Backend' (contains a colon); park it once with finished_at cleared.
    with store.connection:
        store.connection.execute("UPDATE phases SET status = 'parked', finished_at = NULL WHERE id = 'ph-1'")
        store.connection.execute("UPDATE phases SET status = 'pending', finished_at = NULL WHERE id = 'ph-2'")
    store.park_phase("ph-1", reason="ci_test_failure: unit tests failed", next_step="Fix tests")
    bus.emit(
        Event(
            kind="phase.parked",
            plain_text="Parked Phase 1: Backend: ci_test_failure: unit tests failed",
            level="warn",
            phase_id="ph-1",
            ts=_ts(parked_at),
        )
    )
    # Simulate stacked-children re-parking >60s after the original park event without a new halt event.
    with store.connection:
        store.connection.execute(
            "UPDATE parked SET parked_at = ? WHERE phase_id = 'ph-1'",
            (_ts(parked_at + timedelta(minutes=5)),),
        )

    report = weekly_halt_report(store, project_id="proj-1", days=7, now=now)
    assert report["total_halts"] == 1
    assert len(report["causes"]) == 1
    assert report["causes"][0]["cause"] == "ci_test_failure"
    assert report["causes"][0]["count"] == 1


def test_weekly_halt_report_classifies_review_p1_and_excludes_stop_flag(store):
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    bus = EventBus(store)
    # ph-1: blocked by unresolved P1 review findings
    with store.connection:
        store.connection.execute("UPDATE phases SET status = 'parked', finished_at = NULL WHERE id = 'ph-1'")
        store.connection.execute(
            "UPDATE tasks SET status = 'BLOCKED', block_reason = 'unresolved_p1_findings' WHERE id = 'task-1'"
        )
        store.connection.execute(
            "INSERT INTO task_transitions (task_id, from_status, to_status, idempotency_key, reason, actor, created_at) "
            "VALUES ('task-1', 'REVIEWING', 'BLOCKED', 'k-p1', 'Unresolved [P1] findings remain after review-fix.', 'engine', ?)",
            (_ts(now - timedelta(minutes=5)),),
        )
    store.park_phase("ph-1", reason="Unresolved [P1] findings remain after review-fix.", next_step="Fix P1")
    bus.emit(
        Event(
            kind="phase.parked",
            plain_text="Parked Phase 1: Backend: Unresolved [P1] findings remain after review-fix.",
            level="warn",
            phase_id="ph-1",
            ts=_ts(now - timedelta(minutes=5)),
        )
    )

    # ph-2: parked by deliberate owner STOP.flag
    store.park_phase("ph-2", reason="stopped by STOP.flag", next_step="Remove STOP.flag and resume")
    bus.emit(
        Event(
            kind="phase.parked",
            plain_text="Parked Phase 2: Frontend: stopped by STOP.flag",
            level="warn",
            phase_id="ph-2",
            ts=_ts(now - timedelta(minutes=3)),
        )
    )

    records = phase_run_records(store, project_id="proj-1")
    by_id = {r["phase_id"]: r for r in records}
    assert by_id["ph-1"]["halt_category"] == "review_p1"
    assert by_id["ph-2"]["halt_category"] == "owner_stop"

    report = weekly_halt_report(store, project_id="proj-1", days=7, now=now)
    assert report["total_halts"] == 1
    assert [c["cause"] for c in report["causes"]] == ["review_p1"]
    assert report["causes"][0]["count"] == 1


def test_weekly_halt_report_correlates_unclassified_park_event_with_block_reason_transition(store):
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    bus = EventBus(store)
    with store.connection:
        store.connection.execute("UPDATE phases SET status = 'parked', finished_at = NULL WHERE id = 'ph-1'")
        store.connection.execute("UPDATE phases SET status = 'pending', finished_at = NULL WHERE id = 'ph-2'")
        store.connection.execute(
            "UPDATE tasks SET status = 'BLOCKED', block_reason = 'no_independent_reviewer' WHERE id = 'task-1'"
        )
        store.connection.execute(
            "INSERT INTO task_transitions (task_id, from_status, to_status, idempotency_key, reason, actor, created_at) "
            "VALUES ('task-1', 'REVIEWING', 'BLOCKED', 'k-no-rev', 'Reviewer could not be verified for this commit.', 'engine', ?)",
            (_ts(now - timedelta(minutes=2)),),
        )
    store.park_phase("ph-1", reason="Reviewer could not be verified for this commit.", next_step="Verify reviewer")
    bus.emit(
        Event(
            kind="phase.parked",
            plain_text="Parked Phase 1: Backend: Reviewer could not be verified for this commit.",
            level="warn",
            phase_id="ph-1",
            ts=_ts(now - timedelta(minutes=2) + timedelta(seconds=2)),
        )
    )

    report = weekly_halt_report(store, project_id="proj-1", days=7, now=now)
    assert report["total_halts"] == 1
    assert len(report["causes"]) == 1
    assert report["causes"][0]["cause"] == "gate_blocked"
    assert report["causes"][0]["count"] == 1


def test_phase_run_records_and_deck_tolerate_bad_historical_runs(store):
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    bus = EventBus(store)

    # Bad historical run 1: out-of-order timestamps.
    bus.emit(Event(kind="run.started", plain_text="Started run for Demo (project proj-1).", ts=_ts(base)))
    bus.emit(Event(kind="phase.implementing", plain_text="later", phase_id="ph-1", ts=_ts(base + timedelta(seconds=30))))
    bus.emit(Event(kind="phase.completed", plain_text="earlier", phase_id="ph-1", ts=_ts(base + timedelta(seconds=10))))
    bus.emit(Event(kind="run.finished", plain_text="Finished run for Demo.", ts=_ts(base + timedelta(seconds=60))))

    # Bad historical run 2: timezone-less timestamp.
    bus.emit(Event(kind="run.started", plain_text="Started run for Demo (project proj-1).", ts=_ts(base + timedelta(minutes=2))))
    bus.emit(Event(kind="phase.implementing", plain_text="naive", phase_id="ph-1", ts="2026-12-20T10:02:10"))
    bus.emit(Event(kind="run.finished", plain_text="Finished run for Demo.", ts=_ts(base + timedelta(minutes=3))))

    # Good latest run: 120 seconds on ph-1.
    good_base = base + timedelta(minutes=5)
    bus.emit(Event(kind="run.started", plain_text="Started run for Demo (project proj-1).", ts=_ts(good_base)))
    bus.emit(Event(kind="phase.implementing", plain_text="coding", phase_id="ph-1", ts=_ts(good_base + timedelta(seconds=1))))
    bus.emit(Event(kind="run.finished", plain_text="Finished run for Demo.", ts=_ts(good_base + timedelta(seconds=121))))

    records = phase_run_records(store, project_id="proj-1")
    by_id = {r["phase_id"]: r for r in records}
    assert by_id["ph-1"]["minutes"] == 2.0

    deck = generate_deck_data(store, "proj-1")
    assert deck["phase_run_log"]
    assert "weekly_halt_report" in deck


def test_generate_deck_data_computes_phase_run_records_once_and_scales_linearly(store, monkeypatch):
    import time
    import nightshift.engine.deck as deck_mod

    base = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    rows = []
    seq = 0
    for run_idx in range(60):
        run_base = base + timedelta(hours=run_idx)
        seq += 1
        rows.append(("run.started", "Started run for Demo (project proj-1).", "info", None, _ts(run_base), "", f"h-{seq}"))
        for ev_idx in range(148):
            seq += 1
            kind = "phase.implementing" if ev_idx % 2 == 0 else "review.started"
            rows.append((kind, f"ev-{ev_idx}", "info", "ph-1", _ts(run_base + timedelta(seconds=ev_idx + 1)), "", f"h-{seq}"))
        seq += 1
        rows.append(("run.finished", "Finished run for Demo.", "info", None, _ts(run_base + timedelta(seconds=150)), "", f"h-{seq}"))
    with store.connection:
        store.connection.executemany(
            "INSERT INTO events (kind, plain_text, level, phase_id, ts, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    calls = 0
    orig = deck_mod.phase_run_records

    def counted_phase_run_records(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(deck_mod, "phase_run_records", counted_phase_run_records)
    t0 = time.perf_counter()
    deck = deck_mod.generate_deck_data(store, "proj-1")
    elapsed = time.perf_counter() - t0

    assert calls == 1
    assert deck["phase_run_log"]
    assert elapsed < 0.5


def test_phase_run_records_prefers_latest_review_evidence_for_phase_tasks(store):
    store.record_evidence(
        task_id="task-1",
        contract_sha256="c-1",
        commit_sha="sha-old",
        kind="review",
        source="review:gemini",
        metadata={"reviewer_engine": "gemini", "reviewer_provider": "google", "verdict": "REQUEST_CHANGES"},
        verified=False,
        rejection_reason="review_rejected",
    )
    store.record_evidence(
        task_id="task-1",
        contract_sha256="c-1",
        commit_sha="sha-new",
        kind="review",
        source="review:claude",
        metadata={"reviewer_engine": "claude", "reviewer_provider": "anthropic", "verdict": "APPROVE"},
        verified=True,
    )

    records = phase_run_records(store, project_id="proj-1")
    by_id = {r["phase_id"]: r for r in records}
    assert by_id["ph-1"]["reviewer"] == "claude"


@pytest.mark.asyncio
async def test_phase_run_records_reads_reviewer_from_real_engine_review_path(tmp_path):
    from nightshift.engine.logins import LoginHealthChecker
    from nightshift.engine.pipeline_contracts import MergeGate
    from nightshift.engine.pipeline_evidence import CiJobCheck
    from nightshift.engine.planner import PhaseDefinition
    from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
    from nightshift.engine.vcs import FakeGitGh
    from nightshift.quota.ledger import QuotaLedger
    from nightshift.runners.fake import FakeRunner
    from nightshift.runners.base import RunnerResult

    required = ["desktop-gates", "desktop-backend", "desktop-frontend", "desktop-package"]
    merge_sha = "sha_merge_123"

    def _jobs(sha: str, branch: str) -> list[CiJobCheck]:
        return [
            CiJobCheck(
                name=name,
                status="success",
                commit_sha=sha,
                build_id=f"b-{i}",
                duration_seconds=30.0,
                is_gate_job=name == "desktop-gates",
                branch=branch,
            )
            for i, name in enumerate(required, start=1)
        ]

    repo = tmp_path / "repo"
    (repo / ".circleci").mkdir(parents=True)
    (repo / ".circleci" / "config.yml").write_text("version: 2.1\n", encoding="utf-8")

    vcs = FakeGitGh()
    vcs.add_pr("feat/real-rev", number=401, head_sha="sha_real_rev")
    vcs.commit_ci_checks["sha_real_rev"] = _jobs("sha_real_rev", "feat/real-rev")
    vcs.commit_ci_checks[merge_sha] = _jobs(merge_sha, "main")

    with Store(tmp_path / "real_review.db") as db:
        db.migrate()
        events = EventBus(db)
        quota = QuotaLedger(db)
        logins = LoginHealthChecker(
            store=db,
            quota_ledger=quota,
            command_runner=lambda _cmd, _timeout: (0, '{"loggedIn": true}\nLogged in to github.com\nOK', "", False),
        )
        codex_reviewer = FakeRunner(
            name="codex",
            responses=[
                RunnerResult(
                    rc=0,
                    stdout='{"verdict": "APPROVE", "summary": "Clean change.", "findings": []}',
                    stderr="",
                )
            ],
        )
        engine = EngineStateMachine(
            store=db,
            event_bus=events,
            quota_ledger=quota,
            vcs=vcs,
            runners={
                "agy": FakeRunner.success("agy", stdout="Implemented\n"),
                "codex": codex_reviewer,
            },
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        engine._ci_poll_sleep = lambda _s: None

        project = ProjectConfig(
            id="proj-real",
            name="NightShift",
            repo="owner/nightshift",
            local_path=repo,
            output_dir=tmp_path / "out",
            artifact_glob="*.zip",
            release_workflow="circleci",
            required_ci_jobs=list(required),
        )
        phase = PhaseDefinition(
            id="ph-real",
            title="Real Review Path",
            prompt="Implement feature",
            branch="feat/real-rev",
            auto_merge=True,
            release_after_merge=False,
        )
        with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
            rows = await engine.execute_plan(project, [phase], plan_id="plan-real")
        assert rows[0]["status"] == "COMPLETED", rows[0]
        assert len(codex_reviewer.calls) >= 1

        records = phase_run_records(db, project_id="proj-real")
        assert len(records) == 1
        assert records[0]["reviewer"] == "codex"

        bridge = BridgeAPI(db, events, ModuleRegistry())
        log_res = bridge.call("ledger.phase_log", {"projectId": "proj-real"})
        assert log_res["ok"] is True
        assert log_res["data"][0]["reviewer"] == "codex"

        run_res = bridge.call("runs.get", {"runId": "plan-real"})
        assert run_res["ok"] is True
        assert run_res["data"]["phases"][0]["reviewer"] == "codex"

        deck = generate_deck_data(db, "proj-real")
        assert deck["phase_run_log"][0]["reviewer"] == "codex"
        digest_path = write_morning_digest(tmp_path / "digest", "NightShift", [], deck=deck)
        digest_text = digest_path.read_text(encoding="utf-8")
        assert "`codex`" in digest_text


def test_weekly_halt_report_unclassified_park_with_run_end_incident_no_double_count(store):
    now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    parked_at = now - timedelta(minutes=5)
    reason = "Waiting for dependencies to merge before merging this PR"
    bus = EventBus(store)
    with store.connection:
        store.connection.execute("UPDATE phases SET status = 'parked', finished_at = NULL WHERE id = 'ph-1'")
        store.connection.execute("UPDATE phases SET status = 'pending', finished_at = NULL WHERE id = 'ph-2'")
    run_id = bus.emit(
        Event(kind="run.started", plain_text="Started run for Demo (project proj-1).", ts=_ts(parked_at - timedelta(minutes=1)))
    )
    store.park_phase("ph-1", reason=reason, next_step="Wait for dependencies")
    bus.emit(
        Event(
            kind="phase.parked",
            plain_text=f"Parked Phase 1: Backend: {reason}",
            level="warn",
            phase_id="ph-1",
            ts=_ts(parked_at),
        )
    )
    bus.emit(
        Event(kind="run.finished", plain_text="Finished run for Demo.", ts=_ts(parked_at + timedelta(seconds=5)))
    )
    record_run_lesson_occurrences(store, run_id)

    report = weekly_halt_report(store, project_id="proj-1", days=7, now=now)
    assert report["total_halts"] == 1
    assert len(report["causes"]) == 1
    assert report["causes"][0]["cause"] == "unclassified"
    assert report["causes"][0]["title"] == "Phase halted unexpectedly"
    assert report["causes"][0]["count"] == 1

