from datetime import datetime

import pytest

from nightshift.events import Event, EventBus
from nightshift.ledger import classify_error, classify_errors, derive_errors, derive_timeline
from nightshift.lessons import ERROR_TAXONOMY
from nightshift.store import Store


def stamp(n):
    return f'2026-11-30T00:00:{n:02d}+00:00'


@pytest.fixture
def db(tmp_path):
    with Store(tmp_path / 'ledger.db') as store:
        store.migrate()
        with store.connection:
            store.connection.execute("INSERT INTO projects (id,name,repo,local_path,created_at,updated_at) VALUES ('p','P','r','x',?,?)", (stamp(0), stamp(0)))
            store.connection.execute("INSERT INTO plans (id,project_id,title,created_at,updated_at) VALUES ('plan','p','Plan',?,?)", (stamp(0), stamp(0)))
            store.connection.execute("INSERT INTO phases (id,plan_id,title,branch) VALUES ('phase','plan','Phase','branch')")
        store.create_task_with_contract(task_id='task', phase_id='phase', plan_id='plan', title='Task', branch='branch')
        yield store


def emit(store, n, kind, *, level='info', phase='phase'):
    return EventBus(store).emit(Event(kind=kind, plain_text=kind, level=level, phase_id=phase, ts=stamp(n)))


def attempt(store, stage, start, end, outcome='ok', rc=0):
    return store.record_task_attempt(task_id='task', stage=stage, role='coder', engine_id='fake',
                                     provider='fake', started_at=stamp(start), finished_at=stamp(end),
                                     outcome=outcome, rc=rc)


def test_timeline_coverage_from_recorded_events_and_attempts(db):
    start = emit(db, 0, 'run.started', phase=None)
    emit(db, 1, 'phase.started')
    emit(db, 2, 'phase.implementing')
    first = attempt(db, 'CODE', 3, 5)
    fix1 = attempt(db, 'FIX', 7, 8)
    fix2 = attempt(db, 'FIX', 9, 10)
    emit(db, 6, 'runner.completed')
    emit(db, 11, 'ci.waiting')
    emit(db, 12, 'ci.started')
    emit(db, 13, 'ci.rerun')
    emit(db, 14, 'review.started')
    emit(db, 15, 'review.completed')
    emit(db, 16, 'owner.waiting')
    emit(db, 17, 'quota.exhausted')
    emit(db, 18, 'internet.down')
    emit(db, 19, 'sleep.paused')
    emit(db, 20, 'phase.merging')
    emit(db, 21, 'release.started')
    emit(db, 22, 'release.published')
    emit(db, 23, 'run.finished', phase=None)
    assert db.verify_event_chain()
    intervals = derive_timeline(db, start)
    assert intervals[0]['start'] == stamp(0)
    assert intervals[-1]['end'] == stamp(23)
    assert all(a['end'] == b['start'] for a, b in zip(intervals, intervals[1:]))
    assert all(datetime.fromisoformat(i['start']) < datetime.fromisoformat(i['end']) for i in intervals)
    assert {i['kind'] for i in intervals} == {'unattributed', 'coding', 'fix', 'ci_wait', 'ci_run', 'ci_rerun', 'review', 'owner_wait', 'quota_wait', 'internet_down', 'sleep_pause', 'merge', 'release'}
    assert {i['attempt_id'] for i in intervals if i['kind'] == 'fix'} == {fix1, fix2}
    code = next(i for i in intervals if i['attempt_id'] == first)
    assert (code['phase'], code['task'], code['stage'], code['engine']) == ('phase', 'task', 'CODE', 'fake')
    assert all(i['classification'] == 'waiting' for i in intervals if i['kind'] in {'ci_wait', 'owner_wait', 'quota_wait', 'internet_down', 'sleep_pause'})
    assert all(i['classification'] == 'working' for i in intervals if i['kind'] in {'coding', 'fix', 'review', 'ci_run', 'ci_rerun', 'merge', 'release'})
    assert all(i['classification'] == 'unknown' for i in intervals if i['kind'] == 'unattributed')


def test_overlap_and_completed_pause_are_deterministic(db):
    start = emit(db, 0, 'run.started')
    emit(db, 1, 'phase.implementing')
    attempt(db, 'CODE', 2, 8)
    later = attempt(db, 'REVIEW', 4, 6)
    emit(db, 9, 'run.paused')
    intervals = derive_timeline(db, start)
    assert [(i['start'], i['end']) for i in intervals if i['attempt_id'] == later] == [(stamp(4), stamp(6))]
    assert intervals[-1]['end'] == stamp(9)


def test_empty_missing_and_invalid_runs(db):
    assert derive_timeline(db, 1) == []
    assert derive_errors(db, 1) == {'classified': [], 'unclassified': []}
    start = emit(db, 0, 'run.started')
    assert derive_timeline(db, start) == []
    emit(db, 1, 'run.started')
    assert derive_timeline(db, start) == []


