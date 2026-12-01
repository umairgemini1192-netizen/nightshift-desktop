"""Derive a run's time and error ledger from durable records.

Event payloads are not persisted. Unknown time is deliberately unattributed, and
attempts take precedence over event-derived state when their timestamps overlap.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from nightshift.lessons import ERROR_TAXONOMY
from nightshift.store import Store


def _time(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.utcoffset() is None:
        raise ValueError('ledger timestamps must include a timezone')
    return result


# Only explicit state changes are used; ordinary informational events do not
# manufacture a duration. End markers clear the last known state.
_EVENT_STATES = {
    'phase.implementing': 'coding', 'runner.invoked': 'coding',
    'review.started': 'review', 'fix.started': 'fix',
    'ci.waiting': 'ci_wait', 'ci.started': 'ci_run', 'ci.rerun': 'ci_rerun',
    'phase.merging': 'merge', 'release.started': 'release',
    'owner.waiting': 'owner_wait', 'quota.exhausted': 'quota_wait',
    'internet.down': 'internet_down',
    'sleep.paused': 'sleep_pause',
    'phase.started': 'unattributed', 'phase.resumed': 'unattributed',
    'runner.completed': 'unattributed', 'phase.merged': 'unattributed',
    'phase.completed': 'unattributed', 'phase.parked': 'unattributed',
    'ci.completed': 'unattributed', 'review.completed': 'unattributed',
    'fix.completed': 'unattributed', 'release.published': 'unattributed',
    'internet.restored': 'unattributed', 'sleep.resumed': 'unattributed',
}
_STAGE_KINDS = {'CODE': 'coding', 'CODING': 'coding', 'REVIEW': 'review',
                'FIX': 'fix', 'CI_WAIT': 'ci_wait', 'CI_RUN': 'ci_run',
                'CI_RERUN': 'ci_rerun', 'MERGE': 'merge', 'RELEASE': 'release'}
_WAITING = {'ci_wait', 'owner_wait', 'quota_wait', 'internet_down', 'sleep_pause'}


def derive_timeline(store: Store, run_start_id: int) -> list[dict[str, Any]]:
    """Return a non-overlapping partition for a completed run identified by start event ID.

    A missing start or end produces no result. Ties use event insertion order;
    overlapping attempts are resolved deterministically by latest start then ID.
    """
    rows = [dict(r) for r in store.connection.execute(
        'SELECT * FROM events WHERE id >= ? ORDER BY id', (run_start_id,))]
    if not rows or rows[0]['id'] != run_start_id or rows[0]['kind'] != 'run.started':
        return []
    end_index = next((i for i, row in enumerate(rows[1:], 1)
                      if row['kind'] in ('run.finished', 'run.stopped', 'run.paused', 'run.started')), None)
    if end_index is None or rows[end_index]['kind'] == 'run.started':
        return []
    events = rows[:end_index + 1]
    start, end = _time(events[0]['ts']), _time(events[-1]['ts'])
    if end <= start:
        return []
    if any(_time(a['ts']) > _time(b['ts']) for a, b in zip(events, events[1:])):
        raise ValueError('run events are not in timestamp order')
    phase_ids = {e['phase_id'] for e in events if e['phase_id']}
    tasks = [t for phase in phase_ids for t in store.list_tasks_for_phase(phase)]
    attempts = []
    for task in tasks:
        # Query without the list API's pagination cap so no recorded attempt is lost.
        for row in store.connection.execute('SELECT * FROM task_attempts WHERE task_id = ? ORDER BY id', (task['id'],)):
            a = dict(row)
            if not a['finished_at']:
                continue
            a_start, a_end = _time(a['started_at']), _time(a['finished_at'])
            if a_end > a_start and a_start < end and a_end > start:
                attempts.append((a_start, a_end, a, task['phase_id']))
    boundaries = {start, end}
    boundaries.update(_time(e['ts']) for e in events)
    for a_start, a_end, _, _ in attempts:
        boundaries.update((max(start, a_start), min(end, a_end)))
    points = sorted(boundaries)
    result: list[dict[str, Any]] = []
    for left, right in zip(points, points[1:]):
        if right <= left:
            continue
        state = None
        for event in events:
            if _time(event['ts']) > left:
                break
            if event['kind'] in _EVENT_STATES:
                state = event
        kind = _EVENT_STATES[state['kind']] if state else 'unattributed'
        phase = state['phase_id'] if state else None
        task_id = stage = engine = attempt_id = None
        active = [a for a in attempts if a[0] <= left and a[1] >= right]
        if active:
            _, _, attempt, phase = max(active, key=lambda a: (a[0], a[2]['id']))
            task_id, stage, engine, attempt_id = attempt['task_id'], attempt['stage'], attempt['engine_id'] or None, attempt['id']
            kind = _STAGE_KINDS.get(stage.upper(), 'unattributed')
        item = {'start': left.isoformat(), 'end': right.isoformat(), 'phase': phase,
                'task': task_id, 'stage': stage, 'engine': engine, 'attempt_id': attempt_id, 'kind': kind,
                'classification': 'waiting' if kind in _WAITING else ('unknown' if kind == 'unattributed' else 'working')}
        if result and all(result[-1][k] == item[k] for k in item if k not in ('start', 'end')):
            result[-1]['end'] = item['end']
        else:
            result.append(item)
    return result


_ERROR_ALIASES = {
    'ci_test_failure': ('ci_test_failure', 'test_failure', 'tests_failed', 'ci_failed'),
    'build_failure': ('build_failure', 'build_failed'),
    'review_p1': ('review_p1', 'p1'), 'review_p2': ('review_p2', 'p2'),
    'timeout': ('timeout', 'timed_out'), 'quota': ('quota', 'quota_exhausted', 'quota_cooldown'),
    'login': ('login', 'auth_loss', 'authentication_failed'),
    'internet': ('internet', 'internet_down', 'network_error'),
    'merge_conflict': ('merge_conflict',), 'flaky': ('flaky', 'flaky_infra'),
    'gate_blocked': ('gate_blocked', 'guard_failed', 'branch_protection_missing', 'outside_allowed_globs'),
    'owner_rejected': ('owner_rejected',),
}


def classify_error(value: str, *, source: str = '') -> str:
    """Classify a recorded event kind, reason, guard, or outcome conservatively."""
    normalized = value.strip().casefold().replace('.', '_').replace('-', '_').replace(' ', '_')
    for category, aliases in _ERROR_ALIASES.items():
        if normalized in aliases:
            return category
    if source == 'guard' and normalized:
        return 'gate_blocked'
    return 'unclassified'


def classify_errors(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Classify supplied error records, retaining every unknown for review.

    Records have a ``value`` and optional ``source``; all other fields are preserved.
    """
    classified: list[dict[str, Any]] = []
    unclassified: list[dict[str, Any]] = []
    for record in records:
        item = dict(record, error_type=classify_error(str(record.get('value') or ''), source=str(record.get('source') or '')))
        (unclassified if item['error_type'] == 'unclassified' else classified).append(item)
    return {'classified': classified, 'unclassified': unclassified}


