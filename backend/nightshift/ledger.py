"""Derive a run's time and error ledger from durable records.

Event payloads are not persisted. Unknown time is deliberately unattributed, and
attempts take precedence over event-derived state when their timestamps overlap.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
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
    # Pair markers by activity and phase. An unmatched start remains unknown until
    # the run ends; a partial observation is not evidence of its duration.
    timing_kinds = _WAITING | {'ci_run', 'ci_rerun', 'merge', 'release'}
    pending: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    timed = []
    for event in events:
        parts = event['kind'].split('.')
        if len(parts) != 3 or parts[0] != 'timing' or parts[1] not in timing_kinds:
            continue
        key = (parts[1], event['phase_id'])
        if parts[2] == 'start':
            pending.setdefault(key, []).append(event)
        elif parts[2] == 'end' and pending.get(key):
            begin = pending[key].pop()
            timed.append((_time(begin['ts']), _time(event['ts']), parts[1], begin))
    for (activity, _), starts in pending.items():
        for begin in starts:
            timed.append((_time(begin['ts']), end, 'unattributed', begin))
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
        markers = [t for t in timed if t[0] <= left and t[1] >= right]
        if markers:
            _, _, kind, marker = max(markers, key=lambda t: (t[0], t[3]['id']))
            phase = marker['phase_id']
        elif state and any(e['kind'].startswith('timing.') and _time(e['ts']) <= left
                           and _time(e['ts']) >= _time(state['ts']) for e in events):
            kind, phase = 'unattributed', None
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


# Added with the incident log. They are consulted only after every rule above has declined, so no value that was
# classified before can change category (tests/test_classifier_compat.py pins this). Specific values come first,
# then wording found in the event or reason text, then the generic event kinds that carry no reason of their own.
_SPECIFIC_ALIASES = {
    'gate_blocked': ('no_independent_reviewer', 'no_look_reviewer', 'look_review_failed',
                     'suspicious_zero_duration_check', 'awaiting_owner_approval'),
    'internet': ('preflight_backoff', 'ci_results_unreadable', 'evidence_download_failed', 'evidence_publish_failed',
                 'evidence_body_failed', 'evidence_rerun_failed', 'evidence_step_failed', 'pr_reconcile_blocked',
                 'ambiguous_remote_operation'),
    'quota': ('quota_waiting', 'no_fixer_available'),
    'invalid_output': ('invalid_review_output',),
    'merge_conflict': ('base_branch_moved',),
}
_TEXT_RULES = (
    ('invalid_output', ('not valid json', 'output invalid', 'output is not valid')),
    ('gate_blocked', ('independent reviewer', 'ci evidence rejected', 'owner approval')),
    ('quota', ('token budget exceeded', 'budget exceeded', 'no eligible engine', 'cooling down')),
    ('internet', ('pre-flight failed', 'gh pr list failed', 'api error', 'could not publish screenshot evidence', 'ls-remote')),
    ('merge_conflict', ('merge failed', 'merge conflict')),
    ('timeout', ('timed out',)),
)
_GENERIC_ALIASES = {
    'parked': ('phase_parked',),
    'recovery': ('task_recovered',),
    'circuit_breaker': ('circuit_breaker_tripped',),
    'configuration': ('routing_conflict', 'token_optimizer_warning', 'token_optimizer_isolation_probe', 'digest_failed'),
}


def classify_error(value: str, *, source: str = '', detail: str = '') -> str:
    """Classify a recorded event kind, reason, guard, or outcome conservatively.

    ``detail`` is optional free text from the same record (an event's text). It only helps values the older
    rules could not classify; it never changes a category those rules already assigned.
    """
    normalized = value.strip().casefold().replace('.', '_').replace('-', '_').replace(' ', '_')
    for category, aliases in _ERROR_ALIASES.items():
        if normalized in aliases:
            return category
    if source == 'guard' and normalized:
        return 'gate_blocked'
    for category, aliases in _SPECIFIC_ALIASES.items():
        if normalized in aliases:
            return category
    text = f'{value} {detail}'.casefold()
    for category, phrases in _TEXT_RULES:
        if any(phrase in text for phrase in phrases):
            return category
    for category, aliases in _GENERIC_ALIASES.items():
        if normalized in aliases:
            return category
    return 'unclassified'


def classify_errors(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Classify supplied error records, retaining every unknown for review.

    Records have a ``value`` and optional ``source``; all other fields are preserved.
    """
    classified: list[dict[str, Any]] = []
    unclassified: list[dict[str, Any]] = []
    for record in records:
        detail = record.get('record')
        detail = str(detail.get('plain_text') or '') if isinstance(detail, dict) and record.get('source') == 'event' else ''
        item = dict(record, error_type=classify_error(str(record.get('value') or ''), source=str(record.get('source') or ''), detail=detail))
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


def run_ids(store: Store, project_id: str | None = None) -> list[int]:
    """Find run starts; project identity comes from the persisted start marker."""
    project = store.get_project(project_id) if project_id else None
    if project_id and not project:
        return []
    markers = ({f"Started run for {project['name']} (project {project_id}).",
                f"Started run for {project['name']}."} if project else None)
    return [r['id'] for r in store.connection.execute(
        "SELECT id, plain_text FROM events WHERE kind = 'run.started' ORDER BY id")
        if markers is None or r['plain_text'] in markers]


def _error_phase(store: Store, item: dict[str, Any]) -> str | None:
    record = item['record']
    if record.get('phase_id'):
        return record['phase_id']
    task_id = record.get('task_id') or (record.get('id') if item['source'] in ('block_reason', 'failure_reason') else None)
    if task_id:
        row = store.connection.execute('SELECT phase_id FROM tasks WHERE id = ?', (task_id,)).fetchone()
        return row['phase_id'] if row else None
    return None


def scoped_ledger(store: Store, scope: str, identifier: str | int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select recorded intervals and errors for a phase, project, run ID, or UTC date.

    A night ID is either a run start event ID or the date prefix of its start timestamp.
    Project-wide run time includes unattributed intervals only when the start marker identifies the project.
    """
    if scope not in ('phase', 'night', 'project') or not str(identifier).strip():
        raise ValueError('scope must be phase, night, or project with an id')
    ids = run_ids(store, str(identifier) if scope == 'project' else None)
    if scope == 'night':
        key = str(identifier)
        ids = [i for i in ids if str(i) == key or store.connection.execute(
            'SELECT ts FROM events WHERE id = ?', (i,)).fetchone()['ts'][:10] == key]
    intervals, errors = [], []
    for run_id in ids:
        timeline = derive_timeline(store, run_id)
        result = derive_errors(store, run_id)
        records = result['classified'] + result['unclassified']
        if scope == 'phase':
            timeline = [i for i in timeline if i['phase'] == str(identifier)]
            records = [e for e in records if _error_phase(store, e) == str(identifier)]
        intervals.extend(timeline)
        errors.extend(records)
    return intervals, errors


def summarize_ledger(store: Store, scope: str, identifier: str | int) -> dict[str, Any]:
    """Summarize measured seconds and recorded errors without filling missing data."""
    intervals, errors = scoped_ledger(store, scope, identifier)
    totals: dict[str, float] = {}
    kinds: dict[str, float] = {}
    types: dict[str, int] = {}
    engines: dict[str, int] = {}
    signatures: dict[tuple[str, str], int] = {}
    for item in intervals:
        seconds = (_time(item['end']) - _time(item['start'])).total_seconds()
        totals[item['classification']] = totals.get(item['classification'], 0) + seconds
        kinds[item['kind']] = kinds.get(item['kind'], 0) + seconds
    for item in errors:
        category = item['error_type']
        types[category] = types.get(category, 0) + 1
        engine = item['record'].get('engine_id')
        if engine:
            engines[engine] = engines.get(engine, 0) + 1
        signature = str(item.get('value') or '').strip().casefold()
        if signature:
            key = (category, signature)
            signatures[key] = signatures.get(key, 0) + 1
    return {'time_seconds': totals, 'time_by_kind': kinds, 'errors_by_type': types,
            'errors_by_engine': engines,
            'repeat_errors': [{'error_type': k[0], 'signature': k[1], 'occurrences': n}
                              for k, n in sorted(signatures.items()) if n > 1],
            'unclassified': [e for e in errors if e['error_type'] == 'unclassified']}


def lesson_error_occurrences(store: Store, scope: str, identifier: str | int) -> list[dict[str, Any]]:
    """Expose timestamped error tags for the lessons occurrence feed.

    No writes are made: derived sources may describe the same failure more than once,
    so automatically recording them would inflate the existing rate.
    """
    _, errors = scoped_ledger(store, scope, identifier)
    result = []
    for item in errors:
        record = item['record']
        timestamp = record.get('ts') or record.get('created_at') or record.get('finished_at') or record.get('updated_at')
        if timestamp and item['error_type'] != 'unclassified':
            result.append({'tag': item['error_type'], 'occurred_at': timestamp,
                           'source': item['source'], 'record_id': record.get('id')})
    return result


def record_run_lesson_occurrences(store: Store, run_start_id: int) -> None:
    """Record derived failures once per phase, signature and UTC minute.

    Different durable sources can describe one failure. The minute bucket groups
    those records conservatively; matching failures in the same phase and minute
    may consequently be counted as one. IDs are stable across hook retries.
    """
    result = derive_errors(store, run_start_id)
    grouped: dict[str, tuple[str, str]] = {}
    for item in result['classified'] + result['unclassified']:
        record = item['record']
        timestamp = (record.get('ts') or record.get('created_at') or
                     record.get('finished_at') or record.get('updated_at') or record.get('started_at'))
        if not timestamp:
            raise ValueError('error record has no timestamp')
        when = _time(timestamp).astimezone(timezone.utc)
        bucket = when.replace(second=0, microsecond=0).isoformat()
        tag = item['error_type']
        signature = tag if tag != 'unclassified' else str(item.get('value') or '').strip().casefold().replace('.', '_').replace('-', '_').replace(' ', '_')
        phase = _error_phase(store, item)
        # Without a phase, retain source identity rather than merging unrelated errors.
        identity = phase if phase else [item['source'], record.get('id')]
        key = json.dumps([identity, tag, signature, bucket], separators=(',', ':'), ensure_ascii=False)
        occurrence_id = 'ledger:' + hashlib.sha256(key.encode('utf-8')).hexdigest()
        previous = grouped.get(occurrence_id)
        if previous is None or when < _time(previous[1]):
            excerpt = record.get('plain_text') if item['source'] == 'event' else item.get('value')
            grouped[occurrence_id] = (tag, when.isoformat(), str(item.get('value') or ''), phase, excerpt or '')
    with store.connection:
        for occurrence_id, (tag, timestamp, _value, _phase, _excerpt) in grouped.items():
            store.connection.execute(
                'INSERT OR IGNORE INTO lesson_occurrences (id, tag, occurred_at) VALUES (?, ?, ?)',
                (occurrence_id, tag, timestamp))
    _link_incidents(store, grouped)


def _link_incidents(store: Store, grouped: dict[str, tuple[str, str, str, str | None, Any]]) -> None:
    """Group the recorded occurrences into incidents. A failure here never loses the occurrences above."""
    try:
        from nightshift.incidents import IncidentLog
        log = IncidentLog(store)
        for occurrence_id, (tag, timestamp, value, phase, excerpt) in grouped.items():
            incident_id = log.upsert_incident(tag, value, excerpt=excerpt, phase_id=phase, seen_at=timestamp)
            log.link_occurrence(occurrence_id, incident_id)
    except Exception:
        logging.getLogger(__name__).warning('Could not group occurrences into incidents.', exc_info=True)


def time_errors_text(summary: dict[str, Any]) -> str:
    """Render a concise, safe status line from measured aggregates."""
    times, errors = summary['time_seconds'], summary['errors_by_type']
    if not times and not errors:
        return 'No time or errors recorded yet.'
    top = sorted(((k, v) for k, v in errors.items() if k != 'unclassified'), key=lambda x: (-x[1], x[0]))[:3]
    labels = ', '.join(f"{k.replace('_', ' ')}: {v}" for k, v in top) or 'none'
    return (f"Working: {times.get('working', 0):g} s; waiting: {times.get('waiting', 0):g} s; "
            f"top errors: {labels}; unclassified: {len(summary['unclassified'])}.")


def latest_project_summary(store: Store, project_id: str) -> dict[str, Any]:
    """Return the latest completed run for a project, or an empty summary."""
    for run_id in reversed(run_ids(store, project_id)):
        if derive_timeline(store, run_id):
            return summarize_ledger(store, 'night', run_id)
    return {'time_seconds': {}, 'time_by_kind': {}, 'errors_by_type': {},
            'errors_by_engine': {}, 'repeat_errors': [], 'unclassified': []}