@pytest.mark.parametrize(('value', 'category'), [
    ('ci.failed', 'ci_test_failure'), ('build_failed', 'build_failure'), ('p1', 'review_p1'),
    ('p2', 'review_p2'), ('timed_out', 'timeout'), ('quota.exhausted', 'quota'),
    ('auth_loss', 'login'), ('network_error', 'internet'), ('merge_conflict', 'merge_conflict'),
    ('flaky_infra', 'flaky'), ('branch_protection.missing', 'gate_blocked'), ('owner_rejected', 'owner_rejected'),
])
def test_error_mapping(value, category):
    assert classify_error(value) == category
    assert category in ERROR_TAXONOMY


def test_errors_preserve_unknown_and_failed_records(db):
    start = emit(db, 0, 'run.started')
    emit(db, 1, 'quota.exhausted', level='warn')
    emit(db, 2, 'new.failure', level='error')
    attempt(db, 'CODE', 3, 4, outcome='retry', rc=1)
    emit(db, 5, 'run.finished')
    result = derive_errors(db, start)
    assert [r['error_type'] for r in result['classified']] == ['quota']
    assert {r['value'] for r in result['unclassified']} == {'new.failure', 'retry'}
    assert classify_errors([{'source': 'guard', 'value': 'new_guard'}])['classified'][0]['error_type'] == 'gate_blocked'


def test_historical_block_and_guard_are_retained_after_resume(db):
    start = emit(db, 0, 'run.started')
    with db.connection:
        db.connection.execute("INSERT INTO task_transitions (task_id,from_status,to_status,idempotency_key,reason,actor,created_at) VALUES ('task','RUNNING','BLOCKED','key','previous_unknown_block','engine',?)", (stamp(2),))
        db.connection.execute("INSERT INTO guard_results (phase_id,guard,passed,detail,created_at) VALUES ('phase','new_guard',0,'failed',?)", (stamp(3),))
        db.connection.execute("INSERT INTO guard_results (phase_id,guard,passed,detail,created_at) VALUES ('phase','passed_guard',1,'ok',?)", (stamp(3),))
    emit(db, 4, 'run.finished')
    result = derive_errors(db, start)
    assert [(r['value'], r['error_type']) for r in result['classified']] == [('new_guard', 'gate_blocked')]
    assert [r['value'] for r in result['unclassified']] == ['previous_unknown_block']


def test_current_failure_reason_is_not_dropped(db):
    start = emit(db, 0, 'run.started')
    with db.connection:
        db.connection.execute("UPDATE tasks SET failure_reason = 'new_failure', updated_at = ? WHERE id = 'task'", (stamp(2),))
    emit(db, 3, 'run.finished')
    assert [r['value'] for r in derive_errors(db, start)['unclassified']] == ['new_failure']


def test_scoped_summaries_and_lesson_feed(db):
    from nightshift.ledger import summarize_ledger, lesson_error_occurrences
    from nightshift.lessons import LessonsLibrary
    start = emit(db, 0, 'run.started')
    emit(db, 1, 'phase.implementing')
    attempt(db, 'CODE', 2, 3, outcome='timeout', rc=1)
    emit(db, 4, 'ci.waiting')
    emit(db, 5, 'timeout', level='error')
    emit(db, 6, 'unknown.problem', level='error')
    emit(db, 7, 'run.finished')
    summary = summarize_ledger(db, 'night', start)
    assert summary['time_seconds'] == {'unknown': 1, 'working': 3, 'waiting': 3}
    assert summary['time_by_kind']['ci_wait'] == 3
    assert summary['errors_by_type'] == {'timeout': 2, 'unclassified': 1}
    assert summary['errors_by_engine'] == {'fake': 1}
    assert summary['repeat_errors'] == [{'error_type': 'timeout', 'signature': 'timeout', 'occurrences': 2}]
    assert len(summary['unclassified']) == 1
    phase = summarize_ledger(db, 'phase', 'phase')
    assert phase['time_seconds'] == {'working': 3, 'waiting': 3}
    assert phase['errors_by_type'] == summary['errors_by_type']
    assert summarize_ledger(db, 'night', '2026-11-30') == summary
    assert summarize_ledger(db, 'project', 'p')['time_seconds'] == {}
    library = LessonsLibrary(db)
    library.add(id='l', kind='lesson', text='Avoid timeout', tags={'error_type': ['timeout']}, replay={'x': 1}, created_at=stamp(1))
    occurrences = lesson_error_occurrences(db, 'night', start)
    assert len(occurrences) == 2
    for entry in occurrences:
        library.record_occurrence(entry['tag'], occurred_at=entry['occurred_at'])
    assert library.repeat_mistake_rate() == {'occurrences': 2, 'repeats': 2, 'rate': 1.0}
    with pytest.raises(ValueError):
        summarize_ledger(db, 'invalid', 'p')


def test_project_runs_use_persisted_marker(db):
    from nightshift.ledger import summarize_ledger
    start = EventBus(db).emit(Event(kind='run.started', plain_text='Started run for P (project p).', ts=stamp(0)))
    emit(db, 1, 'phase.implementing')
    emit(db, 3, 'run.finished')
    assert summarize_ledger(db, 'project', 'p') == summarize_ledger(db, 'night', start)
    assert summarize_ledger(db, 'project', 'missing')['time_seconds'] == {}



