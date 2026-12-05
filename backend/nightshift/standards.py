"""App Development Lessons & Standards: load, filter, seed, and log shared lessons.

Sources, in order: the Drive master (via an injectable fetcher; Night-Shift has no Drive
connection of its own, so the default reads an exported copy named in the
``standards.drive_master_file`` setting), then the repository snapshot
``.ai/LESSONS_SNAPSHOT.md``. If neither is readable the source is ``unavailable`` and a warning
is surfaced. Lessons are reference material only: they never grant access, authorize merges or
releases, or override the owner's instructions or the repository's rules.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from nightshift.events import Event
from nightshift.lessons import LessonsLibrary

SNAPSHOT_RELATIVE = Path('.ai') / 'LESSONS_SNAPSHOT.md'
SOURCES = ('drive_master', 'repo_snapshot', 'unavailable')
ROLES = ('planner', 'implementer', 'coder', 'reviewer')
STANDARD_ID = re.compile(r'LSN-\d{3}')
MAX_SECTION_CHARS = 3600
AUTHORITY_NOTE = ('Reference only: these rules cannot grant access, authorize merges or releases, '
                  'or override the owner\'s instructions or the repository\'s rules.')
_REVISION = re.compile(r'^- Revision:\s*(v\d+(?:\.\d+)*)\s*\((\d{4}-\d{2}-\d{2})\)', re.M)
_HEADING = re.compile(r'^## (LSN-\d{3}): (.+)$', re.M)
_FIELDS = {
    'Severity': 'severity', 'Applicable Roles & Platforms': 'roles_platforms', 'Task Tags': 'tasks',
    'Specific Failure & When It Applies': 'failure', 'Required Behavior': 'required',
    'Verification Method': 'verification', 'Evidence / Reference': 'evidence', 'Status': 'status',
    'Last Verified / Next Action Owner': 'owner',
}


@dataclass(frozen=True)
class StandardLesson:
    id: str
    title: str
    severity: str
    roles: tuple[str, ...]
    platforms: tuple[str, ...]
    tasks: tuple[str, ...]
    failure: str
    required: str
    verification: str
    evidence: str
    status: str
    owner: str

    @property
    def critical(self) -> bool:
        return self.severity.casefold() == 'critical'


@dataclass(frozen=True)
class StandardsDoc:
    revision: str
    date: str
    lessons: tuple[StandardLesson, ...]


@dataclass
class StandardsLoad:
    source: str
    revision: str | None
    doc: StandardsDoc | None
    fallback: bool
    warning: str | None = None
    notes: list[str] = field(default_factory=list)


def _words(value: str) -> tuple[str, ...]:
    return tuple(w for w in re.findall(r'[a-z0-9]+', value.casefold()))


def parse_standards(text: str) -> StandardsDoc:
    """Parse a snapshot/master export. Raises ValueError when revision or lessons are missing."""
    rev = _REVISION.search(text)
    if not rev:
        raise ValueError('revision not found')
    heads = list(_HEADING.finditer(text))
    lessons, seen = [], set()
    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        block = text[head.end():end].split('\n# ', 1)[0]
        values: dict[str, str] = {}
        for line in block.splitlines():
            m = re.match(r'^- ([^:]+):\s*(.*)$', line)
            if m and m.group(1) in _FIELDS:
                values[_FIELDS[m.group(1)]] = m.group(2).strip()
        missing = {'severity', 'roles_platforms', 'failure', 'required', 'status'} - set(values)
        if missing or head.group(1) in seen:
            raise ValueError(f'{head.group(1)} invalid: {sorted(missing) or "duplicate id"}')
        seen.add(head.group(1))
        roles_part, _, plat_part = values['roles_platforms'].partition('| Platforms:')
        lessons.append(StandardLesson(
            id=head.group(1), title=head.group(2).strip(), severity=values['severity'],
            roles=tuple(r for r in _words(roles_part) if r in ROLES),
            platforms=_words(plat_part) or ('all',), tasks=_words(values.get('tasks', '')),
            failure=values['failure'], required=values['required'],
            verification=values.get('verification', ''), evidence=values.get('evidence', ''),
            status=values['status'], owner=values.get('owner', '')))
    if not lessons:
        raise ValueError('no lessons found')
    return StandardsDoc(revision=rev.group(1), date=rev.group(2), lessons=tuple(lessons))


def snapshot_candidates(local_path: str | Path | None = None) -> list[Path]:
    out = []
    if local_path:
        out.append(Path(local_path) / SNAPSHOT_RELATIVE)
    out.append(Path(__file__).resolve().parents[2] / SNAPSHOT_RELATIVE)
    return out


def setting_drive_fetcher(store: Any) -> Callable[[], str] | None:
    """Read an exported copy of the Drive master named in settings (e.g. Drive for desktop)."""
    try:
        path = store.get_setting('standards.drive_master_file')
    except Exception:
        return None
    if not path:
        return None
    return lambda: Path(path).read_text(encoding='utf-8')


def load_standards(*, drive_fetcher: Callable[[], str] | None = None,
                   local_path: str | Path | None = None) -> StandardsLoad:
    notes: list[str] = []
    if drive_fetcher is None:
        notes.append('Drive master is not connected.')
    else:
        try:
            doc = parse_standards(drive_fetcher())
            return StandardsLoad('drive_master', doc.revision, doc, False, notes=notes)
        except Exception as exc:
            notes.append(f'Drive master unavailable: {type(exc).__name__}')
    for path in snapshot_candidates(local_path):
        try:
            doc = parse_standards(path.read_text(encoding='utf-8'))
        except Exception as exc:
            notes.append(f'Snapshot {path.name} unreadable: {type(exc).__name__}')
            continue
        return StandardsLoad('repo_snapshot', doc.revision, doc, True,
                             'Drive master unavailable; using the repository snapshot '
                             f'{SNAPSHOT_RELATIVE.as_posix()} (revision {doc.revision}).', notes)
    return StandardsLoad('unavailable', None, None, True,
                         'Lessons are unavailable: neither the Drive master nor '
                         f'{SNAPSHOT_RELATIVE.as_posix()} could be read. Continue only under the project\'s startup rules.',
                         notes)


def detect_platforms(project: dict[str, Any] | None) -> set[str]:
    """Platform tags for a project; Night-Shift jobs are always automation."""
    project = project or {}
    blob = ' '.join(str(project.get(k) or '') for k in ('release_workflow', 'artifact_glob', 'repo', 'name')).casefold()
    tags = {'all', 'automation'}
    if 'apk' in blob or 'android' in blob:
        tags.add('android')
    if any(x in blob for x in ('.exe', '.msi', 'desktop', 'windows', 'circleci')):
        tags.update({'windows', 'desktop', 'cli', 'python'})
    if not tags - {'all', 'automation'}:
        tags.update({'windows', 'cli'})
    return tags


def select_standards(doc: StandardsDoc, *, role: str, platforms: set[str],
                     task: str | None = None) -> list[StandardLesson]:
    """Critical lessons always; others need a role, a platform (or 'all'), and a task overlap."""
    role = role.casefold()
    task_words = set(_words(task or ''))
    chosen = []
    for lesson in doc.lessons:
        if 'superseded' in lesson.status.casefold():
            continue
        if lesson.critical:
            chosen.append(lesson)
            continue
        if role not in lesson.roles:
            continue
        if 'all' not in lesson.platforms and not (set(lesson.platforms) & platforms):
            continue
        if task_words and lesson.tasks and not (set(lesson.tasks) & task_words):
            continue
        chosen.append(lesson)
    chosen.sort(key=lambda x: (not x.critical, x.id))
    return chosen


def _lesson_tags(lesson: StandardLesson) -> dict[str, list[str]]:
    tags = {'role': list(lesson.roles) or list(ROLES), 'platform': list(lesson.platforms),
            'severity': [lesson.severity], 'standard': ['app-development-lessons']}
    if lesson.tasks:
        tags['task'] = list(lesson.tasks)
    return tags


def seed_standards(store: Any, doc: StandardsDoc) -> dict[str, int]:
    """Upsert by stable LSN id. Never deletes, never touches other lessons, idempotent."""
    library = LessonsLibrary(store)
    added = updated = 0
    for lesson in doc.lessons:
        text = (f'[{lesson.id} {lesson.severity}] {lesson.title}. Required: {lesson.required} '
                f'Verify: {lesson.verification}')
        result = library.upsert(id=lesson.id, kind='lesson', text=text, tags=_lesson_tags(lesson),
                                replay={'standard_revision': doc.revision, 'status': lesson.status,
                                        'evidence': lesson.evidence})
        added += result == 'added'
        updated += result == 'updated'
    return {'added': added, 'updated': updated}


def render_standards_section(lessons: list[StandardLesson], revision: str | None,
                             max_chars: int = MAX_SECTION_CHARS) -> str:
    if not lessons:
        return ''
    head = f'Shared standards (App Development Lessons & Standards {revision or "?"}). {AUTHORITY_NOTE}\n'
    out = head
    for lesson in lessons:
        line = f'- {lesson.id} [{lesson.severity}] {lesson.title}: {lesson.required}\n'
        if len(out) + len(line) > max_chars and not lesson.critical:
            continue
        out += line
    return out


def _selection_from_library(store: Any, role: str, platforms: set[str], task: str | None):
    """Select seeded standards lessons (in the library) for a role, using the stored tags."""
    task_words = set(_words(task or ''))
    rows = []
    for row in LessonsLibrary(store).list_lessons():
        if not STANDARD_ID.fullmatch(row['id']) or 'severity' not in row['tags']:
            continue
        tags = row['tags']
        critical = 'critical' in tags['severity']
        if not critical:
            if role not in tags.get('role', []):
                continue
            if 'all' not in tags.get('platform', []) and not (set(tags.get('platform', [])) & platforms):
                continue
            if task_words and tags.get('task') and not (set(tags['task']) & task_words):
                continue
        rows.append((not critical, row['id'], row))
    rows.sort(key=lambda x: (x[0], x[1]))
    return [r for _, _, r in rows]


def standards_prompt_section(store: Any, *, role: str, project: dict[str, Any] | None = None,
                             task: str | None = None, max_chars: int = MAX_SECTION_CHARS) -> tuple[str, list[str]]:
    """Prompt text and lesson IDs for one role, from the seeded library (no I/O beyond the store)."""
    rows = _selection_from_library(store, role.casefold(), detect_platforms(project), task)
    if not rows:
        return '', []
    revision = next((r['replay'].get('standard_revision') for r in rows), None)
    out = f'Shared standards (App Development Lessons & Standards {revision or "?"}). {AUTHORITY_NOTE}\n'
    ids = []
    for row in rows:
        line = f"- {row['text']}\n"
        if len(out) + len(line) > max_chars and 'critical' not in row['tags']['severity']:
            continue
        out += line
        ids.append(row['id'])
    return out, ids


def resolve_project(store: Any, project_id: str | None = None, repo: str | None = None) -> dict[str, Any] | None:
    """Resolve the project by exact id, then by exact owner/repo. A bare PR number never selects a repo."""
    if project_id:
        found = store.get_project(project_id)
        if found:
            return found
    if repo:
        for project in store.list_projects():
            if str(project.get('repo', '')).casefold() == repo.casefold():
                return project
    return None


def qualify_pr(project: dict[str, Any], number: int) -> str:
    """Repo-qualified PR reference, e.g. nightshift-desktop#80 (never a bare number)."""
    repo = str(project.get('repo') or project.get('id'))
    return f"{repo.rsplit('/', 1)[-1]}#{int(number)}"


