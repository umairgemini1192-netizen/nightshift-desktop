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
