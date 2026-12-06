from nightshift.engine.deck import generate_deck_data, park_action_kind
from nightshift.store import Store


def test_park_action_kind_resumes_only_when_the_step_says_resume():
    assert park_action_kind("Check GitHub access, then resume") == "resume_run"
    assert park_action_kind("Inspect logs and resume") == "open_runs"
    assert park_action_kind("Fix remaining CI or review failure") == "open_runs"


def test_parked_evidence_card_offers_resume(tmp_path):
    with Store(tmp_path / "deck.db") as store:
        store.migrate()
        store.create_project("project", "Project", "owner/repo", str(tmp_path))
        store.create_plan("plan", "project", "Plan")
        store.upsert_phase("p18", "plan", "Widget", "feat/widget", status="parked", position=0)
        store.park_phase("p18", reason="Could not publish screenshot evidence", next_step="Check GitHub access, then resume")
        deck = generate_deck_data(store, "project")
        card = next(item for item in deck["needs_you"] if item.get("phase_id") == "p18")
        assert card["action"] == "Check GitHub access, then resume"
        assert card["action_kind"] == "resume_run"
        assert card["plan_id"] == "plan"
