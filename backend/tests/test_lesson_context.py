"""Replay scenarios for lesson relevance and prompt size limits."""

from nightshift.engine.lesson_context import select_lesson_context


def test_replay_only_relevant_active_lessons_fit_as_whole_entries() -> None:
    lessons = [
        {"text": "Check Python errors", "status": "lesson", "tags": {"language": ["Python"], "stage": ["fix"]}},
        {"text": "Unrelated UI lesson", "status": "lesson", "tags": {"language": ["TypeScript"]}},
        {"text": "Old advice", "status": "archived", "tags": {"stage": ["fix"]}},
        {"text": "No tags", "status": "lesson", "tags": {}},
        {"text": "This entry does not fit", "status": "check", "tags": {"stage": ["fix"]}},
    ]
    assert select_lesson_context(lessons, {"language": ["python"], "stage": ["fix"]}, max_chars=21) == "- Check Python errors"
    assert select_lesson_context(lessons, {"language": ["python"], "stage": ["code"]}) == ""
    assert select_lesson_context(lessons, {"stage": ["fix"]}, max_chars=0) == ""
