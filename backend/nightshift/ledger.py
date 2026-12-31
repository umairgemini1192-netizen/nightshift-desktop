"""Derive a run's time and error ledger from durable records.

Event payloads are not persisted. Unknown time is deliberately unattributed, and
attempts take precedence over event-derived state when their timestamps overlap.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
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


def _derive_timeline_from_events(store: Store, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive a non-overlapping timeline partition from a pre-sliced completed run's events."""
    if not events or events[0]['kind'] != 'run.started':
        return []
    if events[-1]['kind'] not in ('run.finished', 'run.stopped', 'run.paused'):
        return []
    event_times = [_time(e['ts']) for e in events]
    start, end = event_times[0], event_times[-1]
    if end <= start:
        return []
    if any(a > b for a, b in zip(event_times, event_times[1:])):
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
    pending: dict[tuple[str, str | None], list[tuple[datetime, dict[str, Any]]]] = {}
    timed = []
    for event, ev_ts in zip(events, event_times):
        parts = event['kind'].split('.')
        if len(parts) != 3 or parts[0] != 'timing' or parts[1] not in timing_kinds:
            continue
        key = (parts[1], event['phase_id'])
        if parts[2] == 'start':
            pending.setdefault(key, []).append((ev_ts, event))
        elif parts[2] == 'end' and pending.get(key):
            begin_ts, begin = pending[key].pop()
            timed.append((begin_ts, ev_ts, parts[1], begin))
    for (activity, _), starts in pending.items():
        for begin_ts, begin in starts:
            timed.append((begin_ts, end, 'unattributed', begin))
    boundaries = {start, end}
    boundaries.update(event_times)
    for a_start, a_end, _, _ in attempts:
        boundaries.update((max(start, a_start), min(end, a_end)))
    points = sorted(boundaries)
    result: list[dict[str, Any]] = []
    ev_idx = 0
    num_events = len(events)
    state = None
    state_ts: datetime | None = None
    last_timing_ts: datetime | None = None
    for left, right in zip(points, points[1:]):
        if right <= left:
            continue
        while ev_idx < num_events and event_times[ev_idx] <= left:
            ev = events[ev_idx]
            ev_ts = event_times[ev_idx]
            if ev['kind'] in _EVENT_STATES:
                state = ev
                state_ts = ev_ts
            if ev['kind'].startswith('timing.'):
                last_timing_ts = ev_ts
            ev_idx += 1
        kind = _EVENT_STATES[state['kind']] if state else 'unattributed'
        phase = state['phase_id'] if state else None
        task_id = stage = engine = attempt_id = None
        markers = [t for t in timed if t[0] <= left and t[1] >= right]
        if markers:
            _, _, kind, marker = max(markers, key=lambda t: (t[0], t[3]['id']))
            phase = marker['phase_id']
        elif state and state_ts is not None and last_timing_ts is not None and last_timing_ts >= state_ts:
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


