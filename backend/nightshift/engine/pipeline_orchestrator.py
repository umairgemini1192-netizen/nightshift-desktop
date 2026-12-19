"""Durable task state machine, remote_operations outbox, lease fencing, and crash/offline recovery.

Implements Governance Amendment D and docs/AGENT_PIPELINE.md section 4
(Phase 8c: Durable task orchestration).
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, TypeVar

from nightshift.engine.pipeline_contracts import verify_contract_integrity
from nightshift.engine.pipeline_evidence import validate_evidence_record_trust
from nightshift.store import LeaseConflictError, Store

logger = logging.getLogger(__name__)

_CHECKSUM_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_LEASE_RECOVERY_STATUSES: tuple[str, ...] = (
    "QUEUED",
    "RUNNING",
    "VERIFYING",
    "REVIEWING",
    "APPROVED",
    "MERGED",
    "BLOCKED",
)


def _parse_release_body_checksums(body: str) -> dict[str, str]:
    """Parse ``<sha256>  <filename>`` lines from GitHub release notes."""
    checksums: dict[str, str] = {}
    for line in body.splitlines():
        m = _CHECKSUM_LINE_RE.match(line)
        if m:
            checksums[m.group(2).strip()] = m.group(1).lower()
    return checksums

T = TypeVar("T")

TASK_STATES: frozenset[str] = frozenset(
    {
        "QUEUED",
        "RUNNING",
        "VERIFYING",
        "REVIEWING",
        "APPROVED",
        "MERGED",
        "RELEASED",
        "BLOCKED",
        "FAILED",
    }
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "QUEUED": frozenset({"RUNNING", "BLOCKED", "FAILED"}),
    "RUNNING": frozenset({"VERIFYING", "BLOCKED", "FAILED"}),
    "VERIFYING": frozenset({"REVIEWING", "RUNNING", "BLOCKED", "FAILED"}),
    "REVIEWING": frozenset({"APPROVED", "RUNNING", "BLOCKED", "FAILED"}),
    "APPROVED": frozenset({"MERGED", "VERIFYING", "BLOCKED"}),
    "MERGED": frozenset({"RELEASED", "BLOCKED"}),
    "BLOCKED": frozenset({"VERIFYING", "REVIEWING", "APPROVED", "MERGED", "QUEUED"}),
    "FAILED": frozenset({"QUEUED"}),
    "RELEASED": frozenset(),
}

REMOTE_OP_KINDS: frozenset[str] = frozenset(
    {
        "pr_create",
        "pr_merge",
        "release_create",
        "release_asset_upload",
        "revert_pr_create",
    }
)

REMOTE_OP_STATUSES: frozenset[str] = frozenset({"pending", "succeeded", "ambiguous", "failed"})

# Columns permitted to be updated atomically during a state transition.
# Immutable identity/contract columns (id, phase_id, plan_id, branch, contract_id, contract_sha256)
# are intentionally excluded.
_TRANSITION_UPDATABLE_COLS: frozenset[str] = frozenset(
    {
        "status",
        "blocked_from_status",
        "risk_class",
        "active_attempt_id",
        "pr_number",
        "head_sha",
        "expected_base_sha",
        "ci_run_id",
        "review_sha",
        "approved_sha",
        "merge_sha",
        "merged_at",
        "release_tag",
        "smoke_verified_at",
        "owner_override_engine",
        "owner_approved_by",
        "owner_approved_sha",
        "owner_approved_at",
        "assertion_waiver_sha",
        "assertion_waiver_reason",
        "attempt_count",
        "ci_fix_rounds",
        "review_fix_rounds",
        "block_reason",
        "block_detail",
        "next_step",
        "failure_reason",
        "worker_pid",
        "lease_token",
        "lease_expires_at",
        "updated_at",
        "finished_at",
    }
)

NETWORK_BACKOFF_SECONDS: tuple[int, ...] = (30, 60, 120, 300)

_TRANSIENT_NETWORK_TOKENS: tuple[str, ...] = (
    "network",
    "dns",
    "could not resolve host",
    "temporary failure in name resolution",
    "connection reset",
    "connection refused",
    "connection timed out",
    "timed out",
    "timeout",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "tls handshake",
    "econnreset",
    "enetunreach",
    "getaddrinfo",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def network_backoff_delay(consecutive_errors: int) -> int:
    """Return exponential network-loss backoff delay (30s -> 60s -> 120s -> 300s cap)."""
    idx = max(0, min(consecutive_errors - 1, len(NETWORK_BACKOFF_SECONDS) - 1))
    return NETWORK_BACKOFF_SECONDS[idx]


class InvalidTransitionError(ValueError):
    """Raised when an illegal task state transition or invalid resume is attempted."""


class NetworkTransientError(RuntimeError):
    """Raised for transient network, DNS, or remote API connectivity failures."""


def is_transient_network_error(exc: BaseException) -> bool:
    """Return True if ``exc`` represents a transient network/DNS/API failure."""
    if isinstance(exc, (NetworkTransientError, ConnectionError, TimeoutError)):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in _TRANSIENT_NETWORK_TOKENS)


def run_with_network_backoff(
    fn: Callable[[], T],
    *,
    max_retries: int = 4,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_backoff: Callable[[int, int, BaseException], None] | None = None,
) -> T:
    """Execute ``fn`` with exponential backoff on transient network errors without burning attempts."""
    consecutive = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            if not is_transient_network_error(exc) or consecutive >= max_retries:
                raise
            consecutive += 1
            delay = network_backoff_delay(consecutive)
            if on_backoff is not None:
                on_backoff(consecutive, delay, exc)
            sleep_fn(delay)


async def async_run_with_network_backoff(
    fn: Callable[[], Awaitable[T]],
    *,
    max_retries: int = 4,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_backoff: Callable[[int, int, BaseException], None] | None = None,
) -> T:
    """Async variant of ``run_with_network_backoff``."""
    consecutive = 0
    while True:
        try:
            return await fn()
        except Exception as exc:
            if not is_transient_network_error(exc) or consecutive >= max_retries:
                raise
            consecutive += 1
            delay = network_backoff_delay(consecutive)
            if on_backoff is not None:
                on_backoff(consecutive, delay, exc)
            await sleep_fn(delay)


def is_process_alive(pid: int) -> bool:
    """Return True if a local process with ``pid`` is currently alive (Windows + POSIX)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            check = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return str(pid) in check.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class ReconcileResult:
    """Outcome of a durable remote-operation reconciliation check."""

    action: str  # "proceed" | "adopted_open_pr" | "adopted_merged_pr" | "adopted_release" | "base_moved" | "blocked"
    detail: str
    data: dict[str, Any]