def test_bridge_ledger_calls_and_validation(db):
    from nightshift.bridge import BridgeAPI
    from nightshift.modules.registry import ModuleRegistry
    bridge = BridgeAPI(db, EventBus(db), ModuleRegistry())
    start = emit(db, 0, 'run.started')
    emit(db, 1, 'phase.implementing')
    emit(db, 2, 'timeout', level='error')
    emit(db, 3, 'run.finished')
    assert bridge.call('ledger.timeline', {'runId': start})['data'] == derive_timeline(db, start)
    assert bridge.call('ledger.summary', {'scope': 'phase', 'id': 'phase'})['data']['errors_by_type'] == {'timeout': 1}
    assert bridge.call('ledger.errors', {'scope': 'night', 'id': start})['data']['classified'][0]['error_type'] == 'timeout'
    assert not bridge.call('ledger.timeline', {})['ok']
    assert not bridge.call('ledger.summary', {'scope': 'bad', 'id': 'x'})['ok']


def test_digest_and_phone_show_latest_completed_run(db, tmp_path):
    from nightshift.engine.deck import generate_deck_data, write_morning_digest
    from nightshift.engine.phone_deck import build_phone_deck
    empty_phone = build_phone_deck(db, 'p')
    assert empty_phone['time_errors'] == 'No time or errors recorded yet.'
    empty_digest = write_morning_digest(tmp_path, 'P', []).read_text(encoding='utf-8')
    assert '## Time and errors\n\nNo time or errors recorded yet.' in empty_digest
    EventBus(db).emit(Event(kind='run.started', plain_text='Started run for P (project p).', ts=stamp(0)))
    emit(db, 1, 'phase.implementing')
    emit(db, 3, 'ci.waiting')
    emit(db, 4, 'timeout', level='error')
    emit(db, 5, 'unknown.problem', level='error')
    emit(db, 6, 'run.finished')
    expected = 'Working: 2 s; waiting: 3 s; top errors: timeout: 1; unclassified: 1.'
    assert build_phone_deck(db, 'p')['time_errors'] == expected
    deck = generate_deck_data(db, 'p')
    assert deck['time_errors'] == expected
    assert expected in write_morning_digest(tmp_path, 'P', [], deck).read_text(encoding='utf-8')


@pytest.mark.parametrize('activity', ['ci_wait', 'ci_run', 'ci_rerun', 'merge', 'release',
                                       'owner_wait', 'quota_wait', 'internet_down', 'sleep_pause'])
def test_paired_timing_markers_and_unmatched_start(db, activity):
    start = emit(db, 0, 'run.started')
    emit(db, 1, f'timing.{activity}.start')
    emit(db, 3, f'timing.{activity}.end')
    emit(db, 4, f'timing.{activity}.start')
    emit(db, 6, 'run.finished')
    intervals = derive_timeline(db, start)
    measured = next(i for i in intervals if i['kind'] == activity)
    assert (measured['start'], measured['end']) == (stamp(1), stamp(3))
    assert measured['classification'] == ('waiting' if activity in {'ci_wait', 'owner_wait', 'quota_wait', 'internet_down', 'sleep_pause'} else 'working')
    assert intervals[-1]['kind'] == 'unattributed'
    assert intervals[-1]['end'] == stamp(6)
    assert all(a['end'] == b['start'] for a, b in zip(intervals, intervals[1:]))


def test_timed_activity_closes_on_exception_and_ignores_emission_errors():
    from nightshift.events import timed_activity
    events = []
    bus = EventBus()
    bus.subscribe('*', events.append)
    with pytest.raises(ValueError), timed_activity(bus, 'merge', phase_id='phase'):
        raise ValueError('operation failed')
    assert [event.kind for event in events] == ['timing.merge.start', 'timing.merge.end']
    assert events[0].payload['activity'] == 'merge'
    bus.subscribe('*', lambda event: (_ for _ in ()).throw(RuntimeError('subscriber failed')))
    with timed_activity(bus, 'release'):
        pass


def test_automatic_occurrences_deduplicate_and_keep_unknown(db):
    from nightshift.ledger import record_run_lesson_occurrences
    from nightshift.lessons import LessonsLibrary

    library = LessonsLibrary(db)
    library.add(id='timeout', kind='lesson', text='Avoid timeout', tags={'error_type': ['timeout']}, replay={'x': 1}, created_at=stamp(3))
    start = emit(db, 0, 'run.started')
    attempt(db, 'CODE', 1, 2, outcome='timeout', rc=1)
    emit(db, 2, 'timeout', level='error')
    emit(db, 4, 'unknown.problem', level='error')
    emit(db, 5, 'run.finished')
    record_run_lesson_occurrences(db, start)
    record_run_lesson_occurrences(db, start)
    rows = [dict(row) for row in db.connection.execute('SELECT tag, occurred_at FROM lesson_occurrences ORDER BY tag')]
    assert rows == [{'tag': 'timeout', 'occurred_at': stamp(2)}, {'tag': 'unclassified', 'occurred_at': stamp(4)}]
    assert library.repeat_mistake_rate() == {'occurrences': 2, 'repeats': 0, 'rate': 0.0}
