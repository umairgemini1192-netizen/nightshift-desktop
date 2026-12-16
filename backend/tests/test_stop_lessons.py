from nightshift.lessons import LessonsLibrary
from nightshift.store import Store


def _store(tmp_path):
    store = Store(tmp_path / "stop.db")
    store.migrate()
    store.create_project("project", "Project", "owner/repo", str(tmp_path))
    store.create_plan("plan", "project", "Plan")
    store.upsert_phase("p18", "plan", "Widget", "feat/widget", status="running", position=0)
    return store


def test_every_park_saves_a_lesson_with_cause_and_fix(tmp_path):
    with _store(tmp_path) as store:
        store.park_phase("p18", reason="Merge failed: conflict in app/x.py", next_step="Resolve merge conflict or checks")
        lessons = LessonsLibrary(store).list_lessons()
        assert len(lessons) == 1
        lesson = lessons[0]
        assert lesson["id"].startswith("stop-p18-")
        assert "Resolve merge conflict or checks" in lesson["text"]
        assert "conflict in app/x.py" in lesson["replay"]["untrusted_reason"]
        assert "conflict in app/x.py" not in lesson["text"]


def test_same_stop_twice_keeps_one_lesson(tmp_path):
    with _store(tmp_path) as store:
        for _ in range(3):
            store.park_phase("p18", reason="No open PR found after implementation delivery", next_step="Open PR manually")
        assert len(LessonsLibrary(store).list_lessons()) == 1


def test_a_lesson_failure_never_blocks_the_park(tmp_path, monkeypatch):
    with _store(tmp_path) as store:
        monkeypatch.setattr("nightshift.stop_lessons.LessonsLibrary.upsert", lambda *a, **k: 1 / 0)
        store.park_phase("p18", reason="x", next_step="y")
        assert store.get_parked("p18")


def test_stop_lessons_reach_the_stages_that_read_lessons(tmp_path):
    with _store(tmp_path) as store:
        store.park_phase("p18", reason="Merge failed: conflict", next_step="Resolve merge conflict or checks")
        library = LessonsLibrary(store)
        for stage in ("implement", "ci_fix", "review_fix"):
            assert library.select_relevant_lessons({"stage": [stage]}, 2000)


def test_stop_lessons_carry_their_project(tmp_path):
    with _store(tmp_path) as store:
        store.park_phase("p18", reason="Merge failed: conflict", next_step="Resolve")
        lesson = LessonsLibrary(store).list_lessons()[0]
        assert lesson["tags"]["project"] == ["project"]
        other = {"stage": ["implement"], "project": ["someone-else"]}
        assert not LessonsLibrary(store).select_relevant_lessons(other, 2000)