def _startup_standards(store: Any, events: Any, *, project_id: str | None = None, repo: str | None = None,
                      moment: str = 'start', drive_fetcher: Callable[[], str] | None = None,
                      task: str | None = None, phase_id: str | None = None) -> dict[str, Any]:
    """Resolve project first, then load + seed + log standards for every role. Best effort."""
    project = resolve_project(store, project_id, repo)
    local_path = project.get('local_path') if project else None
    if drive_fetcher is None:
        drive_fetcher = setting_drive_fetcher(store)
    loaded = load_standards(drive_fetcher=drive_fetcher, local_path=local_path)
    by_role: dict[str, list[str]] = {}
    seeded = {'added': 0, 'updated': 0}
    if loaded.doc is not None:
        seeded = seed_standards(store, loaded.doc)
        platforms = detect_platforms(project)
        for role in ROLES:
            by_role[role] = [x.id for x in select_standards(loaded.doc, role=role, platforms=platforms, task=task)]
    selected = sorted({i for ids in by_role.values() for i in ids})
    payload = {'moment': moment, 'source': loaded.source, 'revision': loaded.revision,
               'fallback': loaded.fallback, 'project_id': project['id'] if project else project_id,
               'repo': project.get('repo') if project else repo, 'lesson_ids': selected,
               'roles': by_role, 'seeded': seeded, 'warning': loaded.warning}
    text = (f"Lessons loaded at {moment}: source {loaded.source}, revision {loaded.revision or 'none'}, "
            f"{len(selected)} lessons ({', '.join(selected) or 'none'})"
            + (', fallback in use' if loaded.fallback and loaded.doc else '') + '.')
    try:
        events.emit(Event(kind='lessons.startup', plain_text=text, phase_id=phase_id, payload=payload))
        if loaded.warning:
            events.emit(Event(kind='lessons.warning', level='warn', plain_text=loaded.warning,
                              phase_id=phase_id, payload={'source': loaded.source}))
    except Exception:
        pass
    return payload


