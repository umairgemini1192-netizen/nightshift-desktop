"""Durable incidents and recovery attempts: instrumentation only.

Nothing in this module decides or executes a remedy. It records what happened and what NightShift tried, so
later work can measure recovery honestly.

Trust boundary
--------------
Everything derived from logs, error text or event text is *untrusted data*. It is stored only in the
``untrusted_*`` columns, truncated and stripped of control characters, and is never read back into a prompt, a
playbook or an authorization decision by this module. Trusted fields (category, mechanism, remedy, status,
verification method) come from NightShift's own code and are drawn from fixed vocabularies.

Attempt outcomes
----------------
``STARTED``       the attempt began; no outcome yet. A crash leaves it here until ``reconcile_interrupted``.
``VERIFIED``      independent evidence confirmed the intended result. Requires a verification method.
``FAILED``        the same stop happened again, or the attempt itself failed.
``INCONCLUSIVE``  the outcome could not be established (paused, interrupted, evidence still pending).

Running a retry is never evidence of success: only ``VERIFIED`` counts as a successful recovery.
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from nightshift.store import Store

logger = logging.getLogger(__name__)

STATUSES = ("STARTED", "VERIFIED", "FAILED", "INCONCLUSIVE")
FINAL_STATUSES = ("VERIFIED", "FAILED", "INCONCLUSIVE")
EXCERPT_LIMIT = 300
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_VOLATILE = re.compile(r"\b[0-9a-f]{7,40}\b|\b\d[\d,.:]*\b|#\d+")
_SPACE = re.compile(r"\s+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_excerpt(value: Any, limit: int = EXCERPT_LIMIT) -> str:
    """Make log text safe to store as data: no control characters, one line, bounded length."""
    text = _CONTROL.sub(" ", str(value or ""))
    return _SPACE.sub(" ", text).strip()[:limit]


def normalize_signature(category: str, value: Any) -> str:
    """Stable signature for a failure: category plus its value with volatile numbers and hashes removed."""
    text = str(value or "").strip().casefold()
    text = _VOLATILE.sub("#", text)
    text = re.sub(r"[^a-z0-9#]+", "_", text).strip("_")[:120]
    return f"{category}:{text or 'unknown'}"


def incident_id_for(signature: str) -> str:
    return "inc-" + hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]


class IncidentLog:
    """Writes incident groups and recovery attempts into the store."""

    def __init__(self, store: Store):
        self.store = store

    # ---- incidents -------------------------------------------------------------------------------------

    def upsert_incident(
        self,
        category: str,
        value: Any,
        *,
        excerpt: Any = "",
        project_id: str | None = None,
        phase_id: str | None = None,
        task_id: str | None = None,
        seen_at: str | None = None,
    ) -> str:
        """Create the incident for this signature if missing and widen its seen window. Never counts."""
        signature = normalize_signature(category, value)
        incident_id = incident_id_for(signature)
        when = seen_at or _now()
        with self.store.connection as conn:
            conn.execute(
                "INSERT OR IGNORE INTO incidents (id, signature, category, first_seen_at, last_seen_at, project_id, phase_id, task_id, untrusted_excerpt) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (incident_id, signature, category, when, when, project_id, phase_id, task_id, sanitize_excerpt(excerpt)),
            )
            conn.execute(
                "UPDATE incidents SET first_seen_at = MIN(first_seen_at, ?), last_seen_at = MAX(last_seen_at, ?) WHERE id = ?",
                (when, when, incident_id),
            )
        return incident_id

    def link_occurrence(self, occurrence_id: str, incident_id: str) -> bool:
        """Link a raw lesson occurrence to its incident once. Returns True only when the link is new.

        The count is derived from links, so repeating the call (a hook retry) can never inflate it.
        """
        with self.store.connection as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO incident_occurrences (occurrence_id, incident_id) VALUES (?, ?)",
                (occurrence_id, incident_id),
            )
            if cur.rowcount > 0:
                conn.execute("UPDATE incidents SET occurrence_count = occurrence_count + 1 WHERE id = ?", (incident_id,))
                return True
        return False

    # ---- recovery attempts -----------------------------------------------------------------------------

    def begin_attempt(
        self,
        mechanism: str,
        remedy: str,
        *,
        incident_id: str | None = None,
        project_id: str | None = None,
        phase_id: str | None = None,
        task_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Record an attempt as STARTED and return its id. A repeated key returns the existing attempt."""
        attempt_id = "att-" + uuid.uuid4().hex[:20]
        key = idempotency_key or f"{mechanism}:{phase_id or task_id or '-'}:{attempt_id}"
        with self.store.connection as conn:
            existing = conn.execute("SELECT id FROM recovery_attempts WHERE idempotency_key = ?", (key,)).fetchone()
            if existing is not None:
                return str(existing["id"])
            conn.execute(
                "INSERT INTO recovery_attempts (id, incident_id, mechanism, remedy, status, idempotency_key, project_id, phase_id, task_id, started_at) "
                "VALUES (?, ?, ?, ?, 'STARTED', ?, ?, ?, ?, ?)",
                (attempt_id, incident_id, mechanism, remedy, key, project_id, phase_id, task_id, _now()),
            )
        return attempt_id

    def finish_attempt(
        self,
        attempt_id: str,
        status: str,
        *,
        verification_method: str | None = None,
        evidence: Any = "",
    ) -> bool:
        """Set the final outcome of a STARTED attempt. Returns False if it was already final.

        ``VERIFIED`` without a verification method is refused: success needs named evidence.
        """
        if status not in FINAL_STATUSES:
            raise ValueError(f"status must be one of {FINAL_STATUSES}")
        if status == "VERIFIED" and not (verification_method or "").strip():
            raise ValueError("VERIFIED requires a verification method")
        with self.store.connection as conn:
            cur = conn.execute(
                "UPDATE recovery_attempts SET status = ?, finished_at = ?, verification_method = ?, untrusted_evidence = ? "
                "WHERE id = ? AND status = 'STARTED'",
                (status, _now(), verification_method, sanitize_excerpt(evidence), attempt_id),
            )
            return cur.rowcount > 0

    def reconcile_interrupted(self) -> int:
        """Mark attempts left STARTED by a crash or restart as INCONCLUSIVE. Call once at run start."""
        with self.store.connection as conn:
            cur = conn.execute(
                "UPDATE recovery_attempts SET status = 'INCONCLUSIVE', finished_at = ?, verification_method = NULL, "
                "untrusted_evidence = 'interrupted before an outcome was recorded' WHERE status = 'STARTED'",
                (_now(),),
            )
            return cur.rowcount

    def list_attempts(self, *, incident_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM recovery_attempts" + (" WHERE incident_id = ?" if incident_id else "") + " ORDER BY started_at, id"
        return [dict(r) for r in self.store.connection.execute(query, (incident_id,) if incident_id else ())]

    def list_incidents(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.store.connection.execute("SELECT * FROM incidents ORDER BY first_seen_at, id")]


class SafeRecorder:
    """Engine-facing wrapper: recording must never change what the engine does.

    Every method swallows its own failure (logging it) and returns ``None`` or ``False``.
    """

    def __init__(self, store: Store):
        self._log = IncidentLog(store)

    def begin(self, mechanism: str, remedy: str, *, category: str | None = None, value: Any = "", excerpt: Any = "",
              project_id: str | None = None, phase_id: str | None = None, task_id: str | None = None,
              idempotency_key: str | None = None) -> str | None:
        try:
            incident_id = (self._log.upsert_incident(category, value, excerpt=excerpt, project_id=project_id,
                                                     phase_id=phase_id, task_id=task_id) if category else None)
            return self._log.begin_attempt(mechanism, remedy, incident_id=incident_id, project_id=project_id,
                                           phase_id=phase_id, task_id=task_id, idempotency_key=idempotency_key)
        except Exception:
            logger.warning("Could not record recovery attempt %s", mechanism, exc_info=True)
            return None

    def finish(self, attempt_id: str | None, status: str, *, method: str | None = None, evidence: Any = "") -> bool:
        if not attempt_id:
            return False
        try:
            return self._log.finish_attempt(attempt_id, status, verification_method=method, evidence=evidence)
        except Exception:
            logger.warning("Could not finish recovery attempt %s", attempt_id, exc_info=True)
            return False

    def reconcile(self) -> int:
        try:
            return self._log.reconcile_interrupted()
        except Exception:
            logger.warning("Could not reconcile interrupted recovery attempts", exc_info=True)
            return 0
