"""Select relevant learning-library entries for a worker's bounded context."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


def select_lesson_context(
    lessons: Iterable[Mapping[str, object]],
    task_tags: Mapping[str, Iterable[str]],
    *,
    max_chars: int = 4000,
) -> str:
    """Return whole, relevant active entries without exceeding the character budget.

    Each dimension specified by an entry must overlap the corresponding task
    dimension. An absent dimension is unrestricted. Entries with no tags cannot
    be safely classified as relevant and are excluded.
    """
    if max_chars <= 0:
        return ""
    dimensions = ("project", "language", "file_area", "stage", "error_type")
    normalized = {key: {str(v).casefold() for v in values} for key, values in task_tags.items()}
    selected: list[str] = []
    for lesson in lessons:
        if lesson.get("status") == "archived":
            continue
        tags = lesson.get("tags")
        if not isinstance(tags, Mapping):
            continue
        constrained = False
        matches = True
        for dimension in dimensions:
            values = tags.get(dimension, [])
            if not isinstance(values, (list, tuple, set)):
                matches = False
                break
            terms = {str(value).casefold() for value in values if str(value)}
            if terms:
                constrained = True
                if not terms.intersection(normalized.get(dimension, set())):
                    matches = False
                    break
        content = str(lesson.get("text") or "").strip()
        if not (matches and constrained and content):
            continue
        candidate = "\n".join([*selected, f"- {content}"])
        if len(candidate) <= max_chars:
            selected.append(f"- {content}")
    return "\n".join(selected)
