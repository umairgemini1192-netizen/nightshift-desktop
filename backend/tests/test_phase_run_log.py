from datetime import datetime, timedelta, timezone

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
    log = IncidentLog(store)
    # 4 distinct categories within the last 7 days, plus 1 older than 7 days.
    for idx, label in enumerate(("alpha", "beta", "gamma", "delta")):
        inc_id = log.upsert_incident(
            "ci_test_failure", f"pytest failed {label}", project_id="proj-1", phase_id="ph-1",
            seen_at=_ts(now - timedelta(days=1)),
        )
        with store.connection:
            store.connection.execute(
                "UPDATE incidents SET occurrence_count = ? WHERE id = ?", (2 if idx == 0 else 1, inc_id)
            )
    inc_q = log.upsert_incident(
        "quota", "codex quota exhausted", project_id="proj-1", phase_id="ph-2",
        seen_at=_ts(now - timedelta(days=2)),
    )
    with store.connection:
        store.connection.execute("UPDATE incidents SET occurrence_count = 3 WHERE id = ?", (inc_q,))
    inc_g = log.upsert_incident(
        "gate_blocked", "no independent reviewer", project_id="proj-1", phase_id="ph-2",
        seen_at=_ts(now - timedelta(days=3)),
    )
    with store.connection:
        store.connection.execute("UPDATE incidents SET occurrence_count = 2 WHERE id = ?", (inc_g,))
    inc_t = log.upsert_incident(
        "timeout", "step timed out", project_id="proj-1", phase_id="ph-1",
        seen_at=_ts(now - timedelta(days=4)),
    )
    with store.connection:
        store.connection.execute("UPDATE incidents SET occurrence_count = 1 WHERE id = ?", (inc_t,))
    # Old incident outside the 7-day window must be excluded.
    inc_old = log.upsert_incident(
        "login", "auth expired", project_id="proj-1", phase_id="ph-1",
        seen_at=_ts(now - timedelta(days=12)),
    )
    with store.connection:
        store.connection.execute("UPDATE incidents SET occurrence_count = 99 WHERE id = ?", (inc_old,))

    report = weekly_halt_report(store, project_id="proj-1", days=7, now=now)
    assert report["window_days"] == 7
    assert len(report["causes"]) == 3
    assert [c["cause"] for c in report["causes"]] == ["ci_test_failure", "quota", "gate_blocked"]
    for item in report["causes"]:
        assert item["title"]
        assert item["summary"]
        assert item["proposed_fix"]
        assert item["count"] >= 1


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
