from nightshift.engine.deck import generate_deck_data
from nightshift.events import Event, EventBus
from nightshift.store import Store


def test_live_deck_uses_current_run_events_and_full_progress(tmp_path):
    with Store(tmp_path / "deck.db") as store:
        store.migrate()
        store.create_project("project", "Project", "owner/repo", str(tmp_path))
        store.create_plan("plan", "project", "Plan")
        store.upsert_phase("old", "plan", "Already done", "feat/old", status="merged", position=0)
        store.upsert_phase("active", "plan", "Current phase", "feat/active", status="implementing", position=1)
        for i in range(5):
            store.upsert_phase(f"next-{i}", "plan", f"Next {i}", f"feat/next-{i}", position=i + 2)
        bus = EventBus(store)
        bus.emit(Event(kind="run.started", plain_text="Started run for Project (project project)."))
        bus.emit(Event(kind="phase.skipped", phase_id="old", plain_text="Already merged"))
        bus.emit(Event(kind="runner.invoked", phase_id="active", plain_text="Dispatching Current phase attempt 1 to agy (model: neon; selected)."))
        deck = generate_deck_data(store, "project")
        assert deck["now"]["step"] == "Current phase: Implementing"
        assert deck["now"]["engine"] == "agy (neon)"
        assert "estimate" in deck["now"]["eta"]
        assert deck["progress"] == {"done": 0, "total": 6}
        assert [p["phase_id"] for p in deck["skipped"]] == ["old"]
        assert len(deck["next"]) == 3


def test_deck_reports_recorded_starts_and_first_run_learning(tmp_path):
    with Store(tmp_path / "timing.db") as store:
        store.migrate()
        store.create_project("p", "Project", "owner/repo", str(tmp_path))
        store.create_plan("plan", "p", "Plan")
        store.upsert_phase("phase", "plan", "Phase", "feat/phase", status="implementing")
        bus = EventBus(store)
        bus.emit(Event(kind="run.started", plain_text="Started run for Project (project p)."))
        bus.emit(Event(kind="phase.started", phase_id="phase", plain_text="Started"))
        bus.emit(Event(kind="phase.implementing", phase_id="phase", plain_text="Implementing"))
        deck = generate_deck_data(store, "p")
        assert deck["now"]["phase_started_at"]
        assert deck["now"]["stage_started_at"]
        assert deck["now"]["learning_eta"] is True
        store.record_duration("implement", "agy", 60)
        assert generate_deck_data(store, "p")["now"]["learning_eta"] is False


def test_usage_and_handoffs_count_tonight_only(tmp_path):

    with Store(tmp_path / "usage.db") as store:
        store.migrate()
        store.create_project("p", "Project", "owner/repo", str(tmp_path))
        store.create_plan("plan", "p", "Plan")
        store.upsert_phase("phase", "plan", "Phase", "feat/phase")
        old = store.record_ledger_entry("agy", "neon", "run", tokens_in=100, tokens_out=50)
        store.connection.execute(
            "UPDATE runner_ledger SET created_at = ? WHERE id = ?", ("2020-01-01T00:00:00+00:00", old)
        )
        store.record_ledger_entry("agy", "neon", "run", tokens_in=7, tokens_out=3)
        store.record_ledger_entry("codex", "o3", "run")
        store.record_ledger_entry("codex", "o3", "quota_error")  # a rate limit is not a call
        store.record_ledger_entry("codex", "o3", "dispatch")  # nor is the marker written before a run
        store.record_ledger_entry("codex", "o3", "council_draft", tokens_in=500)  # nor council bookkeeping
        store.record_handoff("phase", "agy", "codex", "old", "sha", ts="2020-01-01T00:00:00+00:00")
        store.record_handoff("phase", "agy", "codex", "tonight", "sha")

        deck = generate_deck_data(store, "p")

        assert deck["usage_tonight"]["agy"] == {"invocations": 1, "tokens": 10}
        assert deck["usage_tonight"]["codex"]["invocations"] == 1
        assert deck["handoff_count"] == 1