class TaskOrchestrator:
    """Crash-safe, idempotent task state machine backed by SQLite BEGIN IMMEDIATE transactions."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._memory_lock = threading.RLock()

    def _assert_active_lease_locked(
        self,
        task_row: Any,
        task_id: str,
        lease_token: str,
        now: datetime,
    ) -> None:
        """Verify ``lease_token`` matches the active, non-expired lease inside an open transaction."""
        if not lease_token:
            raise LeaseConflictError(f"Missing lease_token for task {task_id}.")
        active_token = task_row["lease_token"]
        if not active_token or str(active_token) != lease_token:
            raise LeaseConflictError(
                f"Stale or missing lease_token for task {task_id}; active lease belongs to another worker."
            )
        exp_dt = _parse_iso(task_row["lease_expires_at"])
        if exp_dt is None or exp_dt <= now:
            raise LeaseConflictError(f"Lease for task {task_id} has expired at {task_row['lease_expires_at']}.")

    def transition(
        self,
        task_id: str,
        to_status: str,
        *,
        idempotency_key: str,
        reason: str,
        actor: str = "engine",
        updates: dict[str, Any] | None = None,
        lease_token: str | None = None,
        allow_unleased: bool = False,
    ) -> dict[str, Any]:
        """Atomically transition ``task_id`` to ``to_status`` and record ``task_transitions``.

        Idempotent on ``idempotency_key``: replaying an already-applied key for the same task
        returns the current task without duplicating transitions or side effects.
        Worker transitions require an active ``lease_token``; owner-initiated actions may omit it.
        """
        if to_status not in TASK_STATES:
            raise InvalidTransitionError(f"Unknown target state: {to_status}")

        extra: dict[str, Any] = dict(updates or {})
        disallowed = [k for k in extra if k not in _TRANSITION_UPDATABLE_COLS]
        if disallowed:
            raise InvalidTransitionError(f"Disallowed task column update(s) in transition: {disallowed}")

        conn = self.store.connection
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_tx = conn.execute(
                    "SELECT * FROM task_transitions WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing_tx is not None:
                    if str(existing_tx["task_id"]) != task_id:
                        raise InvalidTransitionError(
                            f"Idempotency key '{idempotency_key}' already used by task {existing_tx['task_id']}."
                        )
                    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                    conn.commit()
                    if row is None:
                        raise KeyError(f"Unknown task: {task_id}")
                    return dict(row)

                row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Unknown task: {task_id}")

                if lease_token is not None:
                    self._assert_active_lease_locked(row, task_id, lease_token, now_dt)
                elif actor != "owner" and not allow_unleased:
                    raise LeaseConflictError(
                        f"Worker transition {to_status} for task {task_id} requires an active lease_token."
                    )

                from_status = str(row["status"])
                if to_status not in ALLOWED_TRANSITIONS.get(from_status, frozenset()):
                    raise InvalidTransitionError(f"Illegal transition {from_status} -> {to_status} for task {task_id}")

                extra["status"] = to_status
                extra["updated_at"] = now

                if to_status == "BLOCKED":
                    extra.setdefault("blocked_from_status", from_status)
                    extra.setdefault("block_reason", reason)
                elif from_status == "BLOCKED":
                    extra["blocked_from_status"] = ""
                    extra["block_reason"] = ""
                    extra["block_detail"] = ""
                    extra["next_step"] = ""

                if from_status == "FAILED" and to_status == "QUEUED":
                    extra.setdefault("failure_reason", "")
                    extra.setdefault("finished_at", None)

                if to_status in ("FAILED", "RELEASED"):
                    extra.setdefault("finished_at", now)
                if to_status == "FAILED":
                    extra.setdefault("failure_reason", reason)

                set_clause = ", ".join(f"{k} = ?" for k in extra)
                conn.execute(
                    f"UPDATE tasks SET {set_clause} WHERE id = ?",
                    list(extra.values()) + [task_id],
                )
                conn.execute(
                    """
                    INSERT INTO task_transitions (
                        task_id, from_status, to_status, idempotency_key, reason, actor, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (task_id, from_status, to_status, idempotency_key, reason, actor, now),
                )
                updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                conn.commit()
                assert updated is not None
                return dict(updated)
            except Exception:
                conn.rollback()
                raise

    def acquire_lease(
        self,
        task_id: str,
        *,
        worker_pid: int | None = None,
        lease_seconds: int = 1800,
    ) -> str:
        """Atomically acquire a rotated fenced lease token for ``task_id``."""
        conn = self.store.connection
        now = _utc_now()
        now_iso = _utc_iso(now)
        expires_iso = _utc_iso(now + timedelta(seconds=lease_seconds))
        token = str(uuid.uuid4())
        pid = worker_pid if worker_pid is not None else os.getpid()

        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT lease_token, lease_expires_at, worker_pid FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Unknown task: {task_id}")
                existing_token = row["lease_token"]
                existing_exp = _parse_iso(row["lease_expires_at"])
                if existing_token and existing_exp is not None and existing_exp > now:
                    raise LeaseConflictError(f"Task {task_id} already leased until {row['lease_expires_at']}")
                conn.execute(
                    """
                    UPDATE tasks
                    SET lease_token = ?, lease_expires_at = ?, worker_pid = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (token, expires_iso, pid, now_iso, task_id),
                )
                conn.commit()
                return token
            except Exception:
                conn.rollback()
                raise

    def renew_lease(
        self,
        task_id: str,
        lease_token: str,
        *,
        lease_seconds: int = 1800,
    ) -> str:
        """Extend an active lease's expiry inside ``BEGIN IMMEDIATE``; fails if fenced out.

        Uses a dedicated short-lived WAL connection for file-backed SQLite stores so
        background heartbeat threads can renew leases safely even while the main thread
        runs blocking workflow watches or writes to ``self.store.connection``.
        """
        now = _utc_now()
        now_iso = _utc_iso(now)
        expires_iso = _utc_iso(now + timedelta(seconds=lease_seconds))

        db_path_str = str(self.store.db_path)
        own_conn = db_path_str != ":memory:"
        if own_conn:
            conn = sqlite3.connect(db_path_str, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000;")
        else:
            conn = self.store.connection

        def _do_renew() -> str:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT lease_token, lease_expires_at FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Unknown task: {task_id}")
                self._assert_active_lease_locked(row, task_id, lease_token, now)
                conn.execute(
                    "UPDATE tasks SET lease_expires_at = ?, updated_at = ? WHERE id = ? AND lease_token = ?",
                    (expires_iso, now_iso, task_id, lease_token),
                )
                conn.commit()
                return expires_iso
            except Exception:
                conn.rollback()
                raise

        try:
            if own_conn:
                return _do_renew()
            with self.store.lock:
                return _do_renew()
        finally:
            if own_conn:
                conn.close()

    def verify_lease(self, task_id: str, lease_token: str) -> None:
        """Raise ``LeaseConflictError`` if ``lease_token`` is not the active non-expired lease."""
        row = self.store.connection.execute(
            "SELECT lease_token, lease_expires_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown task: {task_id}")
        self._assert_active_lease_locked(row, task_id, lease_token, _utc_now())

    def release_lease(self, task_id: str, lease_token: str) -> bool:
        """Release the lease only if ``lease_token`` still owns it."""
        conn = self.store.connection
        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET lease_token = NULL, lease_expires_at = NULL, worker_pid = NULL, updated_at = ?
                    WHERE id = ? AND lease_token = ?
                    """,
                    (_utc_iso(), task_id, lease_token),
                )
                released = cur.rowcount > 0
                conn.commit()
                return released
            except Exception:
                conn.rollback()
                raise

    def record_contributing_provider(self, task_id: str, provider: str) -> list[str]:
        """Persist ``provider`` in ``tasks.contributing_providers_json`` (idempotent set)."""
        norm = (provider or "").strip().lower()
        conn = self.store.connection
        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT contributing_providers_json FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Unknown task: {task_id}")
                providers = list(json.loads(str(row["contributing_providers_json"] or "[]")))
                if norm and norm not in providers:
                    providers.append(norm)
                conn.execute(
                    "UPDATE tasks SET contributing_providers_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(providers), _utc_iso(), task_id),
                )
                conn.commit()
                return providers
            except Exception:
                conn.rollback()
                raise

    def latest_status_transition_id(self, task_id: str, to_status: str) -> int:
        """Return the latest ``task_transitions.id`` reaching ``to_status``, or 0 if none."""
        with self.store.lock:
            row = self.store.connection.execute(
                "SELECT MAX(id) AS max_id FROM task_transitions WHERE task_id = ? AND to_status = ?",
                (task_id, to_status),
            ).fetchone()
            return int(row["max_id"]) if row is not None and row["max_id"] is not None else 0

    def resume_from_blocked(
        self,
        task_id: str,
        *,
        current_head_sha: str | None = None,
        current_merge_sha: str | None = None,
        owner_approved_by: str | None = None,
        restart_to_queued: bool = False,
        actor: str = "owner",
        idempotency_key: str | None = None,
        lease_token: str | None = None,
        allow_unleased: bool = False,
    ) -> dict[str, Any]:
        """Resume a BLOCKED task to ``blocked_from_status`` (or APPROVED) after full revalidation.

        Revalidates (AGENT_PIPELINE §4):
        1. ``contract_sha256`` matches the frozen contract row,
        2. ``head_sha`` (or ``merge_sha``) has not drifted,
        3. required ``evidence_records`` are still valid for that exact SHA & contract, and
        4. ``owner_approved_sha == head_sha`` when owner approval is required.

        Only ``restart_to_queued=True`` (explicit owner restart / contract revision) or
        ``blocked_from_status`` in ``QUEUED``/``RUNNING`` returns the task to ``QUEUED``.
        """
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(f"Unknown task: {task_id}")
        if lease_token is None and actor != "owner" and not allow_unleased:
            raise LeaseConflictError(f"Worker resume_from_blocked for task {task_id} requires an active lease_token.")
        block_tx_id = self.latest_status_transition_id(task_id, "BLOCKED")
        effective_idempotency_key = idempotency_key
        if idempotency_key:
            existing_tx = self.store.connection.execute(
                "SELECT task_id FROM task_transitions WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing_tx is not None:
                if str(existing_tx["task_id"]) != task_id:
                    raise InvalidTransitionError(
                        f"Idempotency key '{idempotency_key}' already used by task {existing_tx['task_id']}."
                    )
                if task["status"] != "BLOCKED":
                    return task
                effective_idempotency_key = f"{idempotency_key}:b{block_tx_id}"
        if task["status"] != "BLOCKED":
            raise InvalidTransitionError(f"Task {task_id} is {task['status']}, not BLOCKED")

        contract = self.store.get_task_contract(str(task["contract_id"]))
        if contract is None:
            raise InvalidTransitionError(f"Missing frozen contract {task['contract_id']} for task {task_id}")

        ok_contract, contract_msg = verify_contract_integrity(
            contract,
            expected_sha256=str(task["contract_sha256"]),
        )
        if not ok_contract:
            raise InvalidTransitionError(f"Cannot resume task {task_id}: {contract_msg}")

        blocked_from = str(task.get("blocked_from_status") or "")
        block_marker = f"b{block_tx_id}:{task.get('block_reason') or ''}"
        if restart_to_queued:
            key = effective_idempotency_key or f"resume:{task_id}:restart_queued:{block_marker}"
            return self.transition(
                task_id,
                "QUEUED",
                idempotency_key=key,
                reason="Owner restarted task to QUEUED",
                actor=actor,
                lease_token=lease_token,
                allow_unleased=allow_unleased,
            )

        expected_head = str(task.get("head_sha") or "")
        expected_merge = str(task.get("merge_sha") or "")

        # Verify head_sha has not drifted for post-coding stages
        if blocked_from in ("VERIFYING", "REVIEWING", "APPROVED"):
            if current_head_sha and expected_head and current_head_sha != expected_head:
                raise InvalidTransitionError(
                    f"Cannot resume task {task_id}: head_sha drifted ({expected_head[:7]} -> {current_head_sha[:7]})."
                )
        # Verify merge_sha has not drifted for post-merge stage
        if blocked_from == "MERGED":
            if current_merge_sha and expected_merge and current_merge_sha != expected_merge:
                raise InvalidTransitionError(
                    f"Cannot resume task {task_id}: merge_sha drifted ({expected_merge[:7]} -> {current_merge_sha[:7]})."
                )

        updates: dict[str, Any] = {}
        if owner_approved_by and expected_head:
            updates["owner_approved_by"] = owner_approved_by
            updates["owner_approved_sha"] = expected_head
            updates["owner_approved_at"] = _utc_iso()

        risk_class = str(task.get("risk_class") or contract.get("risk_class") or "")
        owner_required = risk_class in ("governance", "high_risk") or bool(contract.get("owner_approval_required"))
        effective_approved_sha = str(updates.get("owner_approved_sha") or task.get("owner_approved_sha") or "")

        if blocked_from in ("REVIEWING", "APPROVED"):
            if not expected_head:
                raise InvalidTransitionError(
                    f"Cannot resume task {task_id} from {blocked_from}: missing persisted head_sha."
                )
            evidence = self.store.list_evidence_records(task_id, commit_sha=expected_head)
            has_valid_ci = any(
                e.get("kind") == "ci_check"
                and e.get("contract_sha256") == task["contract_sha256"]
                and bool(e.get("verified"))
                and float(e.get("duration_seconds") or 0.0) > 0.0
                and validate_evidence_record_trust(e)[0]
                for e in evidence
            )
            approval_satisfied = (not owner_required) or (effective_approved_sha == expected_head)

            if blocked_from == "APPROVED":
                if not has_valid_ci:
                    raise InvalidTransitionError(
                        f"Cannot resume task {task_id} to APPROVED: verified CI evidence missing for {expected_head[:7]}."
                    )
                if not approval_satisfied:
                    raise InvalidTransitionError(
                        f"Cannot resume task {task_id} to APPROVED: owner approval missing for {expected_head[:7]}."
                    )
                target = "APPROVED"
                updates["approved_sha"] = expected_head
            else:
                # blocked_from == "REVIEWING"
                if owner_approved_by or (owner_required and approval_satisfied):
                    if not has_valid_ci:
                        raise InvalidTransitionError(
                            f"Cannot resume task {task_id} to APPROVED: verified CI evidence missing for {expected_head[:7]}."
                        )
                    if not approval_satisfied:
                        raise InvalidTransitionError(
                            f"Cannot resume task {task_id} to APPROVED: owner approval missing for {expected_head[:7]}."
                        )
                    target = "APPROVED"
                    updates["approved_sha"] = expected_head
                elif has_valid_ci and approval_satisfied and str(task.get("review_sha") or "") == expected_head:
                    target = "APPROVED"
                    updates["approved_sha"] = expected_head
                else:
                    target = "REVIEWING"
        elif blocked_from == "VERIFYING":
            target = "VERIFYING"
        elif blocked_from == "MERGED":
            target = "MERGED"
        else:
            target = "QUEUED"

        key = effective_idempotency_key or f"resume:{task_id}:{blocked_from or 'unknown'}:{target}:{block_marker}"
        return self.transition(
            task_id,
            target,
            idempotency_key=key,
            reason=f"Resumed from BLOCKED ({blocked_from or 'QUEUED'} -> {target}) after revalidation",
            actor=actor,
            updates=updates,
            lease_token=lease_token,
            allow_unleased=allow_unleased,
        )

    def retry_failed_task(
        self,
        task_id: str,
        *,
        actor: str = "owner",
        reset_counters: bool = True,
        idempotency_key: str | None = None,
        lease_token: str | None = None,
        allow_unleased: bool = False,
    ) -> dict[str, Any]:
        """Explicitly retry a FAILED task with fresh budget (FAILED -> QUEUED)."""
        if lease_token is None and actor != "owner" and not allow_unleased:
            raise LeaseConflictError(f"Worker retry_failed_task for task {task_id} requires an active lease_token.")
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(f"Unknown task: {task_id}")
        fail_tx_id = self.latest_status_transition_id(task_id, "FAILED")
        effective_idempotency_key = idempotency_key
        if idempotency_key:
            existing_tx = self.store.connection.execute(
                "SELECT task_id FROM task_transitions WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing_tx is not None:
                if str(existing_tx["task_id"]) != task_id:
                    raise InvalidTransitionError(
                        f"Idempotency key '{idempotency_key}' already used by task {existing_tx['task_id']}."
                    )
                if task["status"] != "FAILED":
                    return task
                effective_idempotency_key = f"{idempotency_key}:f{fail_tx_id}"
        updates: dict[str, Any] = {}
        if reset_counters:
            updates["attempt_count"] = 0
            updates["ci_fix_rounds"] = 0
            updates["review_fix_rounds"] = 0
        retry_marker = f"f{fail_tx_id}:{task.get('failure_reason') or ''}"
        key = effective_idempotency_key or f"retry:{task_id}:{retry_marker}"
        return self.transition(
            task_id,
            "QUEUED",
            idempotency_key=key,
            reason="Owner explicitly retried FAILED task with fresh budget",
            actor=actor,
            updates=updates,
            lease_token=lease_token,
            allow_unleased=allow_unleased,
        )

    MAX_REVIEW_FINDINGS_RETRIES = 3
    REVIEW_RETRY_SETTING_PREFIX = "task.review_retry_count."
    PENDING_REVIEW_FINDINGS_SETTING_PREFIX = "task.pending_review_findings."
    REVIEW_FINDINGS_PROMPT_MARKER = "\n\nReview findings from previous attempt (fix these):\n"

    def get_review_findings_retry_count(self, task_id: str) -> int:
        """Return how many times a BLOCKED(unresolved_p1_findings) task has been retried."""
        raw = self.store.get_setting(f"{self.REVIEW_RETRY_SETTING_PREFIX}{task_id}", "0") or "0"
        try:
            return max(0, int(raw))
        except ValueError:
            return 0

    def get_pending_review_findings(self, task_id: str) -> tuple[str, str]:
        """Return ``(findings_text, blocked_sha)`` carried over from a retried review block."""
        raw = self.store.get_setting(f"{self.PENDING_REVIEW_FINDINGS_SETTING_PREFIX}{task_id}", "") or ""
        if not raw:
            return "", ""
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                return str(payload.get("findings") or "").strip(), str(payload.get("blocked_sha") or "").strip()
        except Exception:
            pass
        return raw.strip(), ""

    def clear_pending_review_findings(self, task_id: str) -> None:
        """Remove any saved pending review findings once a new commit passes review."""
        self.store.delete_setting(f"{self.PENDING_REVIEW_FINDINGS_SETTING_PREFIX}{task_id}")

    @staticmethod
    def _normalize_review_findings_text(raw: str) -> str:
        """Return non-placeholder review findings text, or empty string if missing/generic."""
        text = (raw or "").strip()
        if not text:
            return ""
        lowered = text.lower()
        if lowered in {
            "prior unresolved p1 review findings.",
            "prior unresolved p1 review findings",
            "unresolved p1 review findings:",
            "unresolved p1 review findings",
            "unresolved p1",
            "unresolved_p1_findings",
        }:
            return ""
        return text

    def _recover_review_findings_locked(
        self,
        conn: sqlite3.Connection,
        task: dict[str, Any],
        *,
        task_id: str,
        pending_key: str,
    ) -> str:
        """Recover confirmed P1 review findings from task or persisted review/block records."""
        blocked_sha = str(task.get("head_sha") or "").strip()
        direct = self._normalize_review_findings_text(str(task.get("block_detail") or ""))
        if direct:
            return direct

        raw_pending_row = conn.execute("SELECT value FROM settings WHERE key = ?", (pending_key,)).fetchone()
        if raw_pending_row is not None and raw_pending_row["value"]:
            raw_pending = str(raw_pending_row["value"])
            try:
                parsed = json.loads(raw_pending)
                if isinstance(parsed, dict):
                    parsed_sha = str(parsed.get("blocked_sha") or "").strip()
                    if not blocked_sha or not parsed_sha or parsed_sha == blocked_sha:
                        cand = self._normalize_review_findings_text(str(parsed.get("findings") or ""))
                        if cand:
                            return cand
            except Exception:
                cand = self._normalize_review_findings_text(raw_pending)
                if cand:
                    return cand

        if blocked_sha:
            ev_rows = conn.execute(
                "SELECT metadata_json, rejection_reason FROM evidence_records "
                "WHERE task_id = ? AND kind = 'review' AND verified = 0 AND commit_sha = ? "
                "ORDER BY id DESC LIMIT 5",
                (task_id, blocked_sha),
            ).fetchall()
            for ev_row in ev_rows:
                rejection_reason = str(ev_row["rejection_reason"] or "").strip()
                if rejection_reason == "invalid_review_output":
                    continue
                try:
                    meta = json.loads(str(ev_row["metadata_json"] or "{}"))
                except Exception:
                    continue
                if not isinstance(meta, dict):
                    continue
                if meta.get("errors"):
                    continue
                p1_items = meta.get("p1_findings")
                if isinstance(p1_items, list):
                    cleaned_items = [str(item).strip() for item in p1_items if str(item).strip()]
                    if cleaned_items:
                        return "Unresolved P1 review findings: " + "; ".join(cleaned_items)
                verdict = str(meta.get("verdict") or "").strip().upper()
                try:
                    p1_count = int(meta.get("p1_count") or 0)
                except (TypeError, ValueError):
                    p1_count = 0
                if verdict == "CHANGES" or p1_count > 0 or rejection_reason == "unresolved_p1_findings":
                    summary = self._normalize_review_findings_text(str(meta.get("summary") or ""))
                    if summary:
                        return summary

        phase_id = str(task.get("phase_id") or "")
        if phase_id:
            phase_row = conn.execute("SELECT prompt FROM phases WHERE id = ?", (phase_id,)).fetchone()
            if phase_row is not None:
                prompt_text = str(phase_row["prompt"] or "")
                if self.REVIEW_FINDINGS_PROMPT_MARKER in prompt_text:
                    marker_tail = prompt_text.split(self.REVIEW_FINDINGS_PROMPT_MARKER, 1)[1]
                    cand = self._normalize_review_findings_text(marker_tail)
                    if cand:
                        return cand
            parked_row = conn.execute("SELECT reason FROM parked WHERE phase_id = ?", (phase_id,)).fetchone()
            if parked_row is not None:
                cand = self._normalize_review_findings_text(str(parked_row["reason"] or ""))
                if cand:
                    return cand

        tx_row = conn.execute(
            "SELECT reason FROM task_transitions WHERE task_id = ? AND to_status = 'BLOCKED' "
            "ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if tx_row is not None:
            cand = self._normalize_review_findings_text(str(tx_row["reason"] or ""))
            if cand:
                return cand

        return ""

    def retry_blocked_review_findings(
        self,
        task_id: str,
        *,
        actor: str = "owner",
        max_retries: int = MAX_REVIEW_FINDINGS_RETRIES,
        max_review_fix_rounds: int = 4,
        lease_token: str | None = None,
        allow_unleased: bool = False,
    ) -> dict[str, Any]:
        """Atomically resume a task blocked on unresolved_p1_findings with a new contract version and fresh rounds."""
        conn = self.store.connection
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        retry_key = f"{self.REVIEW_RETRY_SETTING_PREFIX}{task_id}"
        pending_key = f"{self.PENDING_REVIEW_FINDINGS_SETTING_PREFIX}{task_id}"

        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                task_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if task_row is None:
                    raise KeyError(f"Unknown task: {task_id}")
                task = dict(task_row)

                if lease_token is not None:
                    self._assert_active_lease_locked(task_row, task_id, lease_token, now_dt)
                elif actor != "owner" and not allow_unleased:
                    raise LeaseConflictError(
                        f"Worker retry_blocked_review_findings for task {task_id} requires an active lease_token."
                    )

                if task["status"] != "BLOCKED":
                    raise InvalidTransitionError(f"Task {task_id} is {task['status']}, not BLOCKED.")
                if str(task.get("block_reason") or "") != "unresolved_p1_findings":
                    raise InvalidTransitionError(
                        f"Task {task_id} is blocked for '{task.get('block_reason') or 'unknown'}', not unresolved_p1_findings."
                    )

                raw_retry = conn.execute("SELECT value FROM settings WHERE key = ?", (retry_key,)).fetchone()
                try:
                    retry_count = max(0, int(str(raw_retry["value"]))) if raw_retry is not None else 0
                except ValueError:
                    retry_count = 0
                if retry_count >= max_retries:
                    raise InvalidTransitionError(
                        f"All {max_retries} review-fix retries have been used for task {task_id}; the phase stays parked."
                    )

                contract = self.store.get_task_contract(str(task["contract_id"]))
                if contract is None:
                    raise InvalidTransitionError(f"Missing frozen contract {task['contract_id']} for task {task_id}")
                ok_contract, contract_msg = verify_contract_integrity(
                    contract,
                    expected_sha256=str(task["contract_sha256"]),
                )
                if not ok_contract:
                    raise InvalidTransitionError(f"Cannot resume task {task_id}: {contract_msg}")

                if "QUEUED" not in ALLOWED_TRANSITIONS.get("BLOCKED", frozenset()):
                    raise InvalidTransitionError(f"Illegal transition BLOCKED -> QUEUED for task {task_id}")

                block_tx_row = conn.execute(
                    "SELECT MAX(id) AS max_id FROM task_transitions WHERE task_id = ? AND to_status = ?",
                    (task_id, "BLOCKED"),
                ).fetchone()
                block_tx_id = int(block_tx_row["max_id"]) if block_tx_row is not None and block_tx_row["max_id"] is not None else 0
                next_retry_count = retry_count + 1
                idempotency_key = f"review-retry:{task_id}:r{next_retry_count}:b{block_tx_id}"

                existing_tx = conn.execute(
                    "SELECT task_id FROM task_transitions WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing_tx is not None:
                    if str(existing_tx["task_id"]) != task_id:
                        raise InvalidTransitionError(
                            f"Idempotency key '{idempotency_key}' already used by task {existing_tx['task_id']}."
                        )
                    idempotency_key = f"{idempotency_key}:b{block_tx_id}"

                findings_detail = self._recover_review_findings_locked(
                    conn,
                    task,
                    task_id=task_id,
                    pending_key=pending_key,
                )
                if not findings_detail:
                    raise InvalidTransitionError(
                        f"Cannot retry task {task_id}: no confirmed P1 review findings are recorded; keeping task blocked."
                    )
                blocked_sha = str(task.get("head_sha") or "").strip()
                latest_contract = self.store.get_latest_task_contract(task_id) or contract
                try:
                    old_budget = json.loads(str(latest_contract.get("budget_json") or "{}"))
                except Exception:
                    old_budget = {}
                next_budget = dict(old_budget)
                next_budget["max_review_fix_rounds"] = max(
                    int(old_budget.get("max_review_fix_rounds", 0)),
                    max_review_fix_rounds,
                )

                # Append a new frozen contract version inside the same transaction.
                self.store.revise_task_contract(task_id=task_id, budget=next_budget, commit=False)

                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'QUEUED',
                        blocked_from_status = '',
                        block_reason = '',
                        block_detail = '',
                        next_step = '',
                        review_fix_rounds = 0,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, task_id),
                )
                conn.execute(
                    """
                    INSERT INTO task_transitions (
                        task_id, from_status, to_status, idempotency_key, reason, actor, created_at
                    ) VALUES (?, 'BLOCKED', 'QUEUED', ?, ?, ?, ?)
                    """,
                    (task_id, idempotency_key, "Owner retried BLOCKED(unresolved_p1_findings) task", actor, now),
                )
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (retry_key, str(next_retry_count)),
                )
                pending_payload = json.dumps({"findings": findings_detail, "blocked_sha": blocked_sha})
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (pending_key, pending_payload),
                )

                phase_id = str(task.get("phase_id") or "")
                if phase_id:
                    phase_row = conn.execute("SELECT prompt FROM phases WHERE id = ?", (phase_id,)).fetchone()
                    if phase_row is not None:
                        base_prompt = str(phase_row["prompt"] or "")
                        if self.REVIEW_FINDINGS_PROMPT_MARKER in base_prompt:
                            base_prompt = base_prompt.split(self.REVIEW_FINDINGS_PROMPT_MARKER, 1)[0]
                        next_prompt = f"{base_prompt}{self.REVIEW_FINDINGS_PROMPT_MARKER}{findings_detail}"
                        conn.execute(
                            "UPDATE phases SET status = 'pending', prompt = ? WHERE id = ?",
                            (next_prompt, phase_id),
                        )
                    conn.execute("DELETE FROM parked WHERE phase_id = ?", (phase_id,))

                updated_row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                conn.commit()
                assert updated_row is not None
                updated_task = dict(updated_row)
            except Exception:
                conn.rollback()
                raise

        return {
            "task": updated_task,
            "retry_count": next_retry_count,
            "max_retries": max_retries,
            "findings_fed": bool(findings_detail),
        }

    # ------------------------------------------------------------------
    # Durable remote_operations outbox & side-effect reconciliation
    # ------------------------------------------------------------------

    def begin_remote_operation(
        self,
        *,
        task_id: str,
        op_kind: str,
        idempotency_key: str,
        lease_token: str,
        target_ref: str,
        allow_takeover: bool = False,
    ) -> dict[str, Any]:
        """Write-ahead intent into ``remote_operations`` fenced by active ``lease_token``."""
        if op_kind not in REMOTE_OP_KINDS:
            raise ValueError(f"Unsupported remote operation kind: {op_kind}")

        conn = self.store.connection
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                task = conn.execute(
                    "SELECT lease_token, lease_expires_at FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if task is None:
                    raise KeyError(f"Unknown task: {task_id}")
                self._assert_active_lease_locked(task, task_id, lease_token, now_dt)

                existing = conn.execute(
                    "SELECT * FROM remote_operations WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    if str(existing["task_id"]) != task_id:
                        raise InvalidTransitionError(
                            f"Remote operation key '{idempotency_key}' already belongs to task {existing['task_id']}."
                        )
                    if str(existing["op_kind"]) != op_kind:
                        raise InvalidTransitionError(
                            f"Remote operation key '{idempotency_key}' has op_kind '{existing['op_kind']}', expected '{op_kind}'."
                        )
                    existing_status = str(existing["status"])
                    if existing_status == "succeeded":
                        conn.commit()
                        return dict(existing)
                    if (
                        existing_status in ("pending", "ambiguous")
                        and str(existing["lease_token"]) != lease_token
                        and not allow_takeover
                    ):
                        raise LeaseConflictError(
                            f"Remote operation '{idempotency_key}' ({existing_status}) belongs to another lease "
                            "and must be reconciled before takeover."
                        )
                    if existing_status == "failed":
                        conn.execute(
                            "UPDATE remote_operations SET lease_token = ?, status = 'pending', updated_at = ? "
                            "WHERE idempotency_key = ?",
                            (lease_token, now, idempotency_key),
                        )
                    else:
                        conn.execute(
                            "UPDATE remote_operations SET lease_token = ?, updated_at = ? WHERE idempotency_key = ?",
                            (lease_token, now, idempotency_key),
                        )
                    existing = conn.execute(
                        "SELECT * FROM remote_operations WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    conn.commit()
                    assert existing is not None
                    return dict(existing)

                conn.execute(
                    """
                    INSERT INTO remote_operations (
                        task_id, op_kind, idempotency_key, lease_token, target_ref,
                        status, result_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', '{}', ?, ?)
                    """,
                    (task_id, op_kind, idempotency_key, lease_token, target_ref, now, now),
                )
                created = conn.execute(
                    "SELECT * FROM remote_operations WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                conn.commit()
                assert created is not None
                return dict(created)
            except Exception:
                conn.rollback()
                raise

    def complete_remote_operation(
        self,
        idempotency_key: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        lease_token: str,
    ) -> dict[str, Any]:
        """Update a non-terminal ``remote_operations`` row fenced by matching active ``lease_token``."""
        if status not in REMOTE_OP_STATUSES:
            raise ValueError(f"Unsupported remote operation status: {status}")
        if not lease_token:
            raise LeaseConflictError(f"Missing lease_token for remote operation {idempotency_key}.")

        conn = self.store.connection
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        with self.store.lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM remote_operations WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is None:
                    raise KeyError(f"Unknown remote operation: {idempotency_key}")
                task = conn.execute(
                    "SELECT lease_token, lease_expires_at FROM tasks WHERE id = ?",
                    (existing["task_id"],),
                ).fetchone()
                if task is None:
                    raise KeyError(f"Unknown task: {existing['task_id']}")
                self._assert_active_lease_locked(task, str(existing["task_id"]), lease_token, now_dt)
                if str(existing["lease_token"]) != lease_token:
                    raise LeaseConflictError(
                        f"Stale lease_token for remote operation '{idempotency_key}'; row belongs to {existing['lease_token']}."
                    )
                if str(existing["status"]) == "succeeded":
                    raise InvalidTransitionError(
                        f"Remote operation '{idempotency_key}' is already terminal ('succeeded') and cannot be updated."
                    )
                cur = conn.execute(
                    """
                    UPDATE remote_operations
                    SET status = ?, result_json = ?, updated_at = ?
                    WHERE idempotency_key = ? AND lease_token = ? AND status != 'succeeded'
                    """,
                    (status, json.dumps(result or {}, sort_keys=True), now, idempotency_key, lease_token),
                )
                if cur.rowcount == 0:
                    raise LeaseConflictError(
                        f"Failed fenced update for remote operation '{idempotency_key}'."
                    )
                row = conn.execute(
                    "SELECT * FROM remote_operations WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                conn.commit()
                assert row is not None
                return dict(row)
            except Exception:
                conn.rollback()
                raise

    def _load_remote_op_for_reconcile(
        self,
        idempotency_key: str,
        *,
        task_id: str,
        op_kind: str,
        lease_token: str,
    ) -> dict[str, Any] | None:
        self.verify_lease(task_id, lease_token)
        existing = self.store.get_remote_operation(idempotency_key)
        if existing is not None:
            if str(existing["task_id"]) != task_id:
                raise InvalidTransitionError(
                    f"Remote operation key '{idempotency_key}' already belongs to task {existing['task_id']}."
                )
            if str(existing["op_kind"]) != op_kind:
                raise InvalidTransitionError(
                    f"Remote operation key '{idempotency_key}' has op_kind '{existing['op_kind']}', expected '{op_kind}'."
                )
        return existing

    @staticmethod
    def _parse_result_json(row: dict[str, Any]) -> dict[str, Any]:
        try:
            parsed = json.loads(str(row.get("result_json") or "{}"))
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def reconcile_pr_create(
        self,
        *,
        task_id: str,
        branch: str,
        lease_token: str,
        existing_prs: list[dict[str, Any]] | None = None,
        pr_list_lookup: Callable[[], list[dict[str, Any]]] | None = None,
        op_kind: str = "pr_create",
        op_key: str | None = None,
    ) -> ReconcileResult:
        """Reconcile PR state (open/merged/closed) before creating a PR so crashes never duplicate PRs."""
        op_key = op_key or f"{op_kind}:{task_id}:{branch}"
        existing = self._load_remote_op_for_reconcile(
            op_key, task_id=task_id, op_kind=op_kind, lease_token=lease_token
        )
        if existing is not None and str(existing["status"]) == "succeeded":
            stored = self._parse_result_json(existing)
            if str(stored.get("state", "")).upper() == "MERGED":
                return ReconcileResult("adopted_merged_pr", f"Adopted already-merged PR #{stored.get('number')}", stored)
            # The stored result is a snapshot from when the PR was created. The PR may have been merged since
            # (by hand or by another tool), so check it live before treating it as still open.
            if pr_list_lookup is not None:
                try:
                    for live in pr_list_lookup():
                        if (str(live.get("state", "")).upper() == "MERGED"
                                and str(live.get("number")) == str(stored.get("number"))):
                            return ReconcileResult("adopted_merged_pr", f"Adopted already-merged PR #{live.get('number')}", dict(live))
                except Exception:
                    pass  # A failed lookup keeps the stored answer.
            return ReconcileResult("adopted_open_pr", f"Adopted existing open PR #{stored.get('number')}", stored)

        if existing is None:
            self.begin_remote_operation(
                task_id=task_id,
                op_kind=op_kind,
                idempotency_key=op_key,
                lease_token=lease_token,
                target_ref=branch,
            )

        if existing_prs is None:
            if pr_list_lookup is None:
                raise ValueError("Either existing_prs or pr_list_lookup must be provided")
            try:
                prs = list(pr_list_lookup())
            except Exception as exc:
                self.begin_remote_operation(
                    task_id=task_id,
                    op_kind=op_kind,
                    idempotency_key=op_key,
                    lease_token=lease_token,
                    target_ref=branch,
                    allow_takeover=True,
                )
                self.complete_remote_operation(
                    op_key,
                    status="ambiguous",
                    result={"error": str(exc)},
                    lease_token=lease_token,
                )
                return ReconcileResult(
                    "blocked",
                    f"PR lookup ambiguous due to API error: {exc}",
                    {"block_reason": "ambiguous_remote_operation", "op_key": op_key},
                )
        else:
            prs = list(existing_prs)

        self.begin_remote_operation(
            task_id=task_id,
            op_kind=op_kind,
            idempotency_key=op_key,
            lease_token=lease_token,
            target_ref=branch,
            allow_takeover=True,
        )

        open_prs = [p for p in prs if str(p.get("state", "")).upper() == "OPEN"]
        merged_prs = [p for p in prs if str(p.get("state", "")).upper() == "MERGED"]
        closed_prs = [p for p in prs if str(p.get("state", "")).upper() == "CLOSED"]

        if open_prs:
            pr = dict(open_prs[0])
            self.complete_remote_operation(op_key, status="succeeded", result=pr, lease_token=lease_token)
            return ReconcileResult("adopted_open_pr", f"Adopted existing open PR #{pr.get('number')}", {**pr, "op_key": op_key})
        if merged_prs:
            pr = dict(merged_prs[0])
            self.complete_remote_operation(op_key, status="succeeded", result=pr, lease_token=lease_token)
            return ReconcileResult("adopted_merged_pr", f"Adopted already-merged PR #{pr.get('number')}", {**pr, "op_key": op_key})
        if closed_prs:
            pr = dict(closed_prs[0])
            self.complete_remote_operation(op_key, status="failed", result=pr, lease_token=lease_token)
            return ReconcileResult(
                "blocked",
                f"Closed unmerged PR #{pr.get('number')} exists for branch {branch}; refusing to duplicate.",
                {"block_reason": "closed_pr_exists", "pr": pr, "op_key": op_key},
            )
        return ReconcileResult("proceed", f"No existing PR for {branch}; safe to create.", {"op_key": op_key})

    def reconcile_revert_pr_create(
        self,
        *,
        task_id: str,
        merge_sha: str,
        lease_token: str,
        pr_list_lookup: Callable[[], list[dict[str, Any]]],
    ) -> ReconcileResult:
        """Reconcile revert PR state via ``remote_operations`` before creating a revert PR."""
        return self.reconcile_pr_create(
            task_id=task_id,
            branch=f"nightshift/revert-{merge_sha}",
            lease_token=lease_token,
            pr_list_lookup=pr_list_lookup,
            op_kind="revert_pr_create",
            op_key=f"revert_pr_create:{task_id}:{merge_sha}",
        )

    def reconcile_merge_outcome(
        self,
        *,
        task_id: str,
        pr_number: int,
        approved_sha: str,
        lease_token: str,
        pr_state_lookup: Callable[[], dict[str, Any] | None],
        expected_base_sha: str | None = None,
        current_base_sha: str | None = None,
    ) -> ReconcileResult:
        """Reconcile PR merge state & race-safe base branch check; fail closed on ambiguity."""
        op_key = f"pr_merge:{task_id}:{pr_number}:{approved_sha}"
        existing = self._load_remote_op_for_reconcile(
            op_key, task_id=task_id, op_kind="pr_merge", lease_token=lease_token
        )
        if existing is not None and str(existing["status"]) == "succeeded":
            stored = self._parse_result_json(existing)
            merge_sha = str(stored.get("merge_sha") or "")
            return ReconcileResult(
                "adopted_merged_pr",
                f"PR #{pr_number} already merged ({merge_sha[:7]}).",
                {"merge_sha": merge_sha, "op_key": op_key},
            )

        if existing is None:
            self.begin_remote_operation(
                task_id=task_id,
                op_kind="pr_merge",
                idempotency_key=op_key,
                lease_token=lease_token,
                target_ref=str(pr_number),
            )
        try:
            pr = pr_state_lookup()
        except Exception as exc:
            self.begin_remote_operation(
                task_id=task_id,
                op_kind="pr_merge",
                idempotency_key=op_key,
                lease_token=lease_token,
                target_ref=str(pr_number),
                allow_takeover=True,
            )
            self.complete_remote_operation(
                op_key,
                status="ambiguous",
                result={"error": str(exc)},
                lease_token=lease_token,
            )
            return ReconcileResult(
                "blocked",
                f"Merge status ambiguous due to API error: {exc}",
                {"block_reason": "ambiguous_remote_operation", "op_key": op_key},
            )

        self.begin_remote_operation(
            task_id=task_id,
            op_kind="pr_merge",
            idempotency_key=op_key,
            lease_token=lease_token,
            target_ref=str(pr_number),
            allow_takeover=True,
        )

        if pr is None:
            self.complete_remote_operation(
                op_key,
                status="ambiguous",
                result={"error": "PR not found"},
                lease_token=lease_token,
            )
            return ReconcileResult(
                "blocked",
                f"Merge status ambiguous: PR #{pr_number} not found.",
                {"block_reason": "ambiguous_remote_operation", "op_key": op_key},
            )
        state = str(pr.get("state", "")).upper()
        if state == "MERGED":
            merge_sha = str((pr.get("mergeCommit") or {}).get("oid") or pr.get("merge_sha") or "")
            if not merge_sha:
                self.complete_remote_operation(
                    op_key,
                    status="ambiguous",
                    result={"error": "PR is MERGED but mergeCommit.oid is missing"},
                    lease_token=lease_token,
                )
                return ReconcileResult(
                    "blocked",
                    f"Merge status ambiguous: PR #{pr_number} is MERGED without a verifiable merge commit SHA.",
                    {"block_reason": "ambiguous_remote_operation", "op_key": op_key},
                )
            self.complete_remote_operation(
                op_key,
                status="succeeded",
                result={"merge_sha": merge_sha},
                lease_token=lease_token,
            )
            return ReconcileResult(
                "adopted_merged_pr",
                f"PR #{pr_number} already merged ({merge_sha[:7]}).",
                {"merge_sha": merge_sha, "op_key": op_key},
            )
        if state == "OPEN":
            if expected_base_sha and current_base_sha and expected_base_sha != current_base_sha:
                self.complete_remote_operation(
                    op_key,
                    status="failed",
                    result={"expected_base_sha": expected_base_sha, "current_base_sha": current_base_sha},
                    lease_token=lease_token,
                )
                return ReconcileResult(
                    "base_moved",
                    f"Base branch moved ({expected_base_sha[:7]} -> {current_base_sha[:7]}); update branch and re-verify.",
                    {
                        "expected_base_sha": expected_base_sha,
                        "current_base_sha": current_base_sha,
                        "op_key": op_key,
                    },
                )
            head_oid = str(pr.get("headRefOid") or "")
            if head_oid and head_oid != approved_sha:
                self.complete_remote_operation(
                    op_key,
                    status="failed",
                    result={"approved_sha": approved_sha, "head_oid": head_oid},
                    lease_token=lease_token,
                )
                return ReconcileResult(
                    "blocked",
                    f"PR #{pr_number} head SHA drifted ({approved_sha[:7]} -> {head_oid[:7]}).",
                    {"block_reason": "sha_drift", "head_oid": head_oid, "op_key": op_key},
                )
            return ReconcileResult("proceed", f"PR #{pr_number} still open; safe to merge.", {"op_key": op_key})

        self.complete_remote_operation(
            op_key,
            status="ambiguous",
            result={"state": state},
            lease_token=lease_token,
        )
        return ReconcileResult(
            "blocked",
            f"PR #{pr_number} in unexpected state '{state}'.",
            {"block_reason": "ambiguous_remote_operation", "op_key": op_key},
        )

    def reconcile_release_for_merge_sha(
        self,
        *,
        task_id: str,
        merge_sha: str,
        expected_asset_names: list[str],
        lease_token: str,
        existing_releases: list[dict[str, Any]] | None = None,
        release_list_lookup: Callable[[], list[dict[str, Any]]] | None = None,
        expected_checksums: dict[str, str] | None = None,
        expected_asset_globs: list[str] | None = None,
    ) -> ReconcileResult:
        """Reconcile release creation & asset upload keyed by ``merge_sha``; fail closed on partials."""
        create_op_key = f"release_create:{task_id}:{merge_sha}"
        asset_op_key = f"release_asset_upload:{task_id}:{merge_sha}"
        existing_create = self._load_remote_op_for_reconcile(
            create_op_key, task_id=task_id, op_kind="release_create", lease_token=lease_token
        )
        existing_asset = self._load_remote_op_for_reconcile(
            asset_op_key, task_id=task_id, op_kind="release_asset_upload", lease_token=lease_token
        )
        if (
            existing_create is not None
            and str(existing_create["status"]) == "succeeded"
            and existing_asset is not None
            and str(existing_asset["status"]) == "succeeded"
        ):
            stored_asset = self._parse_result_json(existing_asset)
            stored_create = self._parse_result_json(existing_create)
            tag = str(stored_asset.get("tag") or stored_create.get("tag") or "")
            return ReconcileResult(
                "adopted_release",
                f"Adopted complete release {tag} for {merge_sha[:7]}.",
                {"tag": tag, "op_key": create_op_key, "asset_op_key": asset_op_key},
            )

        if existing_create is None:
            self.begin_remote_operation(
                task_id=task_id,
                op_kind="release_create",
                idempotency_key=create_op_key,
                lease_token=lease_token,
                target_ref=merge_sha,
            )
        if existing_asset is None:
            self.begin_remote_operation(
                task_id=task_id,
                op_kind="release_asset_upload",
                idempotency_key=asset_op_key,
                lease_token=lease_token,
                target_ref=merge_sha,
            )

        if existing_releases is None:
            if release_list_lookup is None:
                raise ValueError("Either existing_releases or release_list_lookup must be provided")
            try:
                releases = list(release_list_lookup())
            except Exception as exc:
                if existing_create is None or str(existing_create["status"]) != "succeeded":
                    self.begin_remote_operation(
                        task_id=task_id,
                        op_kind="release_create",
                        idempotency_key=create_op_key,
                        lease_token=lease_token,
                        target_ref=merge_sha,
                        allow_takeover=True,
                    )
                    self.complete_remote_operation(
                        create_op_key,
                        status="ambiguous",
                        result={"error": str(exc)},
                        lease_token=lease_token,
                    )
                if existing_asset is None or str(existing_asset["status"]) != "succeeded":
                    self.begin_remote_operation(
                        task_id=task_id,
                        op_kind="release_asset_upload",
                        idempotency_key=asset_op_key,
                        lease_token=lease_token,
                        target_ref=merge_sha,
                        allow_takeover=True,
                    )
                    self.complete_remote_operation(
                        asset_op_key,
                        status="ambiguous",
                        result={"error": str(exc)},
                        lease_token=lease_token,
                    )
                return ReconcileResult(
                    "blocked",
                    f"Release lookup ambiguous due to API error: {exc}",
                    {"block_reason": "ambiguous_remote_operation", "op_key": create_op_key},
                )
        else:
            releases = list(existing_releases)

        self.begin_remote_operation(
            task_id=task_id,
            op_kind="release_create",
            idempotency_key=create_op_key,
            lease_token=lease_token,
            target_ref=merge_sha,
            allow_takeover=True,
        )
        self.begin_remote_operation(
            task_id=task_id,
            op_kind="release_asset_upload",
            idempotency_key=asset_op_key,
            lease_token=lease_token,
            target_ref=merge_sha,
            allow_takeover=True,
        )

        marker = f"<!-- nightshift-merge-sha: {merge_sha} -->"
        matching = [
            r
            for r in releases
            if marker in str(r.get("body") or r.get("notes") or "") or r.get("merge_sha") == merge_sha
        ]
        if not matching:
            # A pending/ambiguous row from an earlier attempt or lease means a publish request may
            # still be in flight (or its result not yet visible). Absence of a visible release is not
            # proof it never happened, so never authorize a second publish: stay blocked and let a
            # later reconcile adopt the release once it becomes visible.
            prior_intent = [
                (key, row)
                for key, row in ((create_op_key, existing_create), (asset_op_key, existing_asset))
                if row is not None and str(row["status"]) in ("pending", "ambiguous")
            ]
            if prior_intent:
                for key, row in (
                    (create_op_key, existing_create),
                    (asset_op_key, existing_asset),
                ):
                    if row is not None and str(row["status"]) == "succeeded":
                        continue
                    self.complete_remote_operation(
                        key,
                        status="ambiguous",
                        result={"error": "prior release intent has no visible matching release yet"},
                        lease_token=lease_token,
                    )
                return ReconcileResult(
                    "blocked",
                    f"An earlier release attempt for {merge_sha[:7]} may still complete and no matching "
                    "release is visible yet; refusing to publish a second time.",
                    {
                        "block_reason": "ambiguous_remote_operation",
                        "op_key": create_op_key,
                        "asset_op_key": asset_op_key,
                    },
                )
            return ReconcileResult(
                "proceed",
                f"No release exists for {merge_sha[:7]}; safe to create.",
                {"op_key": create_op_key, "asset_op_key": asset_op_key},
            )

        rel = matching[0]
        tag = str(rel.get("tag") or rel.get("tag_name") or "")
        present_assets = {str(a.get("name") if isinstance(a, dict) else a) for a in (rel.get("assets") or [])}
        required = set(expected_asset_names) | {"SHA256SUMS.txt"}
        missing = sorted(required - present_assets)
        for pattern in expected_asset_globs or ():
            if pattern and not any(
                name != "SHA256SUMS.txt" and fnmatch.fnmatch(name, pattern)
                for name in present_assets
            ):
                missing.append(pattern)
        if not expected_asset_names and not expected_asset_globs:
            if not any(name != "SHA256SUMS.txt" for name in present_assets):
                missing.append("<application_artifact>")

        checksum_mismatches: list[str] = []
        if not missing and expected_checksums:
            remote_checksums = {
                str(k): str(v).lower() for k, v in dict(rel.get("checksums") or {}).items()
            }
            if not remote_checksums:
                remote_checksums = _parse_release_body_checksums(
                    str(rel.get("body") or rel.get("notes") or "")
                )
            for fname, exp_sha in expected_checksums.items():
                if remote_checksums.get(fname) != str(exp_sha).lower():
                    checksum_mismatches.append(fname)

        if not missing and not checksum_mismatches:
            if existing_create is None or str(existing_create["status"]) != "succeeded":
                self.complete_remote_operation(
                    create_op_key,
                    status="succeeded",
                    result={"tag": tag},
                    lease_token=lease_token,
                )
            if existing_asset is None or str(existing_asset["status"]) != "succeeded":
                self.complete_remote_operation(
                    asset_op_key,
                    status="succeeded",
                    result={"tag": tag, "assets": sorted(present_assets)},
                    lease_token=lease_token,
                )
            return ReconcileResult(
                "adopted_release",
                f"Adopted complete release {tag} for {merge_sha[:7]}.",
                {"tag": tag, "op_key": create_op_key, "asset_op_key": asset_op_key},
            )

        # Partial release or checksum mismatch: NEVER overwrite existing tag/assets; fail closed.
        if existing_create is None or str(existing_create["status"]) != "succeeded":
            self.complete_remote_operation(
                create_op_key,
                status="succeeded",
                result={"tag": tag, "partial": True},
                lease_token=lease_token,
            )
        if existing_asset is None or str(existing_asset["status"]) != "succeeded":
            self.complete_remote_operation(
                asset_op_key,
                status="failed",
                result={"tag": tag, "missing_assets": missing, "checksum_mismatches": checksum_mismatches},
                lease_token=lease_token,
            )
        return ReconcileResult(
            "blocked",
            f"Partial release {tag} is missing assets {missing} or failed checksum check {checksum_mismatches}; "
            f"refusing to overwrite existing tag/assets.",
            {
                "block_reason": "partial_release_repair",
                "tag": tag,
                "missing_assets": missing,
                "checksum_mismatches": checksum_mismatches,
                "op_key": create_op_key,
                "asset_op_key": asset_op_key,
            },
        )

    def recover_orphaned_running_tasks(
        self,
        *,
        is_pid_alive: Callable[[int], bool] = is_process_alive,
        checkpoint_fn: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[str]:
        """On startup, recover dead-worker or expired leases across all active execution stages.

        - ``RUNNING`` tasks with a dead worker, expired lease, or missing worker PID are
          WIP-checkpointed (when ``checkpoint_fn`` is provided) and have their lease cleared.
        - Post-coding / non-coding tasks (``QUEUED``, ``VERIFYING``, ``REVIEWING``,
          ``APPROVED``, ``MERGED``, ``BLOCKED``) that still hold a dead or expired lease
          have their lease cleared without WIP-checkpointing so PR heads and merged
          branches are never mutated and resume does not have to wait for lease expiry.
        - Tasks in post-coding / non-coding states with no attached lease are skipped.
        """
        recovered: list[str] = []
        now = _utc_now()
        candidate_tasks = [
            task for task in self.store.list_tasks()
            if task.get("status") in _LEASE_RECOVERY_STATUSES
        ]
        for task in candidate_tasks:
            status = str(task.get("status") or "")
            pid = task.get("worker_pid")
            expected_token = task.get("lease_token")
            exp_raw = task.get("lease_expires_at")
            has_attached_lease = expected_token is not None or pid is not None or exp_raw is not None

            if status != "RUNNING" and not has_attached_lease:
                continue

            exp_dt = _parse_iso(exp_raw)
            expired = exp_dt is None or exp_dt <= now
            dead = pid is not None and not is_pid_alive(int(pid))
            if not (dead or expired or pid is None):
                continue

            if status == "RUNNING" and checkpoint_fn is not None:
                checkpoint_fn(task)

            conn = self.store.connection
            with self.store.lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if expected_token is None:
                        cur = conn.execute(
                            """
                            UPDATE tasks
                            SET lease_token = NULL, lease_expires_at = NULL, worker_pid = NULL, updated_at = ?
                            WHERE id = ? AND status = ? AND lease_token IS NULL
                            """,
                            (_utc_iso(), task["id"], status),
                        )
                    else:
                        cur = conn.execute(
                            """
                            UPDATE tasks
                            SET lease_token = NULL, lease_expires_at = NULL, worker_pid = NULL, updated_at = ?
                            WHERE id = ? AND status = ? AND lease_token = ?
                            """,
                            (_utc_iso(), task["id"], status, expected_token),
                        )
                    conn.commit()
                    if cur.rowcount > 0:
                        recovered.append(str(task["id"]))
                except Exception:
                    conn.rollback()
                    raise
        return recovered


class LeaseHeartbeat:
    """Background daemon thread that continuously renews a task lease across async and blocking stages."""

    def __init__(
        self,
        orchestrator: TaskOrchestrator,
        task_id: str,
        lease_token: str,
        *,
        lease_seconds: int = 1800,
        interval_seconds: float | None = None,
        on_lease_lost: Callable[[BaseException], None] | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.task_id = task_id
        self.lease_token = lease_token
        self.lease_seconds = lease_seconds
        self.interval_seconds = interval_seconds
        self._on_lease_lost = on_lease_lost
        self._stop_event = threading.Event()
        self._lost_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: BaseException | None = None

    @property
    def lost(self) -> bool:
        return self._lost_event.is_set()

    def _effective_interval(self) -> float:
        if self.interval_seconds is not None:
            return max(0.05, float(self.interval_seconds))
        return max(0.05, min(self.lease_seconds / 3.0, 300.0))

    def _renew_once(self) -> bool:
        try:
            self.orchestrator.renew_lease(
                self.task_id,
                self.lease_token,
                lease_seconds=self.lease_seconds,
            )
            return True
        except (LeaseConflictError, KeyError) as exc:
            self.last_error = exc
            self._lost_event.set()
            logger.warning("Stopping lease heartbeat for task %s: %s", self.task_id, exc)
            if self._on_lease_lost is not None:
                try:
                    self._on_lease_lost(exc)
                except Exception:
                    logger.exception("on_lease_lost callback failed for task %s", self.task_id)
            return False
        except Exception as exc:
            self.last_error = exc
            logger.warning("Transient lease renewal failure for task %s: %s", self.task_id, exc)
            return True

    def _run(self, wait_interval: float) -> None:
        while not self._stop_event.wait(wait_interval):
            if not self._renew_once():
                break

    def start(self) -> LeaseHeartbeat:
        if self._thread is not None:
            return self
        self._stop_event.clear()
        wait_interval = self._effective_interval()
        # If the initial lease is already near expiry (e.g., short lease TTL), renew promptly.
        task_row = self.orchestrator.store.get_task(self.task_id)
        if task_row is not None:
            exp_dt = _parse_iso(task_row.get("lease_expires_at"))
            if exp_dt is not None:
                remaining = (exp_dt - _utc_now()).total_seconds()
                if remaining < 30.0:
                    self._renew_once()
                elif self.interval_seconds is None:
                    wait_interval = min(wait_interval, max(0.05, remaining / 3.0))
        self._thread = threading.Thread(
            target=self._run,
            args=(wait_interval,),
            name=f"lease-heartbeat-{self.task_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> LeaseHeartbeat:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()
