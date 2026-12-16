"""Save a lesson whenever a phase stops, so the library learns from every park."""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

from nightshift.lessons import ERROR_TAXONOMY, LessonsLibrary
from nightshift.store import Store


def save_stop_lesson(store: Store, phase_id: str, reason: str, next_step: str) -> str | None:
    """Remember why a phase stopped: what stopped, the cause and the fix. Best effort; never raises.

    The prompt text is fixed wording. The reason is untrusted data and lives only in ``replay``.
    Returns the lesson id, or None when nothing could be saved.
    """
    try:
        from nightshift.incidents import normalize_signature, sanitize_excerpt
        from nightshift.ledger import classify_error

        category = classify_error(str(reason or ''), detail=str(reason or ''))
        if category not in ERROR_TAXONOMY or category == 'unclassified':
            category = 'parked'
        signature = normalize_signature(category, reason)
        digest = hashlib.sha256(signature.encode('utf-8')).hexdigest()[:12]
        lesson_id = f'stop-{phase_id}-{digest}'[:160]
        phase = store.get_phase(phase_id) or {}
        title = sanitize_excerpt(phase.get('title') or phase_id, 80)
        fix = sanitize_excerpt(next_step or 'Inspect the phase and resume', 160)
        tags: dict[str, list[str]] = {'stage': ['implement', 'ci_fix', 'review_fix'], 'error_type': [category]}
        project_id = (store.get_plan(str(phase['plan_id'])) or {}).get('project_id') if phase.get('plan_id') else None
        if project_id:
            tags['project'] = [str(project_id)]
        library = LessonsLibrary(store)
        now = datetime.now(timezone.utc)
        seen, last_seen = 1, now.isoformat()
        for old in library.list_lessons(include_archived=True):
            if old['id'] == lesson_id:
                seen = int(old['replay'].get('seen') or 1)
                prior = str(old['replay'].get('last_seen') or '')
                try:
                    # One park can be saved several times in a moment (stacked phases); count it once.
                    if not prior or (now - datetime.fromisoformat(prior)).total_seconds() > 60:
                        seen += 1
                    else:
                        last_seen = prior
                except ValueError:
                    seen += 1
                break
        library.upsert(
            id=lesson_id,
            kind='lesson',
            text=f"'{title}' stopped ({category.replace('_', ' ')}). Suggested fix: {fix}."[:600],
            tags=tags,
            replay={'phase': phase_id, 'category': category, 'next_step': fix, 'signature': signature,
                    'seen': seen, 'last_seen': last_seen,
                    'untrusted_reason': sanitize_excerpt(reason, 400)},
        )
        return lesson_id
    except Exception:
        logging.getLogger(__name__).warning('Could not save the stop lesson for %s.', phase_id, exc_info=True)
        return None


def known_fix_for_park(store: Store, reason: str, project_id: str | None = None) -> dict | None:
    """A fix suggested by earlier stops with the same signature, once that stop has been seen at least twice.

    Returns ``{'seen': n, 'fix': text}`` or None. It only reads saved lessons: nothing here proves a fix worked.
    """
    try:
        from nightshift.incidents import normalize_signature
        from nightshift.ledger import classify_error

        category = classify_error(str(reason or ''), detail=str(reason or ''))
        if category not in ERROR_TAXONOMY or category == 'unclassified':
            category = 'parked'
        signature = normalize_signature(category, reason)
        total, fix, newest = 0, '', ''
        for lesson in LessonsLibrary(store).list_lessons():
            replay = lesson['replay']
            if replay.get('signature') != signature:
                continue
            # A lesson tagged for another project is not evidence for this one.
            projects = lesson['tags'].get('project') or []
            if project_id and projects and str(project_id) not in projects:
                continue
            total += int(replay.get('seen') or 1)
            if str(replay.get('last_seen') or '') >= newest and replay.get('next_step'):
                newest, fix = str(replay.get('last_seen') or ''), str(replay['next_step'])
        if total >= 2 and fix:
            return {'seen': total, 'fix': fix}
    except Exception:
        logging.getLogger(__name__).warning('Could not look up a known fix.', exc_info=True)
    return None
