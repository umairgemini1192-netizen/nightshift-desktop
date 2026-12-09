"""Durable, portable lessons with explicit owner-approved archival."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nightshift.store import Store

ERROR_TAXONOMY = ('ci_test_failure', 'build_failure', 'review_p1', 'review_p2',
                  'timeout', 'quota', 'login', 'internet', 'merge_conflict',
                  'flaky', 'gate_blocked', 'owner_rejected', 'unclassified',
                  # Added with the failure log; every earlier value keeps its meaning.
                  'invalid_output', 'recovery', 'parked', 'circuit_breaker', 'configuration')

DIMENSIONS = frozenset({'project', 'language', 'file_area', 'stage', 'error_type',
                        'role', 'platform', 'task', 'severity', 'standard'})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tags(tags: dict[str, list[str]]) -> dict[str, list[str]]:
    if not isinstance(tags, dict) or not tags or set(tags) - DIMENSIONS:
        raise ValueError('tags must contain known dimensions')
    result = {}
    for key, values in tags.items():
        if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError('tag values must be nonempty strings')
        result[key] = sorted({v.strip().casefold() for v in values})
    return result


class LessonsLibrary:
    def __init__(self, store: Store):
        self.store = store

    def add(self, *, id: str, kind: str, text: str, tags: dict[str, list[str]], replay: dict[str, Any], created_at: str | None = None) -> None:
        if not isinstance(id, str) or not id.strip() or not isinstance(text, str) or not text.strip() or kind not in ('check', 'lesson') or not isinstance(replay, dict) or not replay:
            raise ValueError('lesson requires an id, kind, text, tags and replay')
        id, text = id.strip(), text.strip()
        created_at = created_at or _now()
        if datetime.fromisoformat(created_at.replace('Z', '+00:00')).utcoffset() is None:
            raise ValueError('timestamp must include timezone')
        with self.store.connection:
            self.store.connection.execute(
                'INSERT INTO lessons (id, kind, text, tags_json, replay_json, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                (id, kind, text, json.dumps(_tags(tags), sort_keys=True), json.dumps(replay, sort_keys=True), created_at))

    def upsert(self, *, id: str, kind: str, text: str, tags: dict[str, list[str]], replay: dict[str, Any]) -> str:
        """Insert or update one lesson by stable id. Keeps created_at and archived_at; never deletes.

        Returns 'added', 'updated' or 'unchanged'.
        """
        if not isinstance(id, str) or not id.strip() or not isinstance(text, str) or not text.strip() or kind not in ('check', 'lesson') or not isinstance(replay, dict) or not replay:
            raise ValueError('lesson requires an id, kind, text, tags and replay')
        id, text = id.strip(), text.strip()
        tags_json = json.dumps(_tags(tags), sort_keys=True)
        replay_json = json.dumps(replay, sort_keys=True)
        with self.store.connection:
            row = self.store.connection.execute('SELECT kind, text, tags_json, replay_json FROM lessons WHERE id = ?', (id,)).fetchone()
            if row is None:
                self.store.connection.execute(
                    'INSERT INTO lessons (id, kind, text, tags_json, replay_json, created_at) VALUES (?, ?, ?, ?, ?, ?)',
                    (id, kind, text, tags_json, replay_json, _now()))
                return 'added'
            if (row['kind'], row['text'], row['tags_json'], row['replay_json']) == (kind, text, tags_json, replay_json):
                return 'unchanged'
            self.store.connection.execute('UPDATE lessons SET kind = ?, text = ?, tags_json = ?, replay_json = ? WHERE id = ?',
                                          (kind, text, tags_json, replay_json, id))
            return 'updated'

    def list_lessons(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        query = 'SELECT * FROM lessons' + ('' if include_archived else ' WHERE archived_at IS NULL') + ' ORDER BY id'
        return [dict(id=r['id'], kind=r['kind'], text=r['text'], tags=json.loads(r['tags_json']),
                     replay=json.loads(r['replay_json']), created_at=r['created_at'], archived_at=r['archived_at'])
                for r in self.store.connection.execute(query)]

    def select_relevant_lessons(self, tags: dict[str, list[str]], max_chars: int) -> list[dict[str, Any]]:
        """Match shared dimensions, reject conflicts, and include only complete entries within the rendered cap."""
        query = _tags(tags)
        if max_chars < 0:
            raise ValueError('max_chars must be nonnegative')
        selected: list[dict[str, Any]] = []
        for lesson in self.list_lessons():
            shared = query.keys() & lesson['tags'].keys()
            if not shared or any(not set(query[k]).intersection(lesson['tags'][k]) for k in shared):
                continue
            candidate = selected + [lesson]
            if len(render_prompt_section(candidate)) <= max_chars:
                selected = candidate
        return selected

    def request_archive(self, lesson_id: str, requested_by: str, reason: str = '') -> str:
        if not isinstance(reason, str) or not requested_by.strip():
            raise ValueError('requester required')
        request_id = str(uuid.uuid4())
        with self.store.connection:
            self.store.connection.execute('INSERT INTO archive_requests (id, lesson_id, requested_by, requested_at, reason) VALUES (?, ?, ?, ?, ?)',
                                          (request_id, lesson_id.strip(), requested_by.strip(), _now(), reason.strip()))
        return request_id

    def pending_archive_requests(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.store.connection.execute(
            'SELECT id, lesson_id, reason, requested_by, requested_at FROM archive_requests '
            'WHERE approved_at IS NULL ORDER BY requested_at, id')]

    def approve_archive(self, request_id: str, owner: str) -> None:
        if not owner.strip():
            raise ValueError('owner approval required')
        now = _now()
        with self.store.connection:
            row = self.store.connection.execute('SELECT * FROM archive_requests WHERE id = ?', (request_id,)).fetchone()
            if row is None or row['approved_at'] is not None:
                raise ValueError('pending archive request required')
            self.store.connection.execute('UPDATE archive_requests SET approved_by = ?, approved_at = ? WHERE id = ?', (owner, now, request_id))
            self.store.connection.execute('UPDATE lessons SET archived_at = ? WHERE id = ? AND archived_at IS NULL', (now, row['lesson_id']))

    def record_occurrence(self, tag: str, *, occurred_at: str | None = None, id: str | None = None) -> None:
        if not tag.strip():
            raise ValueError('tag required')
        when = occurred_at or _now()
        dt = datetime.fromisoformat(when.replace('Z', '+00:00'))
        if dt.utcoffset() is None:
            raise ValueError('timestamp must include timezone')
        with self.store.connection:
            self.store.connection.execute('INSERT INTO lesson_occurrences VALUES (?, ?, ?)', (id or str(uuid.uuid4()), tag.strip().casefold(), when))

    def repeat_mistake_rate(self) -> dict[str, float | int]:
        """Fraction of occurrences whose tag belonged to a lesson created strictly earlier."""
        lessons = self.list_lessons(include_archived=True)
        rows = self.store.connection.execute('SELECT tag, occurred_at FROM lesson_occurrences').fetchall()
        earliest: dict[str, datetime] = {}
        for lesson in lessons:
            created = datetime.fromisoformat(lesson['created_at'].replace('Z', '+00:00'))
            for values in lesson['tags'].values():
                for tag in values:
                    earliest[tag] = min(earliest.get(tag, created), created)
        repeats = sum(1 for r in rows if r['tag'] in earliest and datetime.fromisoformat(r['occurred_at'].replace('Z', '+00:00')) > earliest[r['tag']])
        return {'occurrences': len(rows), 'repeats': repeats, 'rate': repeats / len(rows) if rows else 0.0}

    def export_library(self) -> str:
        lessons = self.list_lessons(include_archived=True)
        requests = [dict(row) for row in self.store.connection.execute(
            "SELECT * FROM archive_requests WHERE approved_by IS NOT NULL AND approved_at IS NOT NULL ORDER BY id")]
        return json.dumps({'version': 1, 'lessons': lessons, 'archive_requests': requests}, sort_keys=True)

    def import_library(self, payload: str) -> int:
        data = json.loads(payload)
        if (not isinstance(data, dict) or set(data) - {'version', 'lessons', 'archive_requests'}
                or data.get('version') != 1 or not isinstance(data.get('lessons'), list)
                or not isinstance(data.get('archive_requests', []), list)):
            raise ValueError('invalid library')
        conn = self.store.connection
        conn.execute('SAVEPOINT lesson_import')
        try:
            existing = {row['id']: row for row in self.list_lessons(include_archived=True)}
            imported = {}
            added = 0
            required = {'id', 'kind', 'text', 'tags', 'replay', 'created_at'}
            for item in data['lessons']:
                if not isinstance(item, dict) or set(item) not in (required, required | {'archived_at'}):
                    raise ValueError('invalid lesson fields')
                if (not isinstance(item['id'], str) or not item['id'].strip()
                        or not isinstance(item['text'], str) or not item['text'].strip()
                        or item['kind'] not in ('check', 'lesson')
                        or not isinstance(item['replay'], dict) or not item['replay']
                        or not isinstance(item['created_at'], str)
                        or (item.get('archived_at') is not None and not isinstance(item['archived_at'], str))):
                    raise ValueError('invalid lesson')
                dt = datetime.fromisoformat(item['created_at'].replace('Z', '+00:00'))
                if dt.utcoffset() is None:
                    raise ValueError('timestamp must include timezone')
                normalized = dict(item, id=item['id'].strip(), text=item['text'].strip(), tags=_tags(item['tags']))
                normalized.setdefault('archived_at', None)
                lesson_id = normalized['id']
                if lesson_id in imported:
                    raise ValueError('duplicate lesson id')
                imported[lesson_id] = normalized
                if lesson_id in existing:
                    if {k: v for k, v in existing[lesson_id].items() if k != 'archived_at'} != {k: v for k, v in normalized.items() if k != 'archived_at'}:
                        raise ValueError('conflicting lesson id')
                else:
                    conn.execute('INSERT INTO lessons VALUES (?, ?, ?, ?, ?, ?, NULL)',
                        (lesson_id, normalized['kind'], normalized['text'], json.dumps(normalized['tags'], sort_keys=True), json.dumps(normalized['replay'], sort_keys=True), normalized['created_at']))
                    added += 1
            approved = set()
            fields = {'id', 'lesson_id', 'requested_by', 'requested_at', 'approved_by', 'approved_at'}
            for request in data.get('archive_requests', []):
                if not isinstance(request, dict) or set(request) not in (fields, fields | {'reason'}):
                    raise ValueError('invalid archive request')
                request = dict(request)
                request.setdefault('reason', '')
                if (any(not isinstance(request[k], str) or not request[k].strip() for k in ('id', 'lesson_id', 'requested_by', 'requested_at'))
                        or any(request[k] is not None and (not isinstance(request[k], str) or not request[k].strip()) for k in ('approved_by', 'approved_at'))
                        or not isinstance(request['reason'], str)):
                    raise ValueError('invalid archive request')
                request = {k: v.strip() if isinstance(v, str) else v for k, v in request.items()}
                if bool(request['approved_by']) != bool(request['approved_at']) or request['lesson_id'] not in imported:
                    raise ValueError('invalid archive request')
                for key in ('requested_at', 'approved_at'):
                    value = request[key]
                    if value is not None:
                        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})', value):
                            raise ValueError('timestamp must be ISO 8601 with timezone')
                        if datetime.fromisoformat(value.replace('Z', '+00:00')).utcoffset() is None:
                            raise ValueError('timestamp must include timezone')
                prior = conn.execute('SELECT * FROM archive_requests WHERE id = ?', (request['id'],)).fetchone()
                if prior is not None and dict(prior) != request:
                    raise ValueError('conflicting archive request id')
                if prior is None:
                    conn.execute('INSERT INTO archive_requests (id, lesson_id, requested_by, requested_at, approved_by, approved_at, reason) VALUES (?, ?, ?, ?, ?, ?, ?)', tuple(request[k] for k in ('id', 'lesson_id', 'requested_by', 'requested_at', 'approved_by', 'approved_at', 'reason')))
                if request['approved_by'] and request['approved_at']:
                    approved.add(request['lesson_id'])
            for lesson_id, item in imported.items():
                if item['archived_at'] and lesson_id in approved:
                    conn.execute('UPDATE lessons SET archived_at = ? WHERE id = ? AND archived_at IS NULL', (item['archived_at'], lesson_id))
            conn.execute('RELEASE lesson_import')
            return added
        except Exception:
            conn.execute('ROLLBACK TO lesson_import')
            conn.execute('RELEASE lesson_import')
            raise

    def seed(self) -> int:
        return self.import_library(Path(__file__).with_name('lessons_seed.json').read_text(encoding='utf-8'))


def render_prompt_section(lessons: list[dict[str, Any]]) -> str:
    if not lessons:
        return ''
    return 'Relevant lessons:\n' + ''.join(f"- [{lesson['kind']}] {lesson['text']}\n" for lesson in lessons)
