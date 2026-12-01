"""Best-effort lesson context for coding prompts."""
from pathlib import PurePosixPath

from nightshift.events import Event, EventBus
from nightshift.lessons import ERROR_TAXONOMY, LessonsLibrary, render_prompt_section

LESSON_PROMPT_MAX_CHARS = 2000
LANGUAGES = {'.py': 'python', '.ts': 'typescript', '.tsx': 'typescript',
             '.js': 'javascript', '.jsx': 'javascript', '.rs': 'rust',
             '.go': 'go', '.java': 'java', '.cs': 'csharp', '.cpp': 'cpp', '.c': 'c'}


def relevance_tags(*, stage, project_id=None, paths=(), error_type=None):
    tags = {'stage': [stage]}
    if project_id:
        tags['project'] = [project_id]
    languages, areas = set(), set()
    for raw in paths:
        path = PurePosixPath(raw.replace('\\', '/'))
        if path.suffix.casefold() in LANGUAGES:
            languages.add(LANGUAGES[path.suffix.casefold()])
        if len(path.parts) > 1 and path.parts[0] not in ('.', '..') and not any(c in path.parts[0] for c in '*?['):
            areas.add(path.parts[0])
    if languages:
        tags['language'] = sorted(languages)
    if areas:
        tags['file_area'] = sorted(areas)
    if error_type in ERROR_TAXONOMY:
        tags['error_type'] = [error_type]
    return tags


def append_lessons(prompt, *, store, events, phase_id, task_id, stage, context):
    """Leave the original prompt intact whenever optional lesson lookup fails."""
    try:
        tags = relevance_tags(stage=stage, **context())
        lessons = LessonsLibrary(store).select_relevant_lessons(tags, LESSON_PROMPT_MAX_CHARS)
        section = render_prompt_section(lessons)
        if not section:
            return prompt
        ids = [lesson['id'] for lesson in lessons]
        events.emit(Event(kind='lessons.injected', phase_id=phase_id,
                          plain_text=f"Lessons added for task {task_id or phase_id}: {', '.join(ids)}",
                          payload={'task_id': task_id, 'lesson_ids': ids, 'stage': stage}))
        return prompt + '\n\n' + section
    except Exception:
        try:
            events.emit(Event(kind='lessons.warning', phase_id=phase_id, level='warn',
                              plain_text='Lessons could not be added; continuing with the original prompt.'))
        except Exception:
            pass
        return prompt


def task_context(store, phase_id, paths, error_type=None):
    phase = store.get_phase(phase_id)
    plan = store.get_plan(phase['plan_id']) if phase else None
    return {'project_id': plan.get('project_id') if plan else None,
            'paths': paths, 'error_type': error_type}