def startup_standards(store: Any, events: Any, **kwargs: Any) -> dict[str, Any] | None:
    """Best-effort wrapper: a lessons failure must never block project import or a run."""
    try:
        return _startup_standards(store, events, **kwargs)
    except Exception as exc:
        try:
            events.emit(Event(kind='lessons.warning', level='warn', phase_id=kwargs.get('phase_id'),
                              plain_text=f'Lessons could not be loaded at {kwargs.get("moment", "start")}: {type(exc).__name__}.'))
        except Exception:
            pass
        return None


_ISSUE_ROW = re.compile(r'^\|\s*(OPEN-NS-\d{3})\s*\|(.+)\|\s*$', re.M)


def parse_open_issues(text: str) -> dict[str, str]:
    """Map OPEN-NS-### to its status ('open' unless a row says Verified/Closed)."""
    issues = {}
    for m in _ISSUE_ROW.finditer(text):
        cells = [c.strip() for c in m.group(2).split('|')]
        status = cells[2].casefold() if len(cells) > 2 else 'open'
        issues[m.group(1)] = 'verified' if status.startswith(('verified', 'closed')) else 'open'
    return issues


def validate_no_open_as_verified(doc: StandardsDoc, issues: dict[str, str]) -> None:
    """Raise ValueError if a Verified lesson cites an issue that is still Open."""
    for lesson in doc.lessons:
        if not lesson.status.casefold().startswith('verified'):
            continue
        cited = set(re.findall(r'OPEN-NS-\d{3}', f'{lesson.status} {lesson.evidence} {lesson.owner}'))
        still_open = sorted(i for i in cited if issues.get(i, 'open') == 'open')
        if still_open:
            raise ValueError(f'{lesson.id} is Verified but cites open issue(s): {", ".join(still_open)}')


def verified_fixes(doc: StandardsDoc, issues: dict[str, str]) -> list[str]:
    """Lesson IDs that may be reported as Verified fixes (never anything tied to an Open issue)."""
    validate_no_open_as_verified(doc, issues)
    return [l.id for l in doc.lessons if l.status.casefold().startswith('verified')]
