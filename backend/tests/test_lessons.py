from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from nightshift.lessons import LessonsLibrary, render_prompt_section
from nightshift.store import Store


@pytest.fixture
def library(tmp_path):
    with Store(tmp_path / 'lessons.db') as store:
        store.migrate()
        yield LessonsLibrary(store)


def test_seed_replays_each_recorded_scenario(library, tmp_path):
    assert library.seed() == 13
    lessons = library.list_lessons()
    nodes = [str(Path(__file__).parent / lesson['replay']['pytest'].split('::')[0]) + '::' + lesson['replay']['pytest'].split('::')[1] for lesson in lessons]
    assert len(set(nodes)) == len(lessons)
    result = subprocess.run([sys.executable, '-m', 'pytest', '-q', '--basetemp', str(tmp_path / 'replay'), *nodes], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f'{len(lessons)} passed' in result.stdout


def test_selection_cap_and_archive_approval(library):
    library.seed()
    tags = {'project': ['NIGHTSHIFT'], 'stage': ['ci']}
    selected = library.select_relevant_lessons(tags, 1000)
    assert {x['id'] for x in selected} == {'circleci', 'revision', 'ci-head-pytest'}
    assert library.select_relevant_lessons({'project': ['another'], 'stage': ['ci']}, 1000) == []
    assert len(render_prompt_section(library.select_relevant_lessons(tags, 100))) <= 100
    assert library.select_relevant_lessons(tags, 0) == []
    with pytest.raises(sqlite3.IntegrityError):
        with library.store.connection:
            library.store.connection.execute("UPDATE lessons SET archived_at = 'now' WHERE id = 'circleci'")
    with pytest.raises(sqlite3.IntegrityError):
        with library.store.connection:
            library.store.connection.execute("DELETE FROM lessons WHERE id = 'circleci'")
    request = library.request_archive('circleci', 'requester')
    with pytest.raises(ValueError):
        library.approve_archive(request, ' ')
    library.approve_archive(request, 'owner')
    assert {x['id'] for x in library.select_relevant_lessons(tags, 1000)} == {'revision', 'ci-head-pytest'}
    assert library.store.connection.execute('SELECT approved_by FROM archive_requests WHERE id = ?', (request,)).fetchone()[0] == 'owner'
    with pytest.raises(ValueError):
        library.approve_archive(request, 'owner')


def test_import_is_additive_idempotent_and_conflicts_roll_back(library, tmp_path):
    assert library.seed() == 13
    assert library.seed() == 0
    with Store(tmp_path / 'other.db') as other:
        other.migrate()
        target = LessonsLibrary(other)
        assert target.import_library(library.export_library()) == 13
        assert target.import_library(library.export_library()) == 0
        payload = json.loads(library.export_library())
        new = dict(payload['lessons'][0], id='new')
        payload['lessons'][0]['text'] = 'conflict'
        payload['lessons'].insert(0, new)
        with pytest.raises(ValueError):
            target.import_library(json.dumps(payload))
        assert len(target.list_lessons()) == 13


def test_repeat_rate_uses_tag_and_strict_creation_time(library):
    library.seed()
    library.record_occurrence('ci', occurred_at='2026-11-26T00:00:00+00:00')
    library.record_occurrence('CI', occurred_at='2026-11-27T00:00:00+00:00')
    library.record_occurrence('ci', occurred_at='2026-11-28T00:00:00+00:00')
    library.record_occurrence('other', occurred_at='2026-11-28T00:00:00+00:00')
    assert library.repeat_mistake_rate() == {'occurrences': 4, 'repeats': 1, 'rate': .25}


@pytest.mark.parametrize('field,value', [('id', None), ('id', '  '), ('text', 5), ('text', '  ')])
def test_add_rejects_invalid_strings_and_normalizes(library, field, value):
    item = dict(id='  x  ', kind='lesson', text='  text  ', tags={'stage': ['CI']}, replay={'pytest': 'scenario'})
    bad = dict(item, **{field: value})
    with pytest.raises(ValueError):
        library.add(**bad)
    library.add(**item)
    row = library.list_lessons()[0]
    assert (row['id'], row['text']) == ('x', 'text')


def test_multi_dimension_selection(library):
    library.add(id='a', kind='check', text='A', tags={'stage': ['ci'], 'language': ['python']}, replay={'pytest': 'a'})
    library.add(id='b', kind='check', text='B', tags={'stage': ['ci'], 'language': ['rust']}, replay={'pytest': 'b'})
    assert [row['id'] for row in library.select_relevant_lessons({'stage': ['CI'], 'language': ['python']}, 1000)] == ['a']


@pytest.mark.parametrize('item', [None, [], 'text', 1, {'id': 'x'}, {'id': 'x', 'kind': 'lesson', 'text': None, 'tags': {'stage': ['ci']}, 'replay': {'pytest': 'a'}, 'created_at': '2026-01-01T00:00:00+00:00'}, {'id': 'x', 'kind': 'lesson', 'text': 'a', 'tags': {'stage': ['ci']}, 'replay': {'pytest': 'a'}, 'created_at': '2026-01-01T00:00:00+00:00', 'extra': True}])
def test_import_rejects_malformed_items(library, item):
    with pytest.raises(ValueError):
        library.import_library(json.dumps({'version': 1, 'lessons': [item]}))
    assert library.list_lessons(include_archived=True) == []


def test_archive_insert_guard_and_portable_status(library, tmp_path):
    library.seed()
    with pytest.raises(sqlite3.IntegrityError):
        with library.store.connection:
            library.store.connection.execute("INSERT INTO lessons VALUES ('bad', 'lesson', 'text', '{}', '{}', 'now', 'now')")
    request = library.request_archive('circleci', 'requester')
    library.approve_archive(request, 'owner')
    assert 'circleci' not in {row['id'] for row in library.list_lessons()}
    exported = json.loads(library.export_library())
    assert next(row for row in exported['lessons'] if row['id'] == 'circleci')['archived_at']
    with Store(tmp_path / 'portable.db') as store:
        store.migrate()
        target = LessonsLibrary(store)
        target.import_library(json.dumps(exported))
        assert 'circleci' not in {row['id'] for row in target.list_lessons()}
        assert target.import_library(json.dumps(exported)) == 0
    exported['archive_requests'] = []
    with Store(tmp_path / 'unapproved.db') as store:
        store.migrate()
        target = LessonsLibrary(store)
        target.import_library(json.dumps(exported))
        assert 'circleci' in {row['id'] for row in target.list_lessons()}


def test_archive_reason_survives_reopen_and_export(library):
    library.seed()
    request = library.request_archive('circleci', ' requester ', ' obsolete ')
    pending = LessonsLibrary(library.store).pending_archive_requests()
    assert pending[0]['id'] == request
    assert pending[0]['reason'] == 'obsolete'
    assert pending[0]['requested_by'] == 'requester'
    library.approve_archive(request, 'owner')
    assert library.pending_archive_requests() == []
    assert json.loads(library.export_library())['archive_requests'][0]['reason'] == 'obsolete'


def test_import_archive_request_normalizes_strings(library):
    library.seed()
    payload = json.loads(library.export_library())
    payload['archive_requests'] = [dict(id=' req ', lesson_id=' circleci ', requested_by=' requester ',
        requested_at=' 2026-01-01T00:00:00Z ', approved_by=' owner ',
        approved_at=' 2026-01-02T00:00:00+00:00 ', reason=' old ')]
    assert library.import_library(json.dumps(payload)) == 0
    assert library.import_library(json.dumps(payload)) == 0
    row = json.loads(library.export_library())['archive_requests'][0]
    assert row == dict(id='req', lesson_id='circleci', requested_by='requester',
        requested_at='2026-01-01T00:00:00Z', approved_by='owner',
        approved_at='2026-01-02T00:00:00+00:00', reason='old')


@pytest.mark.parametrize('change', [
    None, [], {'requested_at': 'invalid'}, {'requested_at': '2026-01-01T00:00:00'},
    {'requested_at': '2026-01-01x00:00:00+00:00'},
    {'approved_at': 'invalid'}, {'approved_at': '2026-01-02T00:00:00'},
    {'approved_at': None}, {'lesson_id': 'not-imported'}, {'reason': 1}, {'extra': 'x'},
])
def test_import_rejects_invalid_archive_requests_atomically(library, change):
    library.seed()
    payload = json.loads(library.export_library())
    payload['lessons'].append(dict(payload['lessons'][0], id='new'))
    request = dict(id='req', lesson_id='circleci', requested_by='requester',
        requested_at='2026-01-01T00:00:00Z', approved_by='owner', approved_at='2026-01-02T00:00:00Z')
    if isinstance(change, dict):
        request.update(change)
    else:
        request = change
    payload['archive_requests'] = [request]
    with pytest.raises(ValueError):
        library.import_library(json.dumps(payload))
    assert 'new' not in {row['id'] for row in library.list_lessons()}


def test_import_rejects_non_list_and_conflicting_request_id(library):
    library.seed()
    payload = json.loads(library.export_library())
    payload['archive_requests'] = {}
    with pytest.raises(ValueError):
        library.import_library(json.dumps(payload))
    request = library.request_archive('circleci', 'requester', 'first')
    payload['archive_requests'] = [dict(id=request, lesson_id='circleci', requested_by='requester',
        requested_at='2026-01-01T00:00:00Z', approved_by=None, approved_at=None, reason='other')]
    with pytest.raises(ValueError):
        library.import_library(json.dumps(payload))
    assert library.pending_archive_requests()[0]['reason'] == 'first'
