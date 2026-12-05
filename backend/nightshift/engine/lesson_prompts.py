"""Best-effort lesson context for coding prompts."""
from pathlib import PurePosixPath

from nightshift.events import Event
from nightshift.lessons import ERROR_TAXONOMY, LessonsLibrary, render_prompt_section
from nightshift.standards import standards_prompt_section

LESSON_PROMPT_MAX_CHARS = 2000
# Shared standards are delivered per role. Implement-stage prompts serve the Implementer and the Coder.
STAGE_ROLES = {'implement': ('implementer', 'coder'), 'ci_fix': ('coder',), 'review_fix': ('coder',)}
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


def standards_for_stage(store, stage, project_id=None, phase_id=None):
    """Shared-standards section and IDs for the roles that act in this stage."""
    project = store.get_project(project_id) if project_id else None
    phase = store.get_phase(phase_id) if phase_id else None
    task = f"{phase.get('title') or ''} {phase.get('prompt') or ''}" if phase else None
    parts, ids = [], []
    for role in STAGE_ROLES.get(stage, ('implementer',)):
        section, role_ids = standards_prompt_section(store, role=role, project=project, task=task)
        if section and section not in parts:
            parts.append(section)
        ids.extend(i for i in role_ids if i not in ids)
    return '\n'.join(parts), ids


def append_lessons(prompt, *, store, events, phase_id, task_id, stage, context):
    """Leave the original prompt intact whenever optional lesson lookup fails."""
    try:
        ctx = context()
        tags = relevance_tags(stage=stage, **ctx)
        lessons = LessonsLibrary(store).select_relevant_lessons(tags, LESSON_PROMPT_MAX_CHARS)
        section = render_prompt_section(lessons)
        ids = [lesson['id'] for lesson in lessons]
        standards, standard_ids = standards_for_stage(store, stage, ctx.get('project_id'), phase_id)
        if standards:
            section = section + ('\n' if section else '') + standards
            ids += [i for i in standard_ids if i not in ids]
        if not section:
            return prompt
        events.emit(Event(kind='lessons.injected', phase_id=phase_id,
                          plain_text=f"Lessons added for task {task_id or phase_id}: {', '.join(ids)}",
                          payload={'task_id': task_id, 'lesson_ids': ids, 'stage': stage,
                                   'standard_ids': standard_ids}))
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


def reviewer_standards(store, events, phase_id):
    """Shared-standards section for the independent Reviewer role (best effort; empty on failure)."""
    try:
        project_id = task_context(store, phase_id, [])['project_id']
        section, ids = standards_prompt_section(store, role='reviewer', project=store.get_project(project_id) if project_id else None)
        if ids:
            events.emit(Event(kind='lessons.injected', phase_id=phase_id,
                              plain_text=f"Lessons added for reviewer of {phase_id}: {', '.join(ids)}",
                              payload={'role': 'reviewer', 'lesson_ids': ids, 'standard_ids': ids, 'stage': 'review'}))
        return section
    except Exception:
        return ''


def planner_standards(store):
    """Shared-standards text for the Planner (the planning council's draft), best effort."""
    try:
        section, _ = standards_prompt_section(store, role='planner')
        header = '\n\nPLANNING STANDARDS (write acceptance checks for the applicable lesson IDs into the plan):\n'
        return header + section if section else ''
    except Exception:
        return ''
