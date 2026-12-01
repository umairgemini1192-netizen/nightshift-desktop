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
    assert library.seed() == 8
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
    assert {x['id'] for x in selected} == {'circleci', 'revision'}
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
    assert {x['id'] for x in library.select_relevant_lessons(tags, 1000)} == {'revision'}
    assert library.store.connection.execute('SELECT approved_by FROM archive_requests WHERE id = ?', (request,)).fetchone()[0] == 'owner'
    with pytest.raises(ValueError):
        library.approve_archive(request, 'owner')


def test_import_is_additive_idempotent_and_conflicts_roll_back(library, tmp_path):
    assert library.seed() == 8
    assert library.seed() == 0
    with Store(tmp_path / 'other.db') as other:
        other.migrate()
        target = LessonsLibrary(other)
        assert target.import_library(library.export_library()) == 8
        assert target.import_library(library.export_library()) == 0
        payload = json.loads(library.export_library())
        new = dict(payload['lessons'][0], id='new')
        payload['lessons'][0]['text'] = 'conflict'
        payload['lessons'].insert(0, new)
        with pytest.raises(ValueError):
            target.import_library(json.dumps(payload))
        assert len(target.list_lessons()) == 8


def test_repeat_rate_uses_tag_and_strict_creation_time(library):
    library.seed()
    library.record_occurrence('ci', occurred_at='2026-11-26T00:00:00+00:00')
    library.record_occurrence('CI', occurred_at='2026-11-27T00:00:00+00:00')
    library.record_occurrence('ci', occurred_at='2026-11-28T00:00:00+00:00')
    library.record_occurrence('other', occurred_at='2026-11-28T00:00:00+00:00')
    assert library.repeat_mistake_rate() == {'occurrences': 4, 'repeats': 1, 'rate': .25}