def derive_timeline(store: Store, run_start_id: int) -> list[dict[str, Any]]:
    """Return a non-overlapping partition for a completed run identified by start event ID.

    A missing start or end produces no result. Ties use event insertion order;
    overlapping attempts are resolved deterministically by latest start then ID.
    """
    end_row = store.connection.execute(
        "SELECT id, kind FROM events WHERE id > ? AND kind IN ('run.finished', 'run.stopped', 'run.paused', 'run.started') ORDER BY id LIMIT 1",
        (run_start_id,),
    ).fetchone()
    if end_row is None or end_row['kind'] == 'run.started':
        return []
    events = [dict(r) for r in store.connection.execute(
        'SELECT * FROM events WHERE id >= ? AND id <= ? ORDER BY id', (run_start_id, end_row['id']))]
    if not events or events[0]['id'] != run_start_id or events[0]['kind'] != 'run.started':
        return []
    return _derive_timeline_from_events(store, events)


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
    'review_p1': ('unresolved_p1_findings',),
    'invalid_output': ('invalid_review_output',),
    'merge_conflict': ('base_branch_moved',),
}
_TEXT_RULES = (
    ('review_p1', ('unresolved [p1]', 'unresolved p1', 'blocking [p1]')),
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
    empty = {'classified': [], 'unclassified': []}
    end_row = store.connection.execute(
        "SELECT id, kind FROM events WHERE id > ? AND kind IN ('run.finished', 'run.stopped', 'run.paused', 'run.started') ORDER BY id LIMIT 1",
        (run_start_id,),
    ).fetchone()
    if end_row is None or end_row['kind'] == 'run.started':
        return empty
    events = [dict(r) for r in store.connection.execute(
        'SELECT * FROM events WHERE id >= ? AND id <= ? ORDER BY id', (run_start_id, end_row['id']))]
    if not events or events[0]['id'] != run_start_id or events[0]['kind'] != 'run.started':
        return empty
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


_HALT_CAUSE_COPY: dict[str, tuple[str, str]] = {
    'ci_test_failure': (
        'Tests failed in CI',
        'Run the failing test command locally or inspect the failed CI step log before resuming the phase.',
    ),
    'build_failure': (
        'Project build failed',
        'Check the build output for missing dependencies or compile errors, fix them, and push a clean commit.',
    ),
    'review_p1': (
        'Reviewer found a blocking issue',
        'Address the reviewer findings on the branch and push the fix so the review can pass.',
    ),
    'review_p2': (
        'Reviewer requested changes',
        'Address the reviewer notes on the branch and push the updated commit.',
    ),
    'timeout': (
        'Step timed out',
        'Split the phase into smaller steps or increase the phase timeout in Plan Builder.',
    ),
    'quota': (
        'AI engine hit its usage limit',
        'Add another fallback engine to the ladder or wait until the engine reset time before resuming.',
    ),
    'login': (
        'Tool sign-in expired',
        'Open Logins on Mission Control and sign in again to refresh the tool credentials.',
    ),
    'internet': (
        'Network or GitHub connection failed',
        'Check your internet connection and GitHub or CI access, then resume the paused run.',
    ),
    'merge_conflict': (
        'Branch has a merge conflict',
        'Update the phase branch from main and resolve the conflicting files before retrying.',
    ),
    'flaky': (
        'Flaky check failed',
        'Re-run the flaky check from the phase card; if it repeats, stabilize the test.',
    ),
    'gate_blocked': (
        'Safety gate blocked the phase',
        'Review the blocked guard or missing required check in Settings, then resume once satisfied.',
    ),
    'owner_rejected': (
        'Paused for your review',
        'Update the phase prompt or changes to match your feedback, then resume.',
    ),
    'invalid_output': (
        'AI returned invalid output',
        'Retry the step or switch to another engine in the ladder that formats output reliably.',
    ),
    'circuit_breaker': (
        'Repeated failures tripped the safety stop',
        'Inspect the repeated error in Runs & History, fix the root cause, and resume the phase.',
    ),
}
_DEFAULT_HALT_COPY = (
    'Phase halted unexpectedly',
    'Inspect the phase details and error log in Runs & History, fix the blocker, and resume.',
)


def _elapsed_seconds(start_ts: str | None, end_ts: str | None) -> float:
    if not start_ts or not end_ts:
        return 0.0
    try:
        return max(0.0, (_time(str(end_ts)) - _time(str(start_ts))).total_seconds())
    except ValueError:
        return 0.0


def _classify_halt_reason(reason: str) -> str:
    """Classify a halt reason string, falling back to colon-delimited prefix/suffix segments."""
    text = str(reason or '').strip()
    if not text:
        return 'unclassified'
    lowered = text.casefold()
    if 'stop.flag' in lowered or lowered == 'owner_pause':
        return 'owner_stop'
    category = classify_error(text)
    if category != 'unclassified':
        return category
    if ':' in text:
        head, tail = (part.strip() for part in text.split(':', 1))
        for candidate in (head, tail):
            if candidate:
                category = classify_error(candidate)
                if category != 'unclassified':
                    return category
    return 'unclassified'


_HALT_STATUSES = frozenset(('parked', 'blocked', 'failed'))
_GENERIC_HALT_CATEGORIES = frozenset(('unclassified', 'parked', 'blocked', 'failed'))


def _phase_record_from_store(
    store: Store,
    phase: dict[str, Any],
    *,
    plan_project_map: dict[str, str],
    timeline_seconds_by_phase: dict[str, float],
    run_errors_by_phase: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    phase_id = str(phase['id'])
    plan_id = str(phase.get('plan_id') or '')
    project_id = plan_project_map.get(plan_id, '')
    status = str(phase.get('status') or 'pending')

    steps = store.list_steps(phase_id)
    tasks = store.list_tasks_for_phase(phase_id)
    attempts: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []
    for task in tasks:
        for row in store.connection.execute(
            'SELECT * FROM task_attempts WHERE task_id = ? ORDER BY id', (task['id'],)
        ):
            attempts.append(dict(row))
        for row in store.connection.execute(
            "SELECT * FROM task_transitions WHERE task_id = ? AND to_status IN ('BLOCKED', 'FAILED') ORDER BY id",
            (task['id'],),
        ):
            transitions.append(dict(row))

    # Engine: prefer coder/implementer task_attempts -> implement steps -> any step -> phase assignment.
    engine = ''
    for a in attempts:
        role = str(a.get('role') or '').lower()
        stage = str(a.get('stage') or '').upper()
        if role in ('implementer', 'coder') or stage in ('CODE', 'CODING', 'IMPLEMENT'):
            engine = str(a.get('engine_id') or a.get('provider') or '')
    if not engine:
        for s in steps:
            if str(s.get('kind') or '').lower() in ('implement', 'code', 'coding') and s.get('runner'):
                engine = str(s['runner'])
    if not engine:
        for s in steps:
            if s.get('runner'):
                engine = str(s['runner'])
    if not engine:
        assign = store.connection.execute(
            'SELECT planned_engine, override_engine FROM phase_assignments WHERE phase_id = ?',
            (phase_id,),
        ).fetchone()
        if assign:
            engine = str(assign['override_engine'] or assign['planned_engine'] or '')

    # Reviewer: prefer latest review evidence -> reviewer task_attempts -> review steps -> router_decisions.
    reviewer = ''
    if tasks:
        evidence_rows = store.connection.execute(
            "SELECT e.metadata_json, e.source FROM evidence_records e "
            "JOIN tasks t ON e.task_id = t.id "
            "WHERE t.phase_id = ? AND e.kind = 'review' "
            "ORDER BY e.id DESC",
            (phase_id,),
        ).fetchall()
        for row in evidence_rows:
            meta_raw = row['metadata_json'] or '{}'
            try:
                meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
            except Exception:
                meta = {}
            candidate = str(meta.get('reviewer_engine') or meta.get('reviewer_provider') or '').strip()
            if not candidate:
                src = str(row['source'] or '').strip()
                if src.startswith('review:'):
                    candidate = src[len('review:'):].strip()
            if candidate:
                reviewer = candidate
                break
    if not reviewer:
        for a in attempts:
            role = str(a.get('role') or '').lower()
            stage = str(a.get('stage') or '').upper()
            if role == 'reviewer' or stage == 'REVIEW':
                reviewer = str(a.get('engine_id') or a.get('provider') or '')
    if not reviewer:
        for s in steps:
            if str(s.get('kind') or '').lower() == 'review' and s.get('runner'):
                reviewer = str(s['runner'])
    if not reviewer:
        row = store.connection.execute(
            "SELECT rd.chosen FROM router_decisions rd JOIN steps s ON rd.step_id = s.id "
            "WHERE s.phase_id = ? AND rd.role = 'reviewer' AND rd.chosen <> 'BLOCKED' "
            "ORDER BY rd.id DESC LIMIT 1",
            (phase_id,),
        ).fetchone()
        if row and row['chosen']:
            reviewer = str(row['chosen'])

    # Retries: derive from tasks, attempts, phase attempt counter, and failed steps without double counting.
    attempt_count = sum(int(t.get('attempt_count') or 0) for t in tasks)
    ci_fix = sum(int(t.get('ci_fix_rounds') or 0) for t in tasks)
    rev_fix = sum(int(t.get('review_fix_rounds') or 0) for t in tasks)
    task_retries = (max(0, attempt_count - len(tasks)) if attempt_count > 0 else 0) + ci_fix + rev_fix
    attempt_retries = sum(
        1 for a in attempts
        if str(a.get('stage') or '').upper() in ('FIX', 'CI_FIX', 'REVIEW_FIX')
        or str(a.get('outcome') or '').lower() not in ('ok', 'success', 'accepted', 'passed', '')
    )
    phase_retries = max(0, int(phase.get('attempt') or 0) - 1)
    step_retries = sum(1 for s in steps if s.get('rc') not in (None, 0))
    retries = max(task_retries, attempt_retries, phase_retries, step_retries)

    # Minutes: prefer ledger timeline duration, then attempts, steps, and phase timestamps.
    total_seconds = timeline_seconds_by_phase.get(phase_id, 0.0)
    if total_seconds <= 0.0 and attempts:
        wall_sum = sum(max(0.0, float(a.get('wall_seconds') or 0.0)) for a in attempts)
        ts_sum = sum(_elapsed_seconds(a.get('started_at'), a.get('finished_at')) for a in attempts)
        total_seconds = max(wall_sum, ts_sum)
    if total_seconds <= 0.0 and steps:
        total_seconds = sum(_elapsed_seconds(s.get('started_at'), s.get('finished_at')) for s in steps)
    if total_seconds <= 0.0:
        total_seconds = _elapsed_seconds(phase.get('started_at'), phase.get('finished_at'))
    minutes = round(max(0.0, total_seconds) / 60.0, 2)

    # Exact halt cause only when the phase is currently parked, blocked, or failed.
    parked = store.get_parked(phase_id)
    is_halted = status.strip().lower() in _HALT_STATUSES
    halt_cause = ''
    halt_category = ''
    if is_halted:
        if parked and parked.get('reason'):
            halt_cause = str(parked['reason']).strip()
        if not halt_cause:
            for t in reversed(tasks):
                reason = str(t.get('failure_reason') or t.get('block_reason') or '').strip()
                if reason:
                    halt_cause = reason
                    break
        if not halt_cause and transitions:
            halt_cause = str(transitions[-1].get('reason') or '').strip()
        incidents = [
            dict(r) for r in store.connection.execute(
                'SELECT * FROM incidents WHERE phase_id = ? ORDER BY last_seen_at DESC, id DESC',
                (phase_id,),
            )
        ]
        if not halt_cause and incidents:
            inc = incidents[0]
            halt_cause = str(inc.get('untrusted_excerpt') or inc.get('category') or '').strip()
            halt_category = str(inc.get('category') or '')
        if not halt_cause:
            guards = [g for g in store.list_guard_results(phase_id) if not g.get('passed')]
            if guards:
                g = guards[-1]
                detail = str(g.get('detail') or '').strip()
                halt_cause = f"{g['guard']}: {detail}" if detail else str(g['guard'])
                halt_category = 'gate_blocked'
        if not halt_cause:
            phase_errs = run_errors_by_phase.get(phase_id, [])
            if phase_errs:
                last_err = phase_errs[-1]
                halt_cause = str(last_err.get('value') or '').strip()
                halt_category = str(last_err.get('error_type') or '')
        if halt_cause and (not halt_category or halt_category == 'unclassified'):
            classified = _classify_halt_reason(halt_cause)
            if classified == 'unclassified':
                for t in reversed(tasks):
                    br = str(t.get('block_reason') or '').strip()
                    if br:
                        br_cat = _classify_halt_reason(br)
                        if br_cat != 'unclassified':
                            classified = br_cat
                            break
            if classified != 'unclassified':
                halt_category = classified
            elif incidents and incidents[0].get('category'):
                halt_category = str(incidents[0]['category'])
            else:
                halt_category = classified

    recorded_at = str(
        phase.get('finished_at')
        or (parked.get('parked_at') if parked and is_halted else '')
        or (tasks[-1].get('updated_at') if tasks else '')
        or phase.get('started_at')
        or ''
    )

    return {
        'phase_id': phase_id,
        'phase_title': str(phase.get('title') or phase_id),
        'plan_id': plan_id,
        'project_id': project_id,
        'status': status,
        'engine': engine,
        'reviewer': reviewer,
        'retries': retries,
        'minutes': minutes,
        'halt_cause': halt_cause,
        'halt_category': halt_category,
        'recorded_at': recorded_at,
    }


def _partition_completed_runs(
    store: Store,
    project_id: str | None = None,
) -> list[list[dict[str, Any]]]:
    """Load events once and partition them into completed runs matching ``project_id``."""
    project = store.get_project(project_id) if project_id else None
    if project_id and not project:
        return []
    markers = (
        {
            f"Started run for {project['name']} (project {project_id}).",
            f"Started run for {project['name']}.",
        }
        if project
        else None
    )
    runs: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] | None = None
    for row in store.connection.execute('SELECT * FROM events ORDER BY id'):
        ev = dict(row)
        kind = ev['kind']
        if kind == 'run.started':
            current = [ev] if (markers is None or ev['plain_text'] in markers) else None
        elif kind in ('run.finished', 'run.stopped', 'run.paused'):
            if current is not None:
                current.append(ev)
                runs.append(current)
                current = None
        elif current is not None:
            current.append(ev)
    return runs


def phase_run_records(
    store: Store,
    *,
    run_start_id: int | None = None,
    plan_id: str | None = None,
    project_id: str | None = None,
    phase_id: str | None = None,
    night_date: str | None = None,
    statuses: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Build one complete run-log record per phase from existing ledger and incident data."""
    plan_project_map = {
        str(r['id']): str(r['project_id'])
        for r in store.connection.execute('SELECT id, project_id FROM plans')
    }

    timeline_seconds_by_phase: dict[str, float] = {}
    run_errors_by_phase: dict[str, list[dict[str, Any]]] = {}

    if run_start_id is not None:
        end_row = store.connection.execute(
            "SELECT id, kind FROM events WHERE id > ? AND kind IN ('run.finished', 'run.stopped', 'run.paused', 'run.started') ORDER BY id LIMIT 1",
            (run_start_id,),
        ).fetchone()
        if end_row is not None and end_row['kind'] != 'run.started':
            run_events = [dict(r) for r in store.connection.execute(
                'SELECT * FROM events WHERE id >= ? AND id <= ? ORDER BY id',
                (run_start_id, end_row['id']),
            )]
        else:
            run_events = [dict(r) for r in store.connection.execute(
                'SELECT * FROM events WHERE id >= ? ORDER BY id', (run_start_id,)
            )]
            end_index = next(
                (i for i, row in enumerate(run_events[1:], 1)
                 if row['kind'] in ('run.finished', 'run.stopped', 'run.paused', 'run.started')),
                None,
            )
            if end_index is not None:
                run_events = run_events[:end_index + 1]
        if not run_events or run_events[0]['id'] != run_start_id or run_events[0]['kind'] != 'run.started':
            return []
        try:
            for item in _derive_timeline_from_events(store, run_events):
                pid = item.get('phase')
                if pid:
                    timeline_seconds_by_phase[pid] = (
                        timeline_seconds_by_phase.get(pid, 0.0)
                        + _elapsed_seconds(item.get('start'), item.get('end'))
                    )
        except ValueError:
            pass
        try:
            errs = derive_errors(store, run_start_id)
            for err in errs['classified'] + errs['unclassified']:
                pid = _error_phase(store, err)
                if pid:
                    run_errors_by_phase.setdefault(pid, []).append(err)
        except ValueError:
            pass
        seen_ids: list[str] = []
        for ev in run_events:
            pid = ev.get('phase_id')
            if pid and pid not in seen_ids:
                seen_ids.append(pid)
        phases = [ph for pid in seen_ids if (ph := store.get_phase(pid)) is not None]
        if phase_id is not None:
            phases = [ph for ph in phases if str(ph['id']) == phase_id]
    elif night_date is not None:
        matching_runs = [
            run_events
            for run_events in _partition_completed_runs(store, project_id)
            if str(run_events[0].get('ts') or '')[:10] == night_date
        ]
        if not matching_runs:
            return []
        seen_ids = []
        for run_events in matching_runs:
            rid = int(run_events[0]['id'])
            for ev in run_events:
                pid = ev.get('phase_id')
                if pid and pid not in seen_ids:
                    seen_ids.append(pid)
            try:
                for item in _derive_timeline_from_events(store, run_events):
                    pid = item.get('phase')
                    if pid:
                        timeline_seconds_by_phase[pid] = (
                            timeline_seconds_by_phase.get(pid, 0.0)
                            + _elapsed_seconds(item.get('start'), item.get('end'))
                        )
            except ValueError:
                pass
            try:
                errs = derive_errors(store, rid)
                for err in errs['classified'] + errs['unclassified']:
                    pid = _error_phase(store, err)
                    if pid:
                        run_errors_by_phase.setdefault(pid, []).append(err)
            except ValueError:
                pass
        phases = [ph for pid in seen_ids if (ph := store.get_phase(pid)) is not None]
        if phase_id is not None:
            phases = [ph for ph in phases if str(ph['id']) == phase_id]
    else:
        if phase_id is not None:
            ph = store.get_phase(phase_id)
            phases = [ph] if ph is not None else []
            target_proj = project_id or (plan_project_map.get(str(ph['plan_id'])) if ph is not None else None)
        elif plan_id is not None:
            phases = store.list_phases(plan_id)
            target_proj = project_id or plan_project_map.get(str(plan_id))
        elif project_id is not None:
            phases = [
                ph
                for p in store.list_plans(project_id=project_id)
                for ph in store.list_phases(p['id'])
            ]
            target_proj = project_id
        else:
            phases = [dict(r) for r in store.connection.execute(
                'SELECT * FROM phases ORDER BY position, id'
            )]
            target_proj = None

        if statuses is not None:
            phases = [ph for ph in phases if str(ph.get('status') or '').strip().lower() in statuses]

        target_phase_ids = {str(ph['id']) for ph in phases}
        if target_phase_ids:
            for run_events in _partition_completed_runs(store, target_proj):
                if not any(ev.get('phase_id') in target_phase_ids for ev in run_events):
                    continue
                try:
                    for item in _derive_timeline_from_events(store, run_events):
                        pid = item.get('phase')
                        if pid in target_phase_ids:
                            timeline_seconds_by_phase[pid] = (
                                timeline_seconds_by_phase.get(pid, 0.0)
                                + _elapsed_seconds(item.get('start'), item.get('end'))
                            )
                except ValueError:
                    pass

    if statuses is not None:
        phases = [ph for ph in phases if str(ph.get('status') or '').strip().lower() in statuses]

    seen_phase_ids: set[str] = set()
    records: list[dict[str, Any]] = []
    for phase in phases:
        pid = str(phase['id'])
        if pid in seen_phase_ids:
            continue
        seen_phase_ids.add(pid)
        records.append(
            _phase_record_from_store(
                store,
                phase,
                plan_project_map=plan_project_map,
                timeline_seconds_by_phase=timeline_seconds_by_phase,
                run_errors_by_phase=run_errors_by_phase,
            )
        )
    return records


def weekly_halt_report(
    store: Store,
    *,
    project_id: str | None = None,
    days: int = 7,
    now: datetime | None = None,
    phase_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the weekly top-3 halt-cause report with one plain-English proposed fix each.

    Counts actual halt records (task BLOCKED/FAILED transitions, phase halt events, and
    currently parked/blocked/failed phases) whose timestamps fall inside the window,
    attributed to each record's own phase and project.
    """
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = ref_now - timedelta(days=max(1, days))

    phase_project_map: dict[str, str] = {}
    phase_title_map: dict[str, str] = {}
    for r in store.connection.execute(
        'SELECT ph.id, ph.title, pl.project_id FROM phases ph JOIN plans pl ON ph.plan_id = pl.id'
    ):
        pid_key = str(r['id'])
        phase_project_map[pid_key] = str(r['project_id'] or '')
        phase_title_map[pid_key] = str(r['title'] or '')

    counts: dict[str, int] = {}
    phases_by_cause: dict[str, set[str]] = {}
    recorded_halts: list[tuple[str, str, datetime]] = []

    def _add_halt(pid: str, category: str, ts_dt: datetime, *, dedupe_seconds: float = 0.0) -> None:
        if category == 'owner_stop':
            return
        if category in _GENERIC_HALT_CATEGORIES:
            category = 'unclassified'
        if dedupe_seconds > 0.0 and pid:
            for prev_pid, prev_cat, prev_dt in recorded_halts:
                if prev_pid == pid and prev_cat == category and abs((ts_dt - prev_dt).total_seconds()) <= dedupe_seconds:
                    return
        recorded_halts.append((pid, category, ts_dt))
        counts[category] = counts.get(category, 0) + 1
        if pid:
            phases_by_cause.setdefault(category, set()).add(pid)

    # 1. Actual task block/failure transitions inside the window.
    for row in store.connection.execute(
        """
        SELECT tt.reason, tt.created_at, t.phase_id, t.block_reason, pl.project_id
        FROM task_transitions tt
        JOIN tasks t ON tt.task_id = t.id
        JOIN plans pl ON t.plan_id = pl.id
        WHERE tt.to_status IN ('BLOCKED', 'FAILED')
        ORDER BY tt.created_at ASC, tt.id ASC
        """
    ):
        rec_proj = str(row['project_id'] or '')
        if project_id and rec_proj != project_id:
            continue
        ts_raw = str(row['created_at'] or '')
        if not ts_raw:
            continue
        try:
            ts_dt = _time(ts_raw).astimezone(timezone.utc)
        except ValueError:
            continue
        if ts_dt < cutoff or ts_dt > ref_now:
            continue
        category = _classify_halt_reason(str(row['reason'] or ''))
        if category == 'unclassified' and row['block_reason']:
            category = _classify_halt_reason(str(row['block_reason'] or ''))
        _add_halt(str(row['phase_id'] or ''), category, ts_dt)

    # 2. Explicit phase halt events (phase.parked / phase.blocked / phase.failed) inside the window.
    phase_task_reasons: dict[str, list[str]] = {}
    for row in store.connection.execute(
        """
        SELECT t.phase_id, t.block_reason, t.failure_reason
        FROM tasks t
        JOIN plans pl ON t.plan_id = pl.id
        WHERE (? IS NULL OR pl.project_id = ?)
          AND ((t.block_reason IS NOT NULL AND t.block_reason <> '')
               OR (t.failure_reason IS NOT NULL AND t.failure_reason <> ''))
        ORDER BY t.updated_at DESC, t.id DESC
        """,
        (project_id, project_id),
    ):
        pid_key = str(row['phase_id'] or '')
        if not pid_key:
            continue
        for field in ('failure_reason', 'block_reason'):
            val = str(row[field] or '').strip()
            if val:
                phase_task_reasons.setdefault(pid_key, []).append(val)

    for row in store.connection.execute(
        """
        SELECT kind, phase_id, plain_text, ts
        FROM events
        WHERE kind IN ('phase.parked', 'phase.blocked', 'phase.failed')
        ORDER BY ts ASC, id ASC
        """
    ):
        pid = str(row['phase_id'] or '')
        ev_proj = phase_project_map.get(pid, '')
        if project_id and ev_proj != project_id:
            continue
        ts_raw = str(row['ts'] or '')
        if not ts_raw:
            continue
        try:
            ts_dt = _time(ts_raw).astimezone(timezone.utc)
        except ValueError:
            continue
        if ts_dt < cutoff or ts_dt > ref_now:
            continue
        reason_text = str(row['plain_text'] or '').strip()
        phase_title = phase_title_map.get(pid, '')
        exact_prefix = f"Parked {phase_title}: " if phase_title else ''
        if exact_prefix and reason_text.startswith(exact_prefix):
            reason_text = reason_text[len(exact_prefix):].strip()
        elif reason_text.startswith('Parked ') and ':' in reason_text:
            reason_text = reason_text.split(':', 1)[1].strip()
        category = _classify_halt_reason(reason_text)
        if category == 'unclassified':
            if pid and any(
                prev_pid == pid and abs((ts_dt - prev_dt).total_seconds()) <= 60.0
                for prev_pid, _prev_cat, prev_dt in recorded_halts
            ):
                continue
            for fallback_reason in phase_task_reasons.get(pid, ()):
                fallback_cat = _classify_halt_reason(fallback_reason)
                if fallback_cat != 'unclassified':
                    category = fallback_cat
                    break
        _add_halt(pid, category, ts_dt, dedupe_seconds=60.0)

    # 3. Currently parked, blocked, or failed phases inside the window (if not already counted above).
    records = (
        phase_records
        if phase_records is not None
        else phase_run_records(store, project_id=project_id, statuses=_HALT_STATUSES)
    )
    for rec in records:
        if str(rec.get('status') or '').strip().lower() not in _HALT_STATUSES:
            continue
        if not rec.get('halt_cause'):
            continue
        ts_raw = str(rec.get('recorded_at') or '')
        if not ts_raw:
            continue
        try:
            ts_dt = _time(ts_raw).astimezone(timezone.utc)
        except ValueError:
            continue
        if ts_dt < cutoff or ts_dt > ref_now:
            continue
        pid = str(rec['phase_id'])
        category = rec.get('halt_category') or _classify_halt_reason(rec['halt_cause'])
        if category in _GENERIC_HALT_CATEGORIES:
            category = 'unclassified'
        if any(
            prev_pid == pid
            and (prev_cat == category or abs((ts_dt - prev_dt).total_seconds()) <= 60.0)
            for prev_pid, prev_cat, prev_dt in recorded_halts
        ):
            continue
        _add_halt(pid, category, ts_dt, dedupe_seconds=60.0)

    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:3]
    causes: list[dict[str, Any]] = []
    for category, count in ranked:
        title, proposed_fix = _HALT_CAUSE_COPY.get(category, _DEFAULT_HALT_COPY)
        affected = len(phases_by_cause.get(category, set()))
        times_word = 'time' if count == 1 else 'times'
        if affected > 0:
            phase_word = 'phase' if affected == 1 else 'phases'
            summary = f"Halted {count} {times_word} across {affected} {phase_word} in the last {days} days."
        else:
            summary = f"Halted {count} {times_word} in the last {days} days."
        causes.append({
            'cause': category,
            'title': title,
            'count': count,
            'affected_phases': affected,
            'summary': summary,
            'proposed_fix': proposed_fix,
        })

    total_halts = sum(counts.values())
    if not causes:
        plain_text = f"No phase halts recorded in the last {days} days."
    else:
        plain_text = ' '.join(
            f"{idx}. {item['title']} ({item['count']}): {item['proposed_fix']}"
            for idx, item in enumerate(causes, 1)
        )

    return {
        'window_days': days,
        'generated_at': ref_now.isoformat(),
        'total_halts': total_halts,
        'causes': causes,
        'plain_text': plain_text,
    }