def derive_errors(store: Store, run_start_id: int) -> dict[str, list[dict[str, Any]]]:
    """Collect persisted errors within a completed run, retaining unknowns."""
    rows = [dict(r) for r in store.connection.execute(
        'SELECT * FROM events WHERE id >= ? ORDER BY id', (run_start_id,))]
    empty = {'classified': [], 'unclassified': []}
    if not rows or rows[0]['id'] != run_start_id or rows[0]['kind'] != 'run.started':
        return empty
    end_index = next ( (i for i, row in enumerate(rows[1:], 1)
                       if row['kind'] in ('run.finished', 'run.stopped', 'run.paused', 'run.started')), None)
    if end_index is None or rows[end_index]['kind'] == 'run.started':
        return empty
    events = rows[:end_index + 1]
    start, end = _time(events[0]['ts']), _time(events[-1]['ts'])
    records: list[dict[str, Any]] = []
    for event in events:
        if event['level'].lower() in ('error', 'warning', 'warn') or classify_error(event['kind']) != 'unclassified':
            records.append({'source': 'event', 'value': event['kind'], 'record': event})
    phases = {e['phase_id'] for e in events if e['phase_id']}
    for phase in phases:
        for guard in store.list_guard_results(phase):
            if not guard['passed'] and start <= _time(guard['created_at']) <= end:
                records.append({'source': 'guard', 'value': guard['guard'], 'record': guard})
        for task in store.list_tasks_for_phase(phase):
            for attempt in store.connection.execute('SELECT * FROM task_attempts WHERE task_id = ?', (task['id'],)):
                attempt = dict(attempt)
                if (_time(attempt['started_at']) <= end and
                        (not attempt['finished_at'] or _time(attempt['finished_at']) >= start) and
                        (attempt['outcome'].lower() not in ('ok', 'success', 'accepted', 'passed')
                         or (attempt['rc'] is not None and attempt['rc'] != 0))):
                    records.append({'source': 'outcome', 'value': attempt['outcome'], 'record': attempt})
            # Transitions retain prior blocks after the mutable task row is resumed.
            for row in store.connection.execute(
                    "SELECT * FROM task_transitions WHERE task_id = ? AND to_status IN ('BLOCKED', 'FAILED') ORDER BY id",
                    (task['id'],)):
                transition = dict(row)
                if start <= _time(transition['created_at']) <= end:
                    records.append({'source': 'transition', 'value': transition['reason'], 'record': transition})
            if start <= _time(task['updated_at']) <= end:
                for field in ('block_reason', 'failure_reason'):
                    if task[field]:
                        records.append({'source': field, 'value': task[field], 'record': task})
    return classify_errors(records)
