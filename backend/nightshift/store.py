"""SQLite persistence layer with WAL mode, migrations, and hash-chained audit events.

Schema implements BLUEPRINT section 6 in full so every engine step, router
decision, handoff, login check, guard result, and event is durable across restarts.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MigrationFn = Callable[[sqlite3.Connection], None]

GENESIS_HASH = "0" * 64
DEFAULT_REVIEW_FIX_ROUNDS = 10
REVIEW_FIX_EXTENSION_BLOCK = 3
REVIEW_FIX_MAX_CEILING = 20


class LeaseConflictError(RuntimeError):
    """Raised when a task lease is missing, expired, or held by another worker."""


class _LockedCursor:
    """Thread-safe proxy around a ``sqlite3.Cursor`` serialized by ``Store._lock``."""

    def __init__(self, cursor: sqlite3.Cursor, lock: threading.RLock) -> None:
        self._cursor = cursor
        self._lock = lock

    def fetchone(self) -> Any:
        with self._lock:
            return self._cursor.fetchone()

    def fetchmany(self, size: int | None = None) -> list[Any]:
        with self._lock:
            return self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)

    def fetchall(self) -> list[Any]:
        with self._lock:
            return self._cursor.fetchall()

    def __iter__(self) -> _LockedCursor:
        return self

    def __next__(self) -> Any:
        with self._lock:
            return next(self._cursor)

    def close(self) -> None:
        with self._lock:
            self._cursor.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _LockedConnection:
    """Thread-safe proxy around a shared ``sqlite3.Connection`` serialized by an ``RLock``."""

    def __init__(self, raw: sqlite3.Connection, lock: threading.RLock) -> None:
        self._raw = raw
        self._lock = lock

    def __enter__(self) -> _LockedConnection:
        self._lock.acquire()
        try:
            self._raw.__enter__()
            return self
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        try:
            return self._raw.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._lock.release()

    def execute(self, sql: str, parameters: Any = ()) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.execute(sql, parameters), self._lock)

    def executemany(self, sql: str, seq_of_parameters: Any) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.executemany(sql, seq_of_parameters), self._lock)

    def executescript(self, sql_script: str) -> _LockedCursor:
        with self._lock:
            return _LockedCursor(self._raw.executescript(sql_script), self._lock)

    def commit(self) -> None:
        with self._lock:
            self._raw.commit()

    def rollback(self) -> None:
        with self._lock:
            self._raw.rollback()

    def close(self) -> None:
        with self._lock:
            self._raw.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _compute_event_hash(
    prev_hash: str,
    ts: str,
    level: str,
    phase_id: str | None,
    kind: str,
    plain_text: str,
    raw_path: str | None,
) -> str:
    payload = "|".join(
        [
            prev_hash,
            ts,
            level,
            phase_id or "",
            kind,
            plain_text,
            raw_path or "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _migration_001_initial_schema(conn: sqlite3.Connection) -> None:
    """Create all core tables specified in BLUEPRINT section 6."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            repo TEXT NOT NULL,
            local_path TEXT NOT NULL,
            build_rules TEXT NOT NULL DEFAULT '',
            ui_contract TEXT NOT NULL DEFAULT '',
            release_workflow TEXT NOT NULL DEFAULT 'Android build',
            artifact_glob TEXT NOT NULL DEFAULT '',
            artifact_prefix TEXT NOT NULL DEFAULT '',
            tag_prefix TEXT NOT NULL DEFAULT 'v1.0.0-preview.',
            output_folder TEXT NOT NULL DEFAULT '',
            output_dir TEXT NOT NULL DEFAULT '',
            critical_paths_json TEXT NOT NULL DEFAULT '[]',
            required_ci_jobs_json TEXT DEFAULT NULL,
            required_artifacts_by_job_json TEXT NOT NULL DEFAULT '{}',
            min_gate_duration_seconds REAL NOT NULL DEFAULT 5.0,
            min_build_duration_seconds REAL NOT NULL DEFAULT 15.0,
            screenshot_manifest_path TEXT NOT NULL DEFAULT '',
            screenshot_job_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS plans (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            title TEXT NOT NULL,
            goal TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS phases (
            id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            title TEXT NOT NULL,
            prompt TEXT NOT NULL DEFAULT '',
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            ladder TEXT NOT NULL DEFAULT 'default',
            size TEXT NOT NULL DEFAULT 'medium',
            timeout_minutes INTEGER NOT NULL DEFAULT 180,
            auto_merge INTEGER NOT NULL DEFAULT 1,
            release_after_merge INTEGER NOT NULL DEFAULT 0,
            force_rerun INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempt INTEGER NOT NULL DEFAULT 0,
            pr_number INTEGER,
            branch TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phase_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            runner TEXT NOT NULL,
            rc INTEGER,
            verified INTEGER NOT NULL DEFAULT 0,
            detail TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL,
            finished_at TEXT,
            FOREIGN KEY (phase_id) REFERENCES phases(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS engines (
            id TEXT PRIMARY KEY,
            runner TEXT NOT NULL,
            model TEXT NOT NULL,
            effort TEXT NOT NULL DEFAULT 'medium',
            skills_json TEXT NOT NULL DEFAULT '{}',
            cost_tier TEXT NOT NULL DEFAULT 'standard',
            budget_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            pinned INTEGER NOT NULL DEFAULT 0,
            command_template TEXT NOT NULL DEFAULT '[]',
            usage_parser TEXT NOT NULL DEFAULT '',
            quota_patterns_json TEXT NOT NULL DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS router_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            step_id INTEGER,
            chosen TEXT NOT NULL,
            reason TEXT NOT NULL,
            scores_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (step_id) REFERENCES steps(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS phase_assignments (
            phase_id TEXT PRIMARY KEY,
            planned_engine TEXT,
            override_engine TEXT,
            model TEXT,
            effort TEXT NOT NULL DEFAULT 'medium',
            FOREIGN KEY (phase_id) REFERENCES phases(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS priority_list (
            position INTEGER PRIMARY KEY,
            engine TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            effort TEXT NOT NULL DEFAULT 'medium'
        );

        CREATE TABLE IF NOT EXISTS guard_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phase_id TEXT NOT NULL,
            guard TEXT NOT NULL,
            passed INTEGER NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (phase_id) REFERENCES phases(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS handoffs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phase_id TEXT NOT NULL,
            from_engine TEXT NOT NULL,
            to_engine TEXT NOT NULL,
            reason TEXT NOT NULL,
            checkpoint_sha TEXT NOT NULL,
            ts TEXT NOT NULL,
            FOREIGN KEY (phase_id) REFERENCES phases(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS parked (
            phase_id TEXT PRIMARY KEY,
            reason TEXT NOT NULL,
            next_step TEXT NOT NULL,
            stacked_children_json TEXT NOT NULL DEFAULT '[]',
            parked_at TEXT NOT NULL,
            FOREIGN KEY (phase_id) REFERENCES phases(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS login_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tool TEXT NOT NULL,
            state TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            back_at TEXT,
            checked_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS engine_stats (
            engine TEXT NOT NULL,
            size TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            successes INTEGER NOT NULL DEFAULT 0,
            minutes REAL NOT NULL DEFAULT 0.0,
            est_cost REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (engine, size)
        );

        CREATE TABLE IF NOT EXISTS council_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id TEXT NOT NULL,
            role TEXT NOT NULL,
            engine TEXT NOT NULL,
            input TEXT NOT NULL DEFAULT '',
            output TEXT NOT NULL DEFAULT '',
            usage_estimate TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS runner_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            runner TEXT NOT NULL,
            model TEXT NOT NULL,
            event TEXT NOT NULL,
            reset_at TEXT,
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS durations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            runner TEXT NOT NULL,
            seconds REAL NOT NULL,
            recorded_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            level TEXT NOT NULL,
            phase_id TEXT,
            kind TEXT NOT NULL,
            plain_text TEXT NOT NULL,
            raw_path TEXT,
            prev_hash TEXT NOT NULL,
            hash TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_phases_plan_id ON phases(plan_id);
        CREATE INDEX IF NOT EXISTS idx_steps_phase_id ON steps(phase_id);
        CREATE INDEX IF NOT EXISTS idx_events_phase_id ON events(phase_id);
        CREATE INDEX IF NOT EXISTS idx_login_checks_tool ON login_checks(tool, checked_at);
        CREATE INDEX IF NOT EXISTS idx_runner_ledger_runner ON runner_ledger(runner, created_at);
        """
    )


def _migration_002_project_columns(conn: sqlite3.Connection) -> None:
    """Upgrade databases created before the project release settings existed."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    for name, definition in (
        ("ui_contract", "TEXT NOT NULL DEFAULT ''"),
        ("release_workflow", "TEXT NOT NULL DEFAULT 'Android build'"),
        ("artifact_prefix", "TEXT NOT NULL DEFAULT ''"),
        ("tag_prefix", "TEXT NOT NULL DEFAULT 'v1.0.0-preview.'"),
        ("output_dir", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {name} {definition}")
    conn.execute("UPDATE projects SET output_dir = output_folder WHERE output_dir = ''")


def _migration_003_nullable_router_step(conn: sqlite3.Connection) -> None:
    """Allow decisions made before a step exists while preserving prior decisions."""
    columns = {row[1]: row for row in conn.execute("PRAGMA table_info(router_decisions)")}
    if not columns or not columns["step_id"][3]:
        return
    conn.execute("""CREATE TABLE router_decisions_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        step_id INTEGER,
        chosen TEXT NOT NULL,
        reason TEXT NOT NULL,
        scores_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        FOREIGN KEY (step_id) REFERENCES steps(id) ON DELETE CASCADE
    )""")
    conn.execute("""INSERT INTO router_decisions_new
        (id, step_id, chosen, reason, scores_json, created_at)
        SELECT id, step_id, chosen, reason, scores_json, created_at FROM router_decisions""")
    conn.execute("DROP TABLE router_decisions")
    conn.execute("ALTER TABLE router_decisions_new RENAME TO router_decisions")


def _migration_004_token_optimizer_tables(conn: sqlite3.Connection) -> None:
    """Create tables for token optimizer tool states and A/B measurement runs (BLUEPRINT 5g)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS token_tool_states (
            tool TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 0,
            installed_version TEXT NOT NULL DEFAULT '',
            sha256_verified INTEGER NOT NULL DEFAULT 0,
            isolation_passed INTEGER NOT NULL DEFAULT 0,
            isolation_method TEXT NOT NULL DEFAULT '',
            auto_disabled INTEGER NOT NULL DEFAULT 0,
            warning TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS token_ab_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tool TEXT NOT NULL,
            enabled INTEGER NOT NULL,
            phase_kind TEXT NOT NULL DEFAULT 'default',
            engine TEXT NOT NULL DEFAULT '',
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            turns INTEGER NOT NULL DEFAULT 1,
            retry_turns INTEGER NOT NULL DEFAULT 0,
            success INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_token_ab_runs_tool_kind
            ON token_ab_runs(tool, phase_kind, enabled);
        """
    )


def _migration_005_agent_pipeline(conn: sqlite3.Connection) -> None:
    """Create agent pipeline tables and contract immutability triggers (AGENT_PIPELINE §5)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            phase_id TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            title TEXT NOT NULL,
            branch TEXT NOT NULL UNIQUE,
            risk_class TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'QUEUED',
            blocked_from_status TEXT NOT NULL DEFAULT '',
            contract_id TEXT NOT NULL,
            contract_sha256 TEXT NOT NULL,
            active_attempt_id INTEGER,
            pr_number INTEGER,
            head_sha TEXT,
            expected_base_sha TEXT,
            ci_run_id TEXT,
            review_sha TEXT,
            approved_sha TEXT,
            merge_sha TEXT,
            merged_at TEXT,
            release_tag TEXT,
            smoke_verified_at TEXT,
            contributing_providers_json TEXT NOT NULL DEFAULT '[]',
            owner_override_engine TEXT,
            owner_approved_by TEXT,
            owner_approved_sha TEXT,
            owner_approved_at TEXT,
            assertion_waiver_sha TEXT,
            assertion_waiver_reason TEXT NOT NULL DEFAULT '',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            ci_fix_rounds INTEGER NOT NULL DEFAULT 0,
            review_fix_rounds INTEGER NOT NULL DEFAULT 0,
            block_reason TEXT NOT NULL DEFAULT '',
            block_detail TEXT NOT NULL DEFAULT '',
            next_step TEXT NOT NULL DEFAULT '',
            failure_reason TEXT NOT NULL DEFAULT '',
            worker_pid INTEGER,
            lease_token TEXT,
            lease_expires_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            finished_at TEXT,
            FOREIGN KEY (phase_id) REFERENCES phases(id) ON DELETE CASCADE,
            FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS task_contracts (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            risk_class TEXT NOT NULL,
            risk_factors_json TEXT NOT NULL,
            acceptance_criteria_json TEXT NOT NULL,
            allowed_globs_json TEXT NOT NULL,
            forbidden_globs_json TEXT NOT NULL,
            budget_json TEXT NOT NULL,
            owner_approval_required INTEGER NOT NULL DEFAULT 0,
            canonical_json TEXT NOT NULL,
            contract_sha256 TEXT NOT NULL,
            frozen_at TEXT NOT NULL,
            UNIQUE (task_id, version),
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );

        CREATE TRIGGER IF NOT EXISTS trg_task_contracts_no_update
        BEFORE UPDATE ON task_contracts
        BEGIN
            SELECT RAISE(ABORT, 'task_contracts rows are immutable; insert a new version instead');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_task_contracts_no_delete
        BEFORE DELETE ON task_contracts
        BEGIN
            SELECT RAISE(ABORT, 'task_contracts rows are append-only and cannot be deleted');
        END;

        CREATE TABLE IF NOT EXISTS task_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            role TEXT NOT NULL,
            engine_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            input_ref TEXT NOT NULL,
            output_ref TEXT NOT NULL,
            decision_reason TEXT NOT NULL DEFAULT '',
            head_sha_before TEXT,
            head_sha_after TEXT,
            rc INTEGER,
            outcome TEXT NOT NULL,
            wall_seconds REAL NOT NULL DEFAULT 0.0,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS task_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            from_status TEXT NOT NULL,
            to_status TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            reason TEXT NOT NULL,
            actor TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS remote_operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            op_kind TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            lease_token TEXT NOT NULL,
            target_ref TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            result_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS pipeline_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            attempt_id INTEGER,
            role TEXT NOT NULL,
            engine_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            risk_class TEXT NOT NULL,
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            est_token_cost_usd REAL NOT NULL DEFAULT 0.0,
            ci_minutes REAL NOT NULL DEFAULT 0.0,
            artifact_mb REAL NOT NULL DEFAULT 0.0,
            wall_seconds REAL NOT NULL DEFAULT 0.0,
            outcome TEXT NOT NULL,
            is_estimate INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
            FOREIGN KEY (attempt_id) REFERENCES task_attempts(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS model_scores (
            engine_id TEXT NOT NULL,
            model TEXT NOT NULL,
            role TEXT NOT NULL,
            risk_class TEXT NOT NULL,
            sample_tasks INTEGER NOT NULL DEFAULT 0,
            accepted_tasks INTEGER NOT NULL DEFAULT 0,
            total_attempts INTEGER NOT NULL DEFAULT 0,
            regression_count INTEGER NOT NULL DEFAULT 0,
            avg_retries REAL NOT NULL DEFAULT 0.0,
            avg_turnaround_min REAL NOT NULL DEFAULT 0.0,
            total_cost_usd_est REAL NOT NULL DEFAULT 0.0,
            cost_per_accepted_usd_est REAL NOT NULL DEFAULT 0.0,
            benchmark_graduated INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (engine_id, model, role, risk_class)
        );

        CREATE TABLE IF NOT EXISTS evidence_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            contract_sha256 TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            build_id TEXT NOT NULL DEFAULT '',
            duration_seconds REAL NOT NULL DEFAULT 0.0,
            artifact_paths_json TEXT NOT NULL DEFAULT '[]',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            verified INTEGER NOT NULL DEFAULT 0,
            rejection_reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS release_verifications (
            tag TEXT PRIMARY KEY,
            task_id TEXT,
            repo TEXT NOT NULL,
            merge_sha TEXT NOT NULL,
            previous_good_tag TEXT,
            artifact_sha256 TEXT NOT NULL,
            smoke_command TEXT NOT NULL,
            smoke_status TEXT NOT NULL,
            smoke_detail TEXT NOT NULL DEFAULT '',
            verified_at TEXT,
            rolled_back_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_tasks_phase_id ON tasks(phase_id);
        CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
        CREATE INDEX IF NOT EXISTS idx_task_contracts_task_id ON task_contracts(task_id, version);
        CREATE INDEX IF NOT EXISTS idx_evidence_records_task_sha ON evidence_records(task_id, commit_sha);
        """
    )


def _migration_006_project_evidence_columns(conn: sqlite3.Connection) -> None:
    """Persist per-project CI and screenshot evidence integrity settings (Phase 8d)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    for name, definition in (
        ("required_ci_jobs_json", "TEXT DEFAULT NULL"),
        ("required_artifacts_by_job_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("min_gate_duration_seconds", "REAL NOT NULL DEFAULT 5.0"),
        ("min_build_duration_seconds", "REAL NOT NULL DEFAULT 15.0"),
        ("screenshot_manifest_path", "TEXT NOT NULL DEFAULT ''"),
        ("screenshot_job_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {name} {definition}")


def _migration_007_project_release_smoke_columns(conn: sqlite3.Connection) -> None:
    """Persist per-project post-release launch/smoke verification settings (Phase 8e)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    for name, definition in (
        ("smoke_command", "TEXT NOT NULL DEFAULT ''"),
        ("smoke_timeout_seconds", "INTEGER NOT NULL DEFAULT 120"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {name} {definition}")


def _migration_008_release_verifications_repo_tag_pk(conn: sqlite3.Connection) -> None:
    """Scope release_verifications primary key by (repo, tag) so repositories never collide."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS release_verifications_v8 (
            repo TEXT NOT NULL,
            tag TEXT NOT NULL,
            task_id TEXT,
            merge_sha TEXT NOT NULL,
            previous_good_tag TEXT,
            artifact_sha256 TEXT NOT NULL,
            smoke_command TEXT NOT NULL,
            smoke_status TEXT NOT NULL,
            smoke_detail TEXT NOT NULL DEFAULT '',
            verified_at TEXT,
            rolled_back_at TEXT,
            PRIMARY KEY (repo, tag)
        );

        INSERT OR REPLACE INTO release_verifications_v8 (
            repo, tag, task_id, merge_sha, previous_good_tag,
            artifact_sha256, smoke_command, smoke_status, smoke_detail,
            verified_at, rolled_back_at
        )
        SELECT repo, tag, task_id, merge_sha, previous_good_tag,
               artifact_sha256, smoke_command, smoke_status, smoke_detail,
               verified_at, rolled_back_at
        FROM release_verifications;

        DROP TABLE release_verifications;
        ALTER TABLE release_verifications_v8 RENAME TO release_verifications;

        CREATE INDEX IF NOT EXISTS idx_release_verifications_repo_status
            ON release_verifications(repo, smoke_status);
        """
    )


def _migration_009_project_ladders_and_codex_review(conn: sqlite3.Connection) -> None:
    """Store ladders per project, add require_codex_review (default ON), and combined governance approval."""
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "projects" in tables:
        proj_cols = {row["name"] for row in conn.execute("PRAGMA table_info(projects)").fetchall()}
        if "ladders_json" not in proj_cols:
            conn.execute("ALTER TABLE projects ADD COLUMN ladders_json TEXT NOT NULL DEFAULT '{}'")
        if "require_codex_review" not in proj_cols:
            conn.execute("ALTER TABLE projects ADD COLUMN require_codex_review INTEGER NOT NULL DEFAULT 1")

    if "phases" in tables:
        phase_cols = {row["name"] for row in conn.execute("PRAGMA table_info(phases)").fetchall()}
        if "require_codex_review" not in phase_cols:
            conn.execute("ALTER TABLE phases ADD COLUMN require_codex_review INTEGER NOT NULL DEFAULT 1")

    if "tasks" in tables:
        task_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "require_codex_review" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN require_codex_review INTEGER NOT NULL DEFAULT 1")
        if "combined_governance_approved_sha" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN combined_governance_approved_sha TEXT")
        if "combined_governance_approved_reason" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN combined_governance_approved_reason TEXT NOT NULL DEFAULT ''")

    # Migrate existing global engines.ladders to the matching project
    if "settings" in tables and "projects" in tables and "phases" in tables and "plans" in tables:
        row = conn.execute("SELECT value FROM settings WHERE key = 'engines.ladders'").fetchone()
        if row and row["value"]:
            try:
                global_ladders = json.loads(row["value"])
            except Exception:
                global_ladders = None
            if isinstance(global_ladders, dict) and global_ladders:
                ladder_keys = {str(k) for k in global_ladders.keys()}
                projects = conn.execute("SELECT id, ladders_json FROM projects ORDER BY updated_at DESC").fetchall()
                target_pid: str | None = None
                for proj in projects:
                    if str(proj["ladders_json"] or "{}") not in ("", "{}"):
                        continue
                    phase_ladders = {
                        str(r["ladder"])
                        for r in conn.execute(
                            "SELECT DISTINCT ph.ladder FROM phases ph JOIN plans pl ON ph.plan_id = pl.id WHERE pl.project_id = ?",
                            (proj["id"],),
                        ).fetchall()
                    }
                    if phase_ladders & ladder_keys:
                        target_pid = str(proj["id"])
                        break
                if target_pid is None:
                    empty_projs = [str(p["id"]) for p in projects if str(p["ladders_json"] or "{}") in ("", "{}")]
                    if empty_projs:
                        target_pid = empty_projs[0]
                if target_pid is not None:
                    conn.execute(
                        "UPDATE projects SET ladders_json = ? WHERE id = ?",
                        (json.dumps(global_ladders), target_pid),
                    )


def _migration_010_ci_rerun_reservations(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE ci_rerun_reservations (
        project TEXT NOT NULL, head_sha TEXT NOT NULL, evidence_digest TEXT NOT NULL,
        utc_day TEXT NOT NULL,
        PRIMARY KEY (project, head_sha, evidence_digest)
    )""")


def _migration_011_lessons(conn: sqlite3.Connection) -> None:
    """Keep lessons and explicit archive approvals durable."""
    conn.executescript("""
        CREATE TABLE lessons (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('check', 'lesson')),
            text TEXT NOT NULL, tags_json TEXT NOT NULL, replay_json TEXT NOT NULL,
            created_at TEXT NOT NULL, archived_at TEXT
        );
        CREATE TABLE lesson_occurrences (
            id TEXT PRIMARY KEY, tag TEXT NOT NULL, occurred_at TEXT NOT NULL
        );
        CREATE TABLE archive_requests (
            id TEXT PRIMARY KEY, lesson_id TEXT NOT NULL REFERENCES lessons(id),
            requested_by TEXT NOT NULL, requested_at TEXT NOT NULL,
            approved_by TEXT, approved_at TEXT
        );
        CREATE TRIGGER lessons_no_delete BEFORE DELETE ON lessons BEGIN
            SELECT RAISE(ABORT, 'lessons cannot be deleted');
        END;
        CREATE TRIGGER lessons_archive_approval BEFORE UPDATE OF archived_at ON lessons
        WHEN NEW.archived_at IS NOT NULL AND OLD.archived_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM archive_requests WHERE lesson_id = NEW.id
              AND approved_by IS NOT NULL AND approved_at IS NOT NULL
        ) BEGIN SELECT RAISE(ABORT, 'archive requires owner approval'); END;
    """)

def _migration_012_lesson_archive_insert_guard(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TRIGGER lessons_archive_insert_approval BEFORE INSERT ON lessons
        WHEN NEW.archived_at IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM archive_requests WHERE lesson_id = NEW.id
              AND approved_by IS NOT NULL AND approved_at IS NOT NULL
        ) BEGIN SELECT RAISE(ABORT, 'archive requires owner approval'); END;
    """)

def _migration_013_archive_request_reason(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE archive_requests ADD COLUMN reason TEXT NOT NULL DEFAULT ''")

def _migration_014_retire_and_dismiss(conn: sqlite3.Connection) -> None:
    """Retire phases and dismiss parked cards without deleting anything (history stays intact)."""
    for table, column in (("phases", "retired_at"), ("parked", "dismissed_at")):
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if exists and column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


def _migration_015_ci_observations(conn: sqlite3.Connection) -> None:
    """Live CI observations: display-only, never read by the merge gate (that reads evidence_records).

    One row per task, head commit and job; a blank job is the whole-watch state (unavailable, moved head).
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS ci_observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        observed_sha TEXT NOT NULL DEFAULT '',
        provider TEXT NOT NULL DEFAULT '',
        job TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        details_url TEXT NOT NULL DEFAULT '',
        build_id TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        observed_at TEXT NOT NULL,
        UNIQUE (task_id, head_sha, job),
        FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )""")


def _migration_016_project_gate_ci_jobs(conn: sqlite3.Connection) -> None:
    """Per-project quick check jobs that use the shorter gate minimum duration instead of the build one."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    if columns and "gate_ci_jobs_json" not in columns:
        conn.execute("ALTER TABLE projects ADD COLUMN gate_ci_jobs_json TEXT NOT NULL DEFAULT '[]'")


def _migration_017_incidents_and_recovery_attempts(conn: sqlite3.Connection) -> None:
    """Durable incident groups and recovery attempts (instrumentation only; nothing reads them to act).

    ``incidents`` groups raw ``lesson_occurrences`` by failure signature; ``incident_occurrences`` links the two
    so no fact is stored twice. ``recovery_attempts`` records what NightShift tried, with an outcome that only
    ``VERIFIED`` evidence may mark successful. Free-text excerpts are stored as untrusted data columns.
    """
    conn.executescript("""
        CREATE TABLE incidents (
            id TEXT PRIMARY KEY,
            signature TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            occurrence_count INTEGER NOT NULL DEFAULT 0,
            project_id TEXT, phase_id TEXT, task_id TEXT,
            untrusted_excerpt TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE incident_occurrences (
            occurrence_id TEXT PRIMARY KEY REFERENCES lesson_occurrences(id),
            incident_id TEXT NOT NULL REFERENCES incidents(id)
        );
        CREATE INDEX idx_incident_occurrences_incident ON incident_occurrences(incident_id);
        CREATE TABLE recovery_attempts (
            id TEXT PRIMARY KEY,
            incident_id TEXT REFERENCES incidents(id),
            mechanism TEXT NOT NULL,
            remedy TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('STARTED', 'VERIFIED', 'FAILED', 'INCONCLUSIVE')),
            idempotency_key TEXT NOT NULL UNIQUE,
            project_id TEXT, phase_id TEXT, task_id TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            verification_method TEXT,
            untrusted_evidence TEXT NOT NULL DEFAULT '',
            CHECK(status <> 'VERIFIED' OR (verification_method IS NOT NULL AND verification_method <> ''))
        );
        CREATE INDEX idx_recovery_attempts_incident ON recovery_attempts(incident_id);
        CREATE INDEX idx_recovery_attempts_status ON recovery_attempts(status);
        CREATE TRIGGER incidents_no_delete BEFORE DELETE ON incidents BEGIN
            SELECT RAISE(ABORT, 'incidents cannot be deleted');
        END;
        CREATE TRIGGER recovery_attempts_no_delete BEFORE DELETE ON recovery_attempts BEGIN
            SELECT RAISE(ABORT, 'recovery attempts cannot be deleted');
        END;
        CREATE TRIGGER recovery_attempts_final_status BEFORE UPDATE OF status ON recovery_attempts
        WHEN OLD.status <> 'STARTED' BEGIN
            SELECT RAISE(ABORT, 'a finished recovery attempt cannot change outcome');
        END;
    """)


def _migration_018_router_decision_roles(conn: sqlite3.Connection) -> None:
    """Record which role, provider and model each routing decision was for, so the app can show it."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='router_decisions'").fetchone():
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(router_decisions)")}
    for column in ("role", "provider", "model"):
        if column not in cols:
            conn.execute(f"ALTER TABLE router_decisions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")


MIGRATIONS: list[tuple[int, str, MigrationFn]] = [
    (1, "001_initial_schema", _migration_001_initial_schema),
    (2, "002_project_columns", _migration_002_project_columns),
    (3, "003_nullable_router_step", _migration_003_nullable_router_step),
    (4, "004_token_optimizer_tables", _migration_004_token_optimizer_tables),
    (5, "005_agent_pipeline", _migration_005_agent_pipeline),
    (6, "006_project_evidence_columns", _migration_006_project_evidence_columns),
    (7, "007_project_release_smoke_columns", _migration_007_project_release_smoke_columns),
    (8, "008_release_verifications_repo_tag_pk", _migration_008_release_verifications_repo_tag_pk),
    (9, "009_project_ladders_and_codex_review", _migration_009_project_ladders_and_codex_review),
    (10, "010_ci_rerun_reservations", _migration_010_ci_rerun_reservations),
    (11, "011_lessons", _migration_011_lessons),
    (12, "012_lesson_archive_insert_guard", _migration_012_lesson_archive_insert_guard),
    (13, "013_archive_request_reason", _migration_013_archive_request_reason),
    (14, "014_retire_and_dismiss", _migration_014_retire_and_dismiss),
    (15, "015_ci_observations", _migration_015_ci_observations),
    (16, "016_project_gate_ci_jobs", _migration_016_project_gate_ci_jobs),
    (17, "017_incidents_and_recovery_attempts", _migration_017_incidents_and_recovery_attempts),
    (18, "018_router_decision_roles", _migration_018_router_decision_roles),
]


class Store:
    """Durable SQLite store using WAL mode and ordered schema migrations."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        raw_conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA busy_timeout = 5000;")
        raw_conn.execute("PRAGMA foreign_keys = ON;")
        raw_conn.execute("PRAGMA journal_mode = WAL;")
        raw_conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn = _LockedConnection(raw_conn, self._lock)

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def connection(self) -> Any:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def migrate(self) -> list[int]:
        """Apply all pending migrations in order and return applied version numbers."""
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                """
            )
        rows = self._conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        applied_versions = {int(row["version"]) for row in rows}
        newly_applied: list[int] = []
        for version, name, fn in MIGRATIONS:
            if version in applied_versions:
                continue
            with self._conn:
                fn(self._conn)
                self._conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, _utc_now()),
                )
            newly_applied.append(version)
        return newly_applied

    def current_schema_version(self) -> int:
        """Return the highest applied migration version, or 0 if uninitialized."""
        row = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if row is None:
            return 0
        ver = self._conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
        return int(ver["v"]) if ver and ver["v"] is not None else 0

    def list_tables(self) -> set[str]:
        """Return all user table names present in the database."""
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row["name"]) for row in rows}

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def create_project(
        self,
        project_id: str,
        name: str,
        repo: str,
        local_path: str,
        *,
        build_rules: str = "",
        ui_contract: str = "",
        release_workflow: str = "Android build",
        artifact_glob: str = "",
        artifact_prefix: str = "",
        tag_prefix: str = "v1.0.0-preview.",
        output_folder: str = "",
        output_dir: str = "",
        critical_paths_json: str = "[]",
        required_ci_jobs_json: str | None = None,
        required_artifacts_by_job_json: str = "{}",
        min_gate_duration_seconds: float = 5.0,
        min_build_duration_seconds: float = 15.0,
        screenshot_manifest_path: str = "",
        screenshot_job_name: str = "",
        smoke_command: str = "",
        gate_ci_jobs_json: str = "[]",
        smoke_timeout_seconds: int = 120,
        ladders_json: str = "{}",
        require_codex_review: bool = True,
    ) -> dict[str, Any]:
        now = _utc_now()
        effective_output = output_dir or output_folder
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO projects (
                    id, name, repo, local_path, build_rules, ui_contract,
                    release_workflow, artifact_glob, artifact_prefix, tag_prefix,
                    output_folder, output_dir, critical_paths_json,
                    required_ci_jobs_json, required_artifacts_by_job_json,
                    min_gate_duration_seconds, min_build_duration_seconds,
                    screenshot_manifest_path, screenshot_job_name,
                    smoke_command, smoke_timeout_seconds, ladders_json, require_codex_review,
                    gate_ci_jobs_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    name,
                    repo,
                    local_path,
                    build_rules,
                    ui_contract,
                    release_workflow,
                    artifact_glob,
                    artifact_prefix,
                    tag_prefix,
                    effective_output,
                    effective_output,
                    critical_paths_json,
                    required_ci_jobs_json,
                    required_artifacts_by_job_json,
                    float(min_gate_duration_seconds),
                    float(min_build_duration_seconds),
                    screenshot_manifest_path,
                    screenshot_job_name,
                    smoke_command,
                    int(smoke_timeout_seconds),
                    ladders_json,
                    1 if require_codex_review else 0,
                    gate_ci_jobs_json or "[]",
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row)

    def get_project_ladders(self, project_id: str | None = None) -> dict[str, Any]:
        """Return ladders for ``project_id``, falling back to legacy global setting if empty."""
        proj = self.get_project(project_id) if project_id else None
        if proj is None and not project_id:
            projects = self.list_projects()
            if len(projects) == 1:
                proj = projects[0]
        if proj is not None:
            raw = str(proj.get("ladders_json") or "{}")
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed:
                    return parsed
            except Exception:
                pass
        legacy_raw = self.get_setting("engines.ladders")
        if legacy_raw:
            try:
                parsed = json.loads(legacy_raw)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {}

    def set_project_ladders(
        self,
        project_id: str,
        ladders: dict[str, Any],
        *,
        merge: bool = False,
    ) -> dict[str, Any]:
        """Persist ladders for a single project without overwriting other projects."""
        current = self.get_project_ladders(project_id) if merge else {}
        merged = {**current, **ladders} if merge else dict(ladders)
        self.update_project(project_id, ladders_json=json.dumps(merged))
        return merged

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row is not None else None

    def update_project(self, project_id: str, **kwargs: Any) -> dict[str, Any]:
        if not kwargs:
            proj = self.get_project(project_id)
            if proj is None:
                raise KeyError(f"Project not found: {project_id}")
            return proj
        kwargs["updated_at"] = _utc_now()
        if "output_dir" in kwargs and "output_folder" not in kwargs:
            kwargs["output_folder"] = kwargs["output_dir"]
        elif "output_folder" in kwargs and "output_dir" not in kwargs:
            kwargs["output_dir"] = kwargs["output_folder"]
        fields = ", ".join(f"{k} = ?" for k in kwargs)
        values = list(kwargs.values()) + [project_id]
        with self._conn:
            self._conn.execute(f"UPDATE projects SET {fields} WHERE id = ?", values)
        return dict(self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())

    def list_projects(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM projects ORDER BY created_at ASC").fetchall()
        return [dict(r) for r in rows]

    def delete_project(self, project_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    def create_plan(self, plan_id: str, project_id: str, title: str, goal: str = "") -> dict[str, Any]:
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO plans (id, project_id, title, goal, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'draft', ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    goal = excluded.goal,
                    updated_at = excluded.updated_at
                """,
                (plan_id, project_id, title, goal, now, now),
            )
        row = self._conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        return dict(row)

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_plans(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if project_id:
            rows = self._conn.execute("SELECT * FROM plans WHERE project_id = ? ORDER BY created_at ASC", (project_id,)).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM plans ORDER BY created_at ASC").fetchall()
        return [dict(r) for r in rows]

    def delete_plan(self, plan_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM plans WHERE id = ?", (plan_id,))

    def upsert_phase(
        self,
        phase_id: str,
        plan_id: str,
        title: str,
        branch: str,
        *,
        status: str = "pending",
        attempt: int = 0,
        pr_number: int | None = None,
        prompt: str = "",
        depends_on_json: str = "[]",
        size: str = "medium",
        position: int = 0,
        ladder: str = "default",
        timeout_minutes: int = 180,
        auto_merge: bool = True,
        release_after_merge: bool = False,
        force_rerun: bool = False,
        require_codex_review: bool = True,
    ) -> dict[str, Any]:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO phases (
                    id, plan_id, title, prompt, depends_on_json, size, position,
                    status, attempt, pr_number, branch, ladder, timeout_minutes,
                    auto_merge, release_after_merge, force_rerun, require_codex_review
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    prompt = excluded.prompt,
                    depends_on_json = excluded.depends_on_json,
                    size = excluded.size,
                    position = excluded.position,
                    status = excluded.status,
                    attempt = excluded.attempt,
                    pr_number = excluded.pr_number,
                    branch = excluded.branch,
                    ladder = excluded.ladder, timeout_minutes = excluded.timeout_minutes,
                    auto_merge = excluded.auto_merge, release_after_merge = excluded.release_after_merge,
                    force_rerun = excluded.force_rerun,
                    require_codex_review = excluded.require_codex_review
                """,
                (
                    phase_id,
                    plan_id,
                    title,
                    prompt,
                    depends_on_json,
                    size,
                    position,
                    status,
                    attempt,
                    pr_number,
                    branch, ladder, timeout_minutes, int(auto_merge), int(release_after_merge), int(force_rerun),
                    int(require_codex_review),
                ),
            )
        row = self._conn.execute("SELECT * FROM phases WHERE id = ?", (phase_id,)).fetchone()
        return dict(row)

    def get_phase(self, phase_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM phases WHERE id = ?", (phase_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_phases(
        self,
        plan_id: str | None = None,
        *,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if project_id is not None:
            if plan_id:
                rows = self._conn.execute(
                    """
                    SELECT ph.* FROM phases ph
                    INNER JOIN plans pl ON ph.plan_id = pl.id
                    WHERE pl.project_id = ? AND ph.plan_id = ?
                    ORDER BY ph.position ASC, ph.id ASC
                    """,
                    (project_id, plan_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT ph.* FROM phases ph
                    INNER JOIN plans pl ON ph.plan_id = pl.id
                    WHERE pl.project_id = ?
                    ORDER BY ph.position ASC, ph.id ASC
                    """,
                    (project_id,),
                ).fetchall()
        elif plan_id:
            rows = self._conn.execute(
                "SELECT * FROM phases WHERE plan_id = ? ORDER BY position ASC, id ASC", (plan_id,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM phases ORDER BY position ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def update_phase(self, phase_id: str, **kwargs: Any) -> dict[str, Any]:
        if not kwargs:
            p = self.get_phase(phase_id)
            if p is None:
                raise KeyError(f"Phase not found: {phase_id}")
            return p
        status_val = kwargs.get("status")
        set_parts = [f"{k} = ?" for k in kwargs]
        values = list(kwargs.values())
        if (
            status_val is not None
            and status_val not in ("pending", "merged", "skipped", "paused")
            and "started_at" not in kwargs
        ):
            set_parts.append("started_at = COALESCE(started_at, ?)")
            values.append(_utc_now())
        fields = ", ".join(set_parts)
        values.append(phase_id)
        with self._conn:
            self._conn.execute(f"UPDATE phases SET {fields} WHERE id = ?", values)
        row = self._conn.execute("SELECT * FROM phases WHERE id = ?", (phase_id,)).fetchone()
        return dict(row)

    def delete_phase(self, phase_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM phases WHERE id = ?", (phase_id,))

    def record_step(
        self,
        phase_id: str,
        kind: str,
        runner: str,
        *,
        rc: int | None = None,
        verified: int = 0,
        detail: str = "",
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> int:
        now = _utc_now()
        start = started_at or now
        fin = finished_at or now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO steps (phase_id, kind, runner, rc, verified, detail, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (phase_id, kind, runner, rc, verified, detail, start, fin),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def update_step(self, step_id: int, **kwargs: Any) -> None:
        if not kwargs:
            return
        fields = ", ".join(f"{k} = ?" for k in kwargs)
        values = list(kwargs.values()) + [step_id]
        with self._conn:
            self._conn.execute(f"UPDATE steps SET {fields} WHERE id = ?", values)

    def get_step(self, step_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM steps WHERE id = ?", (step_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_steps(self, phase_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM steps WHERE phase_id = ? ORDER BY id ASC", (phase_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def record_guard_result(
        self,
        phase_id: str,
        guard: str,
        passed: bool,
        detail: str = "",
    ) -> int:
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO guard_results (phase_id, guard, passed, detail, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (phase_id, guard, 1 if passed else 0, detail, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_guard_results(self, phase_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM guard_results WHERE phase_id = ? ORDER BY id ASC", (phase_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def record_handoff(
        self,
        phase_id: str,
        from_engine: str,
        to_engine: str,
        reason: str,
        checkpoint_sha: str,
        ts: str | None = None,
    ) -> int:
        timestamp = ts or _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO handoffs (phase_id, from_engine, to_engine, reason, checkpoint_sha, ts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (phase_id, from_engine, to_engine, reason, checkpoint_sha, timestamp),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_handoffs(self, phase_id: str | None = None) -> list[dict[str, Any]]:
        if phase_id:
            rows = self._conn.execute(
                "SELECT * FROM handoffs WHERE phase_id = ? ORDER BY id ASC", (phase_id,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM handoffs ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def park_phase(
        self,
        phase_id: str,
        reason: str,
        next_step: str,
        stacked_children: list[str] | None = None,
    ) -> None:
        now = _utc_now()
        stacked_json = json.dumps(stacked_children or [])
        # Parking again with the same reason (to record stacked children) is bookkeeping, not a new stop.
        # A retry that fails again is a new stop: the phase has left "parked" to run, even though its record stays.
        before = self._conn.execute(
            "SELECT pk.reason AS reason, ph.status AS status FROM parked pk LEFT JOIN phases ph ON ph.id = pk.phase_id "
            "WHERE pk.phase_id = ?",
            (phase_id,),
        ).fetchone()
        new_stop = before is None or str(before["reason"]) != reason or str(before["status"]) != "parked"
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO parked (phase_id, reason, next_step, stacked_children_json, parked_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(phase_id) DO UPDATE SET
                    reason = excluded.reason,
                    next_step = excluded.next_step,
                    stacked_children_json = excluded.stacked_children_json,
                    parked_at = excluded.parked_at,
                    dismissed_at = NULL
                """,
                (phase_id, reason, next_step, stacked_json, now),
            )
            self._conn.execute("UPDATE phases SET status = 'parked' WHERE id = ?", (phase_id,))
        # Every stop leaves a lesson (what stopped, cause, fix). Best effort: never blocks the park.
        from nightshift.stop_lessons import save_stop_lesson
        save_stop_lesson(self, phase_id, reason, next_step, new_stop=new_stop)

    def unpark_phase(self, phase_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM parked WHERE phase_id = ?", (phase_id,))

    def get_parked(self, phase_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM parked WHERE phase_id = ?", (phase_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_parked(
        self, *, project_id: str | None = None, visible_only: bool = False
    ) -> list[dict[str, Any]]:
        """List parked phases. ``visible_only`` hides cards the owner dismissed and retired phases."""
        hide = " AND pk.dismissed_at IS NULL AND ph.retired_at IS NULL" if visible_only else ""
        if project_id is not None:
            rows = self._conn.execute(
                f"""
                SELECT pk.* FROM parked pk
                INNER JOIN phases ph ON pk.phase_id = ph.id
                INNER JOIN plans pl ON ph.plan_id = pl.id
                WHERE pl.project_id = ?{hide}
                ORDER BY pk.parked_at ASC
                """,
                (project_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"""
                SELECT pk.* FROM parked pk
                INNER JOIN phases ph ON pk.phase_id = ph.id
                WHERE 1 = 1{hide}
                ORDER BY pk.parked_at ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def dismiss_parked(self, phase_id: str) -> bool:
        """Hide a parked warning card. The parked record, the phase and all history are kept."""
        with self._conn:
            cur = self._conn.execute(
                "UPDATE parked SET dismissed_at = ? WHERE phase_id = ? AND dismissed_at IS NULL",
                (_utc_now(), phase_id),
            )
        return cur.rowcount > 0

    def retire_phase(self, phase_id: str) -> None:
        """Mark a phase retired: hidden from the plan list and skipped at Start run. Nothing is deleted."""
        with self._conn:
            self._conn.execute(
                "UPDATE phases SET retired_at = COALESCE(retired_at, ?) WHERE id = ?", (_utc_now(), phase_id)
            )
            self._conn.execute("UPDATE parked SET dismissed_at = COALESCE(dismissed_at, ?) WHERE phase_id = ?", (_utc_now(), phase_id))

    def unretire_phase(self, phase_id: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE phases SET retired_at = NULL WHERE id = ?", (phase_id,))

    def phase_has_history(self, phase_id: str) -> bool:
        """True when anything was ever recorded for the phase, so Plan Save must retire it, never delete it.

        History is any row in any table that references the phase by phase_id (tasks, steps, parked records,
        handoffs, guard results, events, recorded engine assignments, and any table added later) or any trace
        on the phase row itself: a PR number, a start or finish time, an attempt, or a status other than a
        fresh "pending". When unsure, the phase counts as having history: retiring is always safe, deleting
        cascades through these records.
        """
        tables = [
            str(r[0])
            for r in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != 'phases'"
            )
        ]
        for table in tables:
            cols = {str(r[1]) for r in self._conn.execute(f'PRAGMA table_info("{table}")')}
            if "phase_id" not in cols:
                continue
            if self._conn.execute(f'SELECT 1 FROM "{table}" WHERE phase_id = ? LIMIT 1', (phase_id,)).fetchone():
                return True
        row = self._conn.execute(
            "SELECT status, attempt, pr_number, started_at, finished_at FROM phases WHERE id = ?",
            (phase_id,),
        ).fetchone()
        if row is None:
            return False
        status, attempt, pr_number, started_at, finished_at = row[0], row[1], row[2], row[3], row[4]
        if pr_number is not None or started_at or finished_at:
            return True
        if attempt not in (None, 0, "0"):
            return True
        return str(status or "pending").strip().lower() != "pending"

    def record_login_check(
        self,
        tool: str,
        state: str,
        detail: str = "",
        back_at: str | None = None,
    ) -> int:
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO login_checks (tool, state, detail, back_at, checked_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (tool, state, detail, back_at, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_latest_login_checks(self) -> dict[str, dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT lc.* FROM login_checks lc
            INNER JOIN (
                SELECT tool, MAX(id) AS max_id FROM login_checks GROUP BY tool
            ) latest ON lc.id = latest.max_id
            """
        ).fetchall()
        return {str(r["tool"]): dict(r) for r in rows}

    def clear_cooldown(self, runner: str) -> int:
        """End active cooldowns for a runner by blanking reset_at (the ledger is otherwise append-only)."""
        with self._conn:
            cur = self._conn.execute(
                "UPDATE runner_ledger SET reset_at = NULL WHERE runner = ? AND reset_at IS NOT NULL AND reset_at > ?",
                (runner, _utc_now()),
            )
        return int(cur.rowcount or 0)

    def record_ledger_entry(
        self,
        runner: str,
        model: str,
        event: str,
        reset_at: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> int:
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO runner_ledger (runner, model, event, reset_at, tokens_in, tokens_out, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (runner, model, event, reset_at, tokens_in, tokens_out, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_ledger_entries(self, runner: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if runner:
            rows = self._conn.execute(
                "SELECT * FROM runner_ledger WHERE runner = ? ORDER BY id DESC LIMIT ?",
                (runner, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM runner_ledger ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_active_cooldown(self, runner: str, model: str = "") -> str | None:
        now = _utc_now()
        if model:
            row = self._conn.execute(
                """
                SELECT reset_at FROM runner_ledger
                WHERE runner = ? AND (model = ? OR model = 'default' OR model = '')
                  AND reset_at IS NOT NULL AND reset_at > ?
                ORDER BY id DESC LIMIT 1
                """,
                (runner, model, now),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT reset_at FROM runner_ledger
                WHERE runner = ? AND reset_at IS NOT NULL AND reset_at > ?
                ORDER BY id DESC LIMIT 1
                """,
                (runner, now),
            ).fetchone()
        return str(row["reset_at"]) if row is not None else None

    def record_duration(self, kind: str, runner: str, seconds: float) -> int:
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO durations (kind, runner, seconds, recorded_at)
                VALUES (?, ?, ?, ?)
                """,
                (kind, runner, float(seconds), now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def get_durations(self, kind: str | None = None, runner: str | None = None) -> list[float]:
        if kind and runner:
            rows = self._conn.execute(
                "SELECT seconds FROM durations WHERE kind = ? AND runner = ? ORDER BY id ASC",
                (kind, runner),
            ).fetchall()
        elif kind:
            rows = self._conn.execute(
                "SELECT seconds FROM durations WHERE kind = ? ORDER BY id ASC", (kind,)
            ).fetchall()
        elif runner:
            rows = self._conn.execute(
                "SELECT seconds FROM durations WHERE runner = ? ORDER BY id ASC", (runner,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT seconds FROM durations ORDER BY id ASC").fetchall()
        return [float(r["seconds"]) for r in rows]

    def upsert_engine(
        self,
        engine_id: str,
        runner: str,
        model: str,
        *,
        effort: str = "medium",
        skills_json: str = "{}",
        cost_tier: str = "standard",
        budget_json: str = "{}",
        enabled: int = 1,
        pinned: int = 0,
        command_template: str = "[]",
        usage_parser: str = "",
        quota_patterns_json: str = "[]",
    ) -> dict[str, Any]:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO engines (
                    id, runner, model, effort, skills_json, cost_tier,
                    budget_json, enabled, pinned, command_template, usage_parser, quota_patterns_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    runner = excluded.runner,
                    model = excluded.model,
                    effort = excluded.effort,
                    skills_json = excluded.skills_json,
                    cost_tier = excluded.cost_tier,
                    budget_json = excluded.budget_json,
                    enabled = excluded.enabled,
                    pinned = excluded.pinned,
                    command_template = excluded.command_template,
                    usage_parser = excluded.usage_parser,
                    quota_patterns_json = excluded.quota_patterns_json
                """,
                (
                    engine_id, runner, model, effort, skills_json, cost_tier,
                    budget_json, enabled, pinned, command_template, usage_parser, quota_patterns_json,
                ),
            )
        row = self._conn.execute("SELECT * FROM engines WHERE id = ?", (engine_id,)).fetchone()
        return dict(row)

    def get_engine(self, engine_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM engines WHERE id = ?", (engine_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_engines(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM engines ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def set_priority_list(self, items: list[dict[str, Any]]) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM priority_list")
            for idx, item in enumerate(items, start=1):
                self._conn.execute(
                    """
                    INSERT INTO priority_list (position, engine, model, effort)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        item.get("position", idx),
                        item["engine"],
                        item.get("model", ""),
                        item.get("effort", "medium"),
                    ),
                )

    def get_priority_list(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM priority_list ORDER BY position ASC").fetchall()
        return [dict(r) for r in rows]

    def upsert_phase_assignment(
        self,
        phase_id: str,
        *,
        planned_engine: str | None = None,
        override_engine: str | None = None,
        model: str | None = None,
        effort: str = "medium",
    ) -> dict[str, Any]:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO phase_assignments (phase_id, planned_engine, override_engine, model, effort)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(phase_id) DO UPDATE SET
                    planned_engine = excluded.planned_engine,
                    override_engine = excluded.override_engine,
                    model = excluded.model,
                    effort = excluded.effort
                """,
                (phase_id, planned_engine, override_engine, model, effort),
            )
        row = self._conn.execute("SELECT * FROM phase_assignments WHERE phase_id = ?", (phase_id,)).fetchone()
        return dict(row)

    def get_phase_assignment(self, phase_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM phase_assignments WHERE phase_id = ?", (phase_id,)).fetchone()
        return dict(row) if row is not None else None

    def record_router_decision(
        self,
        chosen: str,
        reason: str,
        step_id: int | None = None,
        scores_json: str = "{}",
        *,
        role: str = "",
        provider: str = "",
        model: str = "",
    ) -> int:
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO router_decisions (step_id, chosen, reason, scores_json, created_at, role, provider, model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (step_id, chosen, reason, scores_json, now, role or "", provider or "", model or ""),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_router_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM router_decisions ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def record_council_run(
        self,
        plan_id: str,
        role: str,
        engine: str,
        input_text: str = "",
        output_text: str = "",
        usage_estimate: dict[str, Any] | str = "{}",
    ) -> int:
        now = _utc_now()
        usage_json = json.dumps(usage_estimate) if isinstance(usage_estimate, dict) else str(usage_estimate)
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO council_runs (plan_id, role, engine, input, output, usage_estimate, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (plan_id, role, engine, input_text, output_text, usage_json, now),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_council_runs(self, plan_id: str | None = None) -> list[dict[str, Any]]:
        if plan_id:
            rows = self._conn.execute(
                "SELECT * FROM council_runs WHERE plan_id = ? ORDER BY id ASC", (plan_id,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM council_runs ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def update_engine_stats(
        self,
        engine: str,
        size: str,
        success: bool,
        minutes: float,
        est_cost: float = 0.0,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO engine_stats (engine, size, attempts, successes, minutes, est_cost)
                VALUES (?, ?, 1, ?, ?, ?)
                ON CONFLICT(engine, size) DO UPDATE SET
                    attempts = attempts + 1,
                    successes = successes + excluded.successes,
                    minutes = minutes + excluded.minutes,
                    est_cost = est_cost + excluded.est_cost
                """,
                (engine, size, 1 if success else 0, minutes, est_cost),
            )

    def get_engine_stats(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM engine_stats ORDER BY engine, size").fetchall()
        return [dict(r) for r in rows]

    def append_event(
        self,
        *,
        level: str,
        kind: str,
        plain_text: str,
        phase_id: str | None = None,
        raw_path: str | None = None,
        ts: str | None = None,
    ) -> int:
        """Append an immutable SHA-256 hash-chained event row and return its ID."""
        timestamp = ts or _utc_now()
        with self._conn:
            last = self._conn.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
            prev_hash = str(last["hash"]) if last is not None else GENESIS_HASH
            digest = _compute_event_hash(prev_hash, timestamp, level, phase_id, kind, plain_text, raw_path)
            cur = self._conn.execute(
                """
                INSERT INTO events (ts, level, phase_id, kind, plain_text, raw_path, prev_hash, hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (timestamp, level, phase_id, kind, plain_text, raw_path, prev_hash, digest),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM events ORDER BY id ASC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def latest_event_ts(self, kind: str, phase_id: str) -> str | None:
        """When the newest event of this kind was recorded for the phase, or None."""
        row = self._conn.execute(
            "SELECT ts FROM events WHERE kind = ? AND phase_id = ? ORDER BY id DESC LIMIT 1", (kind, phase_id)
        ).fetchone()
        return str(row["ts"]) if row else None

    def verify_event_chain(self) -> bool:
        """Verify that every event hash matches the previous event in sequence."""
        rows = self._conn.execute("SELECT * FROM events ORDER BY id ASC").fetchall()
        expected_prev = GENESIS_HASH
        for row in rows:
            if row["prev_hash"] != expected_prev:
                return False
            expected_hash = _compute_event_hash(
                row["prev_hash"],
                row["ts"],
                row["level"],
                row["phase_id"],
                row["kind"],
                row["plain_text"],
                row["raw_path"],
            )
            if row["hash"] != expected_hash:
                return False
            expected_prev = row["hash"]
        return True

    def upsert_token_tool_state(
        self,
        tool: str,
        *,
        enabled: bool | None = None,
        installed_version: str | None = None,
        sha256_verified: bool | None = None,
        isolation_passed: bool | None = None,
        isolation_method: str | None = None,
        auto_disabled: bool | None = None,
        warning: str | None = None,
    ) -> dict[str, Any]:
        existing = self.get_token_tool_state(tool) or {
            "tool": tool,
            "enabled": 0,
            "installed_version": "",
            "sha256_verified": 0,
            "isolation_passed": 0,
            "isolation_method": "",
            "auto_disabled": 0,
            "warning": "",
        }
        now = _utc_now()
        next_enabled = int(enabled) if enabled is not None else int(existing["enabled"])
        next_ver = installed_version if installed_version is not None else str(existing["installed_version"])
        next_sha = int(sha256_verified) if sha256_verified is not None else int(existing["sha256_verified"])
        next_iso = int(isolation_passed) if isolation_passed is not None else int(existing["isolation_passed"])
        next_iso_m = isolation_method if isolation_method is not None else str(existing["isolation_method"])
        next_auto = int(auto_disabled) if auto_disabled is not None else int(existing["auto_disabled"])
        next_warn = warning if warning is not None else str(existing["warning"])
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO token_tool_states (
                    tool, enabled, installed_version, sha256_verified,
                    isolation_passed, isolation_method, auto_disabled, warning, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tool) DO UPDATE SET
                    enabled = excluded.enabled,
                    installed_version = excluded.installed_version,
                    sha256_verified = excluded.sha256_verified,
                    isolation_passed = excluded.isolation_passed,
                    isolation_method = excluded.isolation_method,
                    auto_disabled = excluded.auto_disabled,
                    warning = excluded.warning,
                    updated_at = excluded.updated_at
                """,
                (tool, next_enabled, next_ver, next_sha, next_iso, next_iso_m, next_auto, next_warn, now),
            )
        row = self._conn.execute("SELECT * FROM token_tool_states WHERE tool = ?", (tool,)).fetchone()
        return dict(row)

    def get_token_tool_state(self, tool: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM token_tool_states WHERE tool = ?", (tool,)).fetchone()
        return dict(row) if row is not None else None

    def list_token_tool_states(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM token_tool_states ORDER BY tool ASC").fetchall()
        return [dict(r) for r in rows]

    def record_token_ab_run(
        self,
        *,
        tool: str,
        enabled: bool,
        phase_kind: str = "default",
        engine: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        turns: int = 1,
        retry_turns: int = 0,
        success: bool = True,
        created_at: str | None = None,
    ) -> int:
        ts = created_at or _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO token_ab_runs (
                    tool, enabled, phase_kind, engine, tokens_in, tokens_out,
                    turns, retry_turns, success, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tool,
                    1 if enabled else 0,
                    phase_kind,
                    engine,
                    int(tokens_in),
                    int(tokens_out),
                    int(turns),
                    int(retry_turns),
                    1 if success else 0,
                    ts,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_token_ab_runs(
        self,
        *,
        tool: str | None = None,
        phase_kind: str | None = None,
        since_iso: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tool:
            clauses.append("tool = ?")
            params.append(tool)
        if phase_kind:
            clauses.append("phase_kind = ?")
            params.append(phase_kind)
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(since_iso)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM token_ab_runs {where} ORDER BY id ASC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Phase 8b: Tasks, frozen requirement contracts, and evidence helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_contract_canonical(
        *,
        task_id: str,
        version: int,
        phase_id: str,
        title: str,
        risk_class: str,
        risk_factors: dict[str, Any],
        acceptance_criteria: list[dict[str, Any]],
        allowed_globs: list[str],
        forbidden_globs: list[str],
        budget: dict[str, Any],
        owner_approval_required: bool,
        frozen_at: str,
    ) -> tuple[str, str]:
        """Return ``(canonical_json, contract_sha256)`` with digest excluded from canonical JSON."""
        payload = {
            "task_id": task_id,
            "version": int(version),
            "phase_id": phase_id,
            "title": title,
            "risk_class": risk_class,
            "risk_factors": dict(risk_factors),
            "acceptance_criteria": list(acceptance_criteria),
            "allowed_globs": list(allowed_globs),
            "forbidden_globs": list(forbidden_globs),
            "budget": dict(budget),
            "owner_approval_required": bool(owner_approval_required),
            "frozen_at": frozen_at,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return canonical, digest

    def create_task_with_contract(
        self,
        *,
        task_id: str,
        phase_id: str,
        plan_id: str,
        title: str,
        branch: str,
        risk_class: str = "business_logic",
        risk_factors: dict[str, Any] | None = None,
        acceptance_criteria: list[dict[str, Any]] | None = None,
        allowed_globs: list[str] | None = None,
        forbidden_globs: list[str] | None = None,
        budget: dict[str, Any] | None = None,
        owner_approval_required: bool = False,
        expected_base_sha: str | None = None,
        require_codex_review: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Atomically create a pipeline task and its frozen v1 requirement contract."""
        now = _utc_now()
        contract_id = f"{task_id}-v1"
        rf = dict(risk_factors or {"impact": 2, "data_sensitivity": 1, "reversibility": 4, "test_coverage": 3, "uncertainty": 2})
        ac = list(acceptance_criteria or [])
        ag = list(allowed_globs or [])
        fg = list(forbidden_globs) if forbidden_globs is not None else [
            ".circleci/**",
            ".github/**",
            "scripts/check_*",
            "design/tokens.json",
            "docs/DESIGN_SYSTEM.md",
        ]
        bd = dict(budget or {
            "max_tokens": 120000,
            "max_usd_est": 0.0,
            "max_attempts": 4,
            "max_ci_fix_rounds": 10,
            "max_wall_minutes": 90,
        })
        bd.setdefault("max_review_fix_rounds", DEFAULT_REVIEW_FIX_ROUNDS)
        owner_req = bool(owner_approval_required or risk_class in ("governance", "high_risk"))
        canonical, digest = self._build_contract_canonical(
            task_id=task_id,
            version=1,
            phase_id=phase_id,
            title=title,
            risk_class=risk_class,
            risk_factors=rf,
            acceptance_criteria=ac,
            allowed_globs=ag,
            forbidden_globs=fg,
            budget=bd,
            owner_approval_required=owner_req,
            frozen_at=now,
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO tasks (
                    id, phase_id, plan_id, title, branch, risk_class, status,
                    contract_id, contract_sha256, expected_base_sha, require_codex_review,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    phase_id,
                    plan_id,
                    title,
                    branch,
                    risk_class,
                    contract_id,
                    digest,
                    expected_base_sha,
                    1 if require_codex_review else 0,
                    now,
                    now,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO task_contracts (
                    id, task_id, version, risk_class, risk_factors_json,
                    acceptance_criteria_json, allowed_globs_json, forbidden_globs_json,
                    budget_json, owner_approval_required, canonical_json,
                    contract_sha256, frozen_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    contract_id,
                    task_id,
                    risk_class,
                    json.dumps(rf, sort_keys=True),
                    json.dumps(ac),
                    json.dumps(ag),
                    json.dumps(fg),
                    json.dumps(bd, sort_keys=True),
                    1 if owner_req else 0,
                    canonical,
                    digest,
                    now,
                ),
            )
        task = self.get_task(task_id)
        contract = self.get_task_contract(contract_id)
        assert task is not None and contract is not None
        return task, contract

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row is not None else None

    def get_task_by_branch(self, branch: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE branch = ?", (branch,)).fetchone()
            return dict(row) if row is not None else None

    def list_tasks_for_phase(self, phase_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM tasks WHERE phase_id = ? ORDER BY created_at ASC",
            (phase_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_task_project_id(self, task_id: str) -> str | None:
        """Return the owning ``project_id`` for ``task_id`` via its plan, or None if not found."""
        row = self._conn.execute(
            """
            SELECT pl.project_id FROM tasks t
            INNER JOIN plans pl ON t.plan_id = pl.id
            WHERE t.id = ?
            """,
            (task_id,),
        ).fetchone()
        return str(row["project_id"]) if row is not None and row["project_id"] is not None else None

    def list_tasks(
        self,
        *,
        status: str | None = None,
        plan_id: str | None = None,
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("t.status = ?")
            params.append(status)
        if plan_id is not None:
            clauses.append("t.plan_id = ?")
            params.append(plan_id)
        if project_id is not None:
            clauses.append("pl.project_id = ?")
            params.append(project_id)
            where = f"WHERE {' AND '.join(clauses)}"
            rows = self._conn.execute(
                f"""
                SELECT t.* FROM tasks t
                INNER JOIN plans pl ON t.plan_id = pl.id
                {where}
                ORDER BY t.created_at ASC
                """,
                params,
            ).fetchall()
        else:
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT t.* FROM tasks t {where} ORDER BY t.created_at ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def list_task_transitions(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_transitions WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_remote_operation(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM remote_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_remote_operations(
        self,
        *,
        task_id: str | None = None,
        op_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if op_kind is not None:
            clauses.append("op_kind = ?")
            params.append(op_kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM remote_operations {where} ORDER BY id ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_task_contract(self, contract_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM task_contracts WHERE id = ?", (contract_id,)).fetchone()
            return dict(row) if row is not None else None

    def get_latest_task_contract(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_contracts WHERE task_id = ? ORDER BY version DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def revise_task_contract(
        self,
        *,
        task_id: str,
        risk_class: str | None = None,
        risk_factors: dict[str, Any] | None = None,
        acceptance_criteria: list[dict[str, Any]] | None = None,
        allowed_globs: list[str] | None = None,
        forbidden_globs: list[str] | None = None,
        budget: dict[str, Any] | None = None,
        owner_approval_required: bool | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Append ``version + 1`` to ``task_contracts`` and invalidate prior evidence, review, and approvals.

        Implements AGENT_PIPELINE §3.1 contract revision immutability and invalidation rules.
        """
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        latest = self.get_latest_task_contract(task_id)
        if latest is None:
            raise KeyError(f"No existing contract for task_id: {task_id}")

        next_version = int(latest["version"]) + 1
        now = _utc_now()
        contract_id = f"{task_id}-v{next_version}"
        next_risk = risk_class if risk_class is not None else str(latest["risk_class"])
        next_rf = dict(risk_factors) if risk_factors is not None else json.loads(str(latest["risk_factors_json"]))
        next_ac = list(acceptance_criteria) if acceptance_criteria is not None else json.loads(str(latest["acceptance_criteria_json"]))
        next_ag = list(allowed_globs) if allowed_globs is not None else json.loads(str(latest["allowed_globs_json"]))
        next_fg = list(forbidden_globs) if forbidden_globs is not None else json.loads(str(latest["forbidden_globs_json"]))
        next_bd = dict(budget) if budget is not None else json.loads(str(latest["budget_json"]))
        next_owner_req = (
            bool(owner_approval_required)
            if owner_approval_required is not None
            else bool(latest["owner_approval_required"])
        ) or (next_risk in ("governance", "high_risk"))

        canonical, digest = self._build_contract_canonical(
            task_id=task_id,
            version=next_version,
            phase_id=str(task["phase_id"]),
            title=str(task["title"]),
            risk_class=next_risk,
            risk_factors=next_rf,
            acceptance_criteria=next_ac,
            allowed_globs=next_ag,
            forbidden_globs=next_fg,
            budget=next_bd,
            owner_approval_required=next_owner_req,
            frozen_at=now,
        )

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO task_contracts (
                    id, task_id, version, risk_class, risk_factors_json,
                    acceptance_criteria_json, allowed_globs_json, forbidden_globs_json,
                    budget_json, owner_approval_required, canonical_json,
                    contract_sha256, frozen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    contract_id,
                    task_id,
                    next_version,
                    next_risk,
                    json.dumps(next_rf, sort_keys=True),
                    json.dumps(next_ac),
                    json.dumps(next_ag),
                    json.dumps(next_fg),
                    json.dumps(next_bd, sort_keys=True),
                    1 if next_owner_req else 0,
                    canonical,
                    digest,
                    now,
                ),
            )
            # Invalidate all prior evidence records for this task
            self._conn.execute(
                """
                UPDATE evidence_records
                SET verified = 0, rejection_reason = 'contract_revised'
                WHERE task_id = ?
                """,
                (task_id,),
            )
            # Point task to the new contract version and clear prior review/approval/waiver state
            self._conn.execute(
                """
                UPDATE tasks
                SET contract_id = ?,
                    contract_sha256 = ?,
                    risk_class = ?,
                    review_sha = NULL,
                    approved_sha = NULL,
                    owner_approved_by = NULL,
                    owner_approved_sha = NULL,
                    owner_approved_at = NULL,
                    assertion_waiver_sha = NULL,
                    assertion_waiver_reason = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (contract_id, digest, next_risk, now, task_id),
            )
        updated_task = self.get_task(task_id)
        new_contract = self.get_task_contract(contract_id)
        assert updated_task is not None and new_contract is not None
        return updated_task, new_contract

    def retitle_task(self, task_id: str, title: str) -> None:
        """Keep the durable task title in step with an edited phase title (the contract is revised separately)."""
        with self._conn:
            self._conn.execute(
                "UPDATE tasks SET title = ?, updated_at = ? WHERE id = ?", (title, _utc_now(), task_id)
            )

    def record_task_contributing_provider(self, task_id: str, provider: str) -> dict[str, Any]:
        """Idempotently add a contributing provider to ``tasks.contributing_providers_json``."""
        norm = (provider or "").strip().lower()
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        if not norm:
            return task
        current = json.loads(str(task.get("contributing_providers_json") or "[]"))
        if norm not in current:
            current.append(norm)
            with self._conn:
                self._conn.execute(
                    "UPDATE tasks SET contributing_providers_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(current), _utc_now(), task_id),
                )
        updated = self.get_task(task_id)
        assert updated is not None
        return updated

    def record_task_owner_approval(self, task_id: str, approved_by: str, head_sha: str) -> dict[str, Any]:
        """Record explicit owner approval bound to an exact ``head_sha``."""
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE tasks
                SET owner_approved_by = ?,
                    owner_approved_sha = ?,
                    owner_approved_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (approved_by, head_sha, now, now, task_id),
            )
        updated = self.get_task(task_id)
        if updated is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        return updated

    def record_task_assertion_waiver(self, task_id: str, head_sha: str, reason: str) -> dict[str, Any]:
        """Record an explicit owner waiver for legitimate test refactors in a governance PR."""
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE tasks
                SET assertion_waiver_sha = ?,
                    assertion_waiver_reason = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (head_sha, reason.strip(), now, task_id),
            )
        updated = self.get_task(task_id)
        if updated is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        return updated

    def record_combined_governance_approval(self, task_id: str, head_sha: str, reason: str) -> dict[str, Any]:
        """Record an explicit owner approval for a combined feature+test PR on exact head_sha."""
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                UPDATE tasks
                SET combined_governance_approved_sha = ?,
                    combined_governance_approved_reason = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (head_sha, reason.strip(), now, task_id),
            )
        updated = self.get_task(task_id)
        if updated is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        return updated

    def update_task_fields(
        self,
        task_id: str,
        *,
        lease_token: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Update allowed mutable non-status columns on a task row (status must use TaskOrchestrator.transition)."""
        allowed_cols = {
            "blocked_from_status",
            "risk_class",
            "require_codex_review",
            "combined_governance_approved_sha",
            "combined_governance_approved_reason",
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
            "attempt_count",
            "ci_fix_rounds",
            "review_fix_rounds",
            "block_reason",
            "block_detail",
            "next_step",
            "failure_reason",
            "finished_at",
        }
        updates: list[str] = ["updated_at = ?"]
        values: list[Any] = [_utc_now()]
        for key, val in fields.items():
            if key not in allowed_cols:
                raise ValueError(f"Disallowed task column update: {key}")
            updates.append(f"{key} = ?")
            values.append(val)
        with self._lock:
            with self._conn:
                if lease_token is not None:
                    if not lease_token:
                        raise LeaseConflictError(f"Missing lease_token for task {task_id}.")
                    cur = self._conn.execute(
                        f"UPDATE tasks SET {', '.join(updates)} WHERE id = ? AND lease_token = ?",
                        values + [task_id, lease_token],
                    )
                    if cur.rowcount == 0:
                        if self.get_task(task_id) is None:
                            raise KeyError(f"Unknown task_id: {task_id}")
                        raise LeaseConflictError(f"Stale or missing lease_token for task {task_id}.")
                else:
                    self._conn.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?", values + [task_id])
            updated = self.get_task(task_id)
        if updated is None:
            raise KeyError(f"Unknown task_id: {task_id}")
        return updated

    def increment_task_counter(self, task_id: str, field: str, delta: int = 1) -> int:
        """Atomically increment one of the durable task attempt/fix counters."""
        allowed_counters = {"attempt_count", "ci_fix_rounds", "review_fix_rounds"}
        if field not in allowed_counters:
            raise ValueError(f"Disallowed task counter field: {field}")
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                f"UPDATE tasks SET {field} = COALESCE({field}, 0) + ?, updated_at = ? WHERE id = ?",
                (int(delta), now, task_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown task_id: {task_id}")
            row = self._conn.execute(f"SELECT {field} FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def get_review_fix_extra_rounds(self, task_id: str) -> int:
        """Return extra review-fix rounds granted for a task without altering its frozen contract."""
        raw = self.get_setting(f"task:{task_id}:review_fix_extra_rounds")
        if raw is None:
            return 0
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 0

    def increment_review_fix_extra_rounds(self, task_id: str, delta: int) -> int:
        """Atomically add extra review-fix rounds for a task."""
        with self._lock:
            updated = max(0, self.get_review_fix_extra_rounds(task_id) + int(delta))
            self.set_setting(f"task:{task_id}:review_fix_extra_rounds", str(updated))
            return updated

    def reset_review_fix_extra_rounds(self, task_id: str) -> None:
        """Clear extra review-fix rounds when a fresh attempt resets task counters."""
        with self._conn:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (f"task:{task_id}:review_fix_extra_rounds",))

    def record_evidence(
        self,
        *,
        task_id: str,
        contract_sha256: str,
        commit_sha: str,
        kind: str,
        source: str,
        build_id: str = "",
        duration_seconds: float = 0.0,
        artifact_paths: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        verified: bool = True,
        rejection_reason: str = "",
    ) -> int:
        now = _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO evidence_records (
                    task_id, contract_sha256, commit_sha, kind, source, build_id,
                    duration_seconds, artifact_paths_json, metadata_json,
                    verified, rejection_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    contract_sha256,
                    commit_sha,
                    kind,
                    source,
                    build_id,
                    float(duration_seconds),
                    json.dumps(list(artifact_paths or [])),
                    json.dumps(dict(metadata or {})),
                    1 if verified else 0,
                    rejection_reason,
                    now,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_evidence_for_task(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM evidence_records WHERE task_id = ? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_ci_observation(
        self,
        *,
        task_id: str,
        repo: str,
        head_sha: str,
        job: str = "",
        status: str,
        observed_sha: str = "",
        provider: str = "",
        details_url: str = "",
        build_id: str = "",
        note: str = "",
    ) -> None:
        """Keep the latest observation for this task, head commit and job. Never counts toward a merge gate."""
        with self._conn:
            if job:
                # A real job reading supersedes an earlier whole-watch note (unavailable) for this head.
                self._conn.execute(
                    "DELETE FROM ci_observations WHERE task_id = ? AND head_sha = ? AND job = '' AND status = 'unavailable'",
                    (task_id, head_sha),
                )
            self._conn.execute(
                """
                INSERT INTO ci_observations (
                    task_id, repo, head_sha, observed_sha, provider, job, status,
                    details_url, build_id, note, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (task_id, head_sha, job) DO UPDATE SET
                    repo = excluded.repo, observed_sha = excluded.observed_sha, provider = excluded.provider,
                    status = excluded.status, details_url = excluded.details_url, build_id = excluded.build_id,
                    note = excluded.note, observed_at = excluded.observed_at
                """,
                (task_id, repo, head_sha, observed_sha, provider, job, status, details_url, build_id, note, _utc_now()),
            )

    def list_ci_observations(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM ci_observations WHERE task_id = ? ORDER BY id ASC", (task_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def list_evidence_records(
        self,
        task_id: str,
        *,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        if commit_sha is not None:
            rows = self._conn.execute(
                "SELECT * FROM evidence_records WHERE task_id = ? AND commit_sha = ? ORDER BY id ASC",
                (task_id, commit_sha),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM evidence_records WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Release verification & rollback registry (Amendment H / Phase 8e)
    # ------------------------------------------------------------------

    def record_release_verification(
        self,
        *,
        tag: str,
        repo: str,
        merge_sha: str,
        artifact_sha256: str,
        smoke_command: str,
        smoke_status: str,
        task_id: str | None = None,
        previous_good_tag: str | None = None,
        smoke_detail: str = "",
        verified_at: str | None = None,
        rolled_back_at: str | None = None,
    ) -> dict[str, Any]:
        """Insert or update a ``release_verifications`` row keyed by ``(repo, tag)``."""
        norm_repo = str(repo or "").strip()
        norm_tag = str(tag or "").strip()
        if not norm_repo or not norm_tag:
            raise ValueError("Both repo and tag are required for release_verifications.")
        existing = self.get_release_verification(norm_repo, norm_tag)
        if existing is not None and str(existing.get("smoke_status") or "") == "rolled_back":
            raise ValueError(
                f"Release verification for {norm_repo}@{norm_tag} is already rolled_back and cannot be overwritten."
            )
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO release_verifications (
                    repo, tag, task_id, merge_sha, previous_good_tag,
                    artifact_sha256, smoke_command, smoke_status, smoke_detail,
                    verified_at, rolled_back_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, tag) DO UPDATE SET
                    task_id = COALESCE(excluded.task_id, release_verifications.task_id),
                    merge_sha = excluded.merge_sha,
                    previous_good_tag = COALESCE(excluded.previous_good_tag, release_verifications.previous_good_tag),
                    artifact_sha256 = excluded.artifact_sha256,
                    smoke_command = excluded.smoke_command,
                    smoke_status = excluded.smoke_status,
                    smoke_detail = excluded.smoke_detail,
                    verified_at = COALESCE(excluded.verified_at, release_verifications.verified_at),
                    rolled_back_at = COALESCE(excluded.rolled_back_at, release_verifications.rolled_back_at)
                """,
                (
                    norm_repo,
                    norm_tag,
                    task_id,
                    merge_sha,
                    previous_good_tag,
                    artifact_sha256,
                    smoke_command,
                    smoke_status,
                    smoke_detail,
                    verified_at,
                    rolled_back_at,
                ),
            )
        row = self.get_release_verification(norm_repo, norm_tag)
        assert row is not None
        return row

    def get_release_verification(self, repo: str, tag: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM release_verifications WHERE repo = ? AND tag = ?",
            (repo, tag),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_latest_good_release(self, repo: str, *, exclude_tag: str | None = None) -> dict[str, Any] | None:
        """Return the most recently verified ``passed`` release for ``repo``."""
        if exclude_tag:
            row = self._conn.execute(
                """
                SELECT * FROM release_verifications
                WHERE repo = ? AND smoke_status = 'passed' AND tag != ?
                ORDER BY COALESCE(verified_at, '') DESC, rowid DESC
                LIMIT 1
                """,
                (repo, exclude_tag),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM release_verifications
                WHERE repo = ? AND smoke_status = 'passed'
                ORDER BY COALESCE(verified_at, '') DESC, rowid DESC
                LIMIT 1
                """,
                (repo,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_release_verifications(
        self,
        *,
        repo: str | None = None,
        project_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        effective_repo = (repo or "").strip() if repo is not None else None
        if project_id is not None:
            proj = self.get_project(project_id)
            proj_repo = str(proj.get("repo") or "").strip() if proj else ""
            if not proj_repo:
                return []
            if effective_repo is not None and effective_repo != proj_repo:
                return []
            effective_repo = proj_repo
        if effective_repo is not None:
            if not effective_repo:
                return []
            rows = self._conn.execute(
                "SELECT * FROM release_verifications WHERE repo = ? ORDER BY rowid DESC LIMIT ?",
                (effective_repo, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM release_verifications ORDER BY rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_release_verification(self, repo: str, tag: str, **fields: Any) -> dict[str, Any]:
        allowed_cols = {
            "smoke_status",
            "smoke_detail",
            "verified_at",
            "rolled_back_at",
            "previous_good_tag",
        }
        updates: list[str] = []
        values: list[Any] = []
        for k, v in fields.items():
            if k not in allowed_cols:
                raise ValueError(f"Disallowed release_verifications column update: {k}")
            updates.append(f"{k} = ?")
            values.append(v)
        if not updates:
            row = self.get_release_verification(repo, tag)
            if row is None:
                raise KeyError(f"Unknown release tag '{tag}' for repository '{repo}'")
            return row
        values.extend([repo, tag])
        with self._conn:
            self._conn.execute(
                f"UPDATE release_verifications SET {', '.join(updates)} WHERE repo = ? AND tag = ?",
                values,
            )
        updated = self.get_release_verification(repo, tag)
        if updated is None:
            raise KeyError(f"Unknown release tag '{tag}' for repository '{repo}'")
        return updated

    # ------------------------------------------------------------------
    # Phase 8f: Task attempts, pipeline economics ledger & model scores
    # ------------------------------------------------------------------

    def record_task_attempt(
        self,
        *,
        task_id: str,
        stage: str,
        role: str,
        engine_id: str,
        provider: str,
        model: str = "",
        input_ref: str = "",
        output_ref: str = "",
        decision_reason: str = "",
        head_sha_before: str | None = None,
        head_sha_after: str | None = None,
        rc: int | None = None,
        outcome: str = "ok",
        wall_seconds: float = 0.0,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> int:
        now = _utc_now()
        start = started_at or now
        fin = finished_at or now
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO task_attempts (
                    task_id, stage, role, engine_id, provider, model,
                    input_ref, output_ref, decision_reason,
                    head_sha_before, head_sha_after, rc, outcome,
                    wall_seconds, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    stage,
                    role,
                    engine_id,
                    provider,
                    model,
                    input_ref,
                    output_ref,
                    decision_reason,
                    head_sha_before,
                    head_sha_after,
                    rc,
                    outcome,
                    float(wall_seconds),
                    start,
                    fin,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_task_attempts(
        self,
        *,
        task_id: str | None = None,
        stage: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if stage is not None:
            clauses.append("stage = ?")
            params.append(stage)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM task_attempts {where} ORDER BY id ASC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def record_pipeline_ledger(
        self,
        *,
        task_id: str,
        role: str,
        engine_id: str,
        provider: str,
        model: str,
        risk_class: str,
        outcome: str,
        attempt_id: int | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        est_token_cost_usd: float = 0.0,
        ci_minutes: float = 0.0,
        artifact_mb: float = 0.0,
        wall_seconds: float = 0.0,
        is_estimate: bool = True,
        created_at: str | None = None,
    ) -> int:
        ts = created_at or _utc_now()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO pipeline_ledger (
                    task_id, attempt_id, role, engine_id, provider, model, risk_class,
                    tokens_in, tokens_out, est_token_cost_usd, ci_minutes, artifact_mb,
                    wall_seconds, outcome, is_estimate, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    attempt_id,
                    role,
                    engine_id,
                    provider,
                    model,
                    risk_class,
                    int(tokens_in),
                    int(tokens_out),
                    float(est_token_cost_usd),
                    float(ci_minutes),
                    float(artifact_mb),
                    float(wall_seconds),
                    outcome,
                    1 if is_estimate else 0,
                    ts,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_pipeline_ledger(
        self,
        *,
        task_id: str | None = None,
        engine_id: str | None = None,
        model: str | None = None,
        role: str | None = None,
        risk_class: str | None = None,
        since_iso: str | None = None,
        project_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("plg.task_id = ?")
            params.append(task_id)
        if engine_id is not None:
            clauses.append("plg.engine_id = ?")
            params.append(engine_id)
        if model is not None:
            clauses.append("plg.model = ?")
            params.append(model)
        if role is not None:
            clauses.append("plg.role = ?")
            params.append(role)
        if risk_class is not None:
            clauses.append("plg.risk_class = ?")
            params.append(risk_class)
        if since_iso is not None:
            clauses.append("plg.created_at >= ?")
            params.append(since_iso)
        if project_id is not None:
            clauses.append("p.project_id = ?")
            params.append(project_id)
            where = f"WHERE {' AND '.join(clauses)}"
            params.append(limit)
            rows = self._conn.execute(
                f"""
                SELECT plg.* FROM pipeline_ledger plg
                INNER JOIN tasks t ON plg.task_id = t.id
                INNER JOIN plans p ON t.plan_id = p.id
                {where}
                ORDER BY plg.id ASC LIMIT ?
                """,
                params,
            ).fetchall()
        else:
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            rows = self._conn.execute(
                f"SELECT plg.* FROM pipeline_ledger plg {where} ORDER BY plg.id ASC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_model_score(
        self,
        *,
        engine_id: str,
        model: str,
        role: str,
        risk_class: str,
        sample_tasks: int,
        accepted_tasks: int,
        total_attempts: int,
        regression_count: int,
        avg_retries: float,
        avg_turnaround_min: float,
        total_cost_usd_est: float,
        cost_per_accepted_usd_est: float,
        benchmark_graduated: bool,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        now = updated_at or _utc_now()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO model_scores (
                    engine_id, model, role, risk_class,
                    sample_tasks, accepted_tasks, total_attempts, regression_count,
                    avg_retries, avg_turnaround_min, total_cost_usd_est,
                    cost_per_accepted_usd_est, benchmark_graduated, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(engine_id, model, role, risk_class) DO UPDATE SET
                    sample_tasks = excluded.sample_tasks,
                    accepted_tasks = excluded.accepted_tasks,
                    total_attempts = excluded.total_attempts,
                    regression_count = excluded.regression_count,
                    avg_retries = excluded.avg_retries,
                    avg_turnaround_min = excluded.avg_turnaround_min,
                    total_cost_usd_est = excluded.total_cost_usd_est,
                    cost_per_accepted_usd_est = excluded.cost_per_accepted_usd_est,
                    benchmark_graduated = excluded.benchmark_graduated,
                    updated_at = excluded.updated_at
                """,
                (
                    engine_id,
                    model,
                    role,
                    risk_class,
                    int(sample_tasks),
                    int(accepted_tasks),
                    int(total_attempts),
                    int(regression_count),
                    float(avg_retries),
                    float(avg_turnaround_min),
                    float(total_cost_usd_est),
                    float(cost_per_accepted_usd_est),
                    1 if benchmark_graduated else 0,
                    now,
                ),
            )
        row = self.get_model_score(engine_id, model, role, risk_class)
        assert row is not None
        return row

    def get_model_score(
        self,
        engine_id: str,
        model: str,
        role: str,
        risk_class: str,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM model_scores
            WHERE engine_id = ? AND model = ? AND role = ? AND risk_class = ?
            """,
            (engine_id, model, role, risk_class),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_model_scores(
        self,
        *,
        engine_id: str | None = None,
        role: str | None = None,
        risk_class: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if engine_id is not None:
            clauses.append("engine_id = ?")
            params.append(engine_id)
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if risk_class is not None:
            clauses.append("risk_class = ?")
            params.append(risk_class)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM model_scores {where} ORDER BY risk_class ASC, role ASC, cost_per_accepted_usd_est ASC, engine_id ASC",
            params,
        ).fetchall()
        return [dict(r) for r in rows]



