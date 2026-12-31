"""Durable phase state machine with checkpointing, handoff, and recovery (BLUEPRINT 5, 5c, 5d)."""

from __future__ import annotations

from nightshift.engine.ci_rerun import RerunError, job_name_for_project, rerun_ui_contract

import asyncio
import csv
import uuid
import ctypes
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from nightshift.clock import active_time, SleepClock
from nightshift.engine.ci import CiPipelineManager, CiWatchResult
from nightshift.engine.deck import generate_deck_data, write_morning_digest
from nightshift.engine.guardrails import build_guardrail_header
from nightshift.incidents import SafeRecorder
from nightshift.ledger import classify_error, record_run_lesson_occurrences
from nightshift.engine.lesson_prompts import append_lessons
from nightshift.standards import startup_standards
from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import MergeGate, provider_for_engine
from nightshift.engine.pipeline_economics import (
    PipelineEconomics,
    ensure_review_fix_extra_rounds_on_resume,
)
from nightshift.engine.pipeline_evidence import (
    DEFAULT_GATE_JOB_NAMES,
    DEFAULT_MIN_BUILD_DURATION_S,
    DEFAULT_MIN_GATE_DURATION_S,
    DEFAULT_NIGHTSHIFT_REQUIRED_JOBS,
    EvidenceValidationResult,
    _select_observed_job,
    persist_ci_evidence,
    persist_screenshot_evidence,
    resolve_required_ci_jobs,
    validate_ci_evidence,
    validate_screenshot_manifest,
)
from nightshift.engine.pipeline_orchestrator import (
    InvalidTransitionError,
    LeaseConflictError,
    LeaseHeartbeat,
    TaskOrchestrator,
    is_process_alive,
)
from nightshift.engine.router import effective_model, required_review_providers
from nightshift.engine.planner import PhaseDefinition, drop_retired, get_runnable_phases, resolve_base_branch, validate_plan_dag
from nightshift.engine.release import ReleaseManager, SmokeRunnerFn
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.ui_evidence import EvidenceOps, agent_pr_body
from nightshift.engine.vcs import GitGhClient, SubprocessGitGh
from nightshift.engine.verify import assess_diff_risk, check_diff_guards, redact_secrets, verify_deliverable
from nightshift.events import Event, EventBus, timed_activity
from nightshift.optimizer.ab_framework import ABFramework
from nightshift.optimizer.repomix import RepomixAdapter, ensure_worktree_git_excluded
from nightshift.optimizer.tool_manager import ToolManager
from nightshift.quota.ledger import QuotaLedger
from nightshift.quota.usage import parse_cli_usage
from nightshift.runners.base import Runner, RunnerResult, reset_runner_stop, stop_runner_process
from nightshift.runners.template import TemplateRunner
from nightshift.store import Store

logger = logging.getLogger(__name__)

# A phase parked with this never retries by itself: it needs the project's CI jobs set.
NO_REQUIRED_JOBS_REASON = (
    "Setup needed: this project has no required CI jobs set, so its CI could never be checked before merge. "
    "Set them to the job names its own CI runs (for example android-build)."
)

STOP_FLAG_FILENAME = "STOP.flag"
STOP_FLAG_REASON = "stopped by STOP.flag"
STOP_FLAG_NEXT_STEP = "Remove STOP.flag and resume"

# Park reasons and task block reasons that can clear by themselves, so the run tries the phase again later
# (docs/STOP_AUDIT.md M1). Safety stops are deliberately absent.
PARK_RETRY_DELAYS_SECONDS: tuple[float, ...] = (300.0, 900.0, 2700.0)
TRANSIENT_PARK_PREFIXES: tuple[str, ...] = (
    "Pre-flight failed",
    "Worktree creation failed",
    "No open PR found after implementation delivery",
    "Merge failed",
    "No eligible engine available",
    "Hard guard: PR #",
)
TRANSIENT_BLOCK_REASONS: frozenset[str] = frozenset({
    "pr_reconcile_blocked",
    "ci_results_unreadable",
    "evidence_step_failed",
    "evidence_download_failed",
    "evidence_publish_failed",
    "evidence_body_failed",
    "evidence_rerun_failed",
    "look_review_failed",
    "no_look_reviewer",
    "no_independent_reviewer",
    "no_fixer_available",
    "invalid_review_output",
    "base_branch_moved",
})
# Parks that only mean "no independent reviewer is free right now". They are not failures, so they never
# count toward the circuit breaker and never stop other independent phases from running.
REVIEWER_WAIT_BLOCK_REASONS: frozenset[str] = frozenset({
    "no_independent_reviewer",
    "codex_review_required",
    "no_look_reviewer",
})
# Everything that is only a wait: no failure happened and nothing was wasted, so none of these counts toward the
# circuit breaker. Owner approvals and unmerged dependencies are waits for something outside the phase.
WAITING_BLOCK_REASONS: frozenset[str] = REVIEWER_WAIT_BLOCK_REASONS | frozenset({
    "awaiting_owner_approval",
    "awaiting_combined_governance_approval",
    "dependencies_unmerged",
    "stopped_while_ci_running",
})
# CI job states that mean "not finished yet" (the evidence check waits for these instead of parking).
CI_PENDING_STATES: frozenset[str] = frozenset({"running", "queued", "pending", "in_progress", "not_run"})
# CI job states that already decide the outcome: waiting for the siblings of these would be pointless.
CI_FAILED_STATES: frozenset[str] = frozenset({"failed", "canceled", "cancelled", "error", "failing"})
# Retries that first bring the branch up to date with main (docs/STOP_AUDIT.md M4).
REFRESH_FROM_MAIN_BLOCK_REASONS: frozenset[str] = frozenset({"base_branch_moved"})

WORKTREE_ROOT = Path(os.environ.get("TEMP", os.environ.get("TMP", "/tmp"))) / "nightshift-worktrees"


def set_keep_awake(enable: bool) -> bool:
    """Keep the PC awake via SetThreadExecutionState on Windows (BLUEPRINT 5d)."""
    if sys.platform != "win32":
        return False
    try:
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return True
    except Exception as e:
        logger.warning("Could not set Windows keep-awake state: %e", e)
        return False


@dataclass
class ProjectConfig:
    id: str
    name: str
    repo: str
    local_path: Path
    build_rules: str = ""
    ui_contract: str = ""
    release_workflow: str = "Android build"
    artifact_glob: str = "*.apk"
    artifact_prefix: str = ""
    tag_prefix: str = "v1.0.0-preview."
    output_dir: Path = field(default_factory=lambda: Path("dist"))
    critical_paths: list[str] = field(default_factory=list)
    required_ci_jobs: list[str] = field(default_factory=lambda: list(DEFAULT_NIGHTSHIFT_REQUIRED_JOBS))
    required_artifacts_by_job: dict[str, list[str]] = field(default_factory=dict)
    min_gate_duration_seconds: float = DEFAULT_MIN_GATE_DURATION_S
    min_build_duration_seconds: float = DEFAULT_MIN_BUILD_DURATION_S
    # Extra quick check jobs (lint/contract) for this project that get the gate minimum duration.
    gate_ci_jobs: list[str] = field(default_factory=list)
    screenshot_manifest_path: str = ""
    screenshot_job_name: str = ""
    smoke_command: str = ""
    smoke_timeout_seconds: int = 120

    def gate_job_names(self) -> frozenset[str]:
        """Job names that use the gate minimum duration: the built-in gate jobs plus this project's own."""
        return DEFAULT_GATE_JOB_NAMES | frozenset(self.gate_ci_jobs)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProjectConfig:
        raw_cp = data.get("critical_paths") or data.get("critical_paths_json") or []
        if isinstance(raw_cp, str):
            try:
                cp = json.loads(raw_cp)
            except Exception:
                cp = []
        else:
            cp = list(raw_cp)

        raw_req_jobs = data.get("required_ci_jobs")
        if raw_req_jobs is None:
            raw_req_jobs = data.get("required_ci_jobs_json")
        req_jobs, _req_source = resolve_required_ci_jobs(raw_req_jobs, str(data.get("repo") or ""))

        raw_req_arts = data.get("required_artifacts_by_job")
        if raw_req_arts is None:
            raw_req_arts = data.get("required_artifacts_by_job_json")
        if isinstance(raw_req_arts, str):
            try:
                parsed_arts = json.loads(raw_req_arts)
                req_arts = (
                    {str(k): [str(v) for v in vals] for k, vals in parsed_arts.items() if isinstance(vals, list)}
                    if isinstance(parsed_arts, dict)
                    else {}
                )
            except Exception:
                req_arts = {}
        elif isinstance(raw_req_arts, dict):
            req_arts = {str(k): [str(v) for v in vals] for k, vals in raw_req_arts.items() if isinstance(vals, list)}
        else:
            req_arts = {}

        raw_min_gate = data.get("min_gate_duration_seconds")
        min_gate = float(raw_min_gate) if raw_min_gate is not None else DEFAULT_MIN_GATE_DURATION_S
        raw_min_build = data.get("min_build_duration_seconds")
        min_build = float(raw_min_build) if raw_min_build is not None else DEFAULT_MIN_BUILD_DURATION_S

        raw_gate_jobs = data.get("gate_ci_jobs")
        if raw_gate_jobs is None:
            raw_gate_jobs = data.get("gate_ci_jobs_json")
        if isinstance(raw_gate_jobs, str):
            try:
                raw_gate_jobs = json.loads(raw_gate_jobs) if raw_gate_jobs.strip() else []
            except Exception:
                raw_gate_jobs = []
        gate_jobs = [str(j) for j in raw_gate_jobs if str(j).strip()] if isinstance(raw_gate_jobs, list) else []

        out = data.get("output_dir") or data.get("output_folder") or "dist"
        return cls(
            id=str(data["id"]),
            name=str(data.get("name", data["id"])),
            repo=str(data["repo"]),
            local_path=Path(data["local_path"]),
            build_rules=str(data.get("build_rules", "")),
            ui_contract=str(data.get("ui_contract", "")),
            release_workflow=str(data.get("release_workflow", "Android build")),
            artifact_glob=str(data.get("artifact_glob", "*.apk")),
            artifact_prefix=str(data.get("artifact_prefix", "")),
            tag_prefix=str(data.get("tag_prefix", "v1.0.0-preview.")),
            output_dir=Path(out),
            critical_paths=cp,
            required_ci_jobs=req_jobs,
            required_artifacts_by_job=req_arts,
            min_gate_duration_seconds=min_gate,
            min_build_duration_seconds=min_build,
            gate_ci_jobs=gate_jobs,
            screenshot_manifest_path=str(data.get("screenshot_manifest_path") or ""),
            screenshot_job_name=str(data.get("screenshot_job_name") or ""),
            smoke_command=str(data.get("smoke_command") or ""),
            smoke_timeout_seconds=int(data.get("smoke_timeout_seconds") or 120),
        )


def _pid_is_running(pid: int) -> bool:
    """Return True if a process with exact ``pid`` currently exists."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        check = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if check.returncode != 0:
            return True
        for row in csv.reader(check.stdout.splitlines()):
            if len(row) >= 2 and row[1].strip() == str(pid):
                return True
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SingleInstanceLock:
    """File lock preventing multiple engine instances on the same project (BLUEPRINT 5d)."""

    def __init__(
        self,
        project_id: str,
        lock_dir: Path | None = None,
        stale_empty_seconds: float = 5.0,
    ) -> None:
        self.project_id = project_id
        base_dir = lock_dir or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "NightShift" / "locks")
        base_dir.mkdir(parents=True, exist_ok=True)
        # Project IDs can contain repo separators or other filesystem metacharacters.
        lock_key = hashlib.sha256(project_id.encode("utf-8")).hexdigest()
        self.lock_file = base_dir / f"{lock_key}.lock"
        self._acquired = False
        self._nonce = uuid.uuid4().hex
        self._stale_empty_seconds = float(stale_empty_seconds)

    @staticmethod
    def _parse_lock_content(raw: str) -> tuple[int, str] | None:
        text = raw.strip()
        if not text:
            return None
        pid_part, _, nonce_part = text.partition(":")
        try:
            pid = int(pid_part.strip())
        except ValueError:
            return None
        return pid, nonce_part.strip()

    def _read_lock_owner(self) -> tuple[int, str] | None:
        try:
            raw = self.lock_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        parsed = self._parse_lock_content(raw)
        if parsed is None:
            # Another thread/process may have just created the file via O_EXCL before writing its PID.
            time.sleep(0.02)
            try:
                raw = self.lock_file.read_text(encoding="utf-8")
            except FileNotFoundError:
                return None
            parsed = self._parse_lock_content(raw)
        return parsed

    def acquire(self) -> bool:
        expected_content = f"{os.getpid()}:{self._nonce}\n"
        for _ in range(5):
            try:
                fd = os.open(
                    str(self.lock_file),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
            except FileExistsError:
                owner = self._read_lock_owner()
                if owner is None:
                    try:
                        st = self.lock_file.stat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return False
                    if time.time() - st.st_mtime < self._stale_empty_seconds:
                        return False
                    try:
                        st2 = self.lock_file.stat()
                        current_raw = self.lock_file.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return False
                    if (
                        st2.st_mtime != st.st_mtime
                        or st2.st_size != st.st_size
                        or self._parse_lock_content(current_raw) is not None
                    ):
                        continue
                    try:
                        self.lock_file.unlink()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return False
                    continue
                old_pid, _ = owner
                if _pid_is_running(old_pid):
                    return False
                try:
                    current_raw = self.lock_file.read_text(encoding="utf-8")
                except FileNotFoundError:
                    continue
                current_owner = self._parse_lock_content(current_raw)
                if current_owner is None or current_owner[0] != old_pid:
                    continue
                try:
                    self.lock_file.unlink()
                except FileNotFoundError:
                    continue
                except OSError:
                    return False
                continue
            except OSError:
                return False

            try:
                os.write(fd, expected_content.encode("utf-8"))
            except BaseException:
                os.close(fd)
                try:
                    self.lock_file.unlink()
                except OSError:
                    pass
                return False
            os.close(fd)
            self._acquired = True
            return True
        return False

    def release(self) -> None:
        if not self._acquired:
            return
        expected_content = f"{os.getpid()}:{self._nonce}"
        try:
            current = self.lock_file.read_text(encoding="utf-8").strip()
            if current == expected_content:
                self.lock_file.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        finally:
            self._acquired = False


class EngineStateMachine:
    """Main state machine orchestrating end-to-end overnight runs with full persistence and self-healing."""

    def __init__(
        self,
        store: Store,
        event_bus: EventBus,
        quota_ledger: QuotaLedger,
        vcs: GitGhClient | None = None,
        runners: dict[str, Runner] | None = None,
        login_checker: LoginHealthChecker | None = None,
        network_backoff_seconds: float = 30.0,
        merge_gate: MergeGate | None = None,
        lease_seconds: int = 1800,
        lease_heartbeat_interval: float | None = None,
        smoke_runner: SmokeRunnerFn | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.events = event_bus
        self.quota = quota_ledger
        if data_dir is not None:
            self.data_dir: Path | None = Path(data_dir)
        elif str(store.db_path) != ":memory:":
            self.data_dir = store.db_path.parent
        else:
            self.data_dir = None
        self.vcs = vcs or SubprocessGitGh()
        self._restrict_to_registered_runners = bool(runners)
        self.runners = runners or {}
        self.logins = login_checker or LoginHealthChecker(store=store, quota_ledger=quota_ledger)
        self._network_backoff_seconds = network_backoff_seconds
        self._lease_seconds = lease_seconds
        self._lease_heartbeat_interval = lease_heartbeat_interval
        # Post-merge CircleCI main check polling (injectable for tests).
        self._ci_poll_seconds = 30.0
        self._ci_poll_sleep: Callable[[float], None] = time.sleep
        self._ci_clock: Callable[[], float] = active_time
        # Single mandatory merge-gate chokepoint (AGENT_PIPELINE §1).
        # Conditional auto-merge for eligible classes unlocks when pipeline.conditionalAutoMerge is enabled.
        if merge_gate is not None:
            self.merge_gate = merge_gate
        else:
            auto_flag = str(store.get_setting("pipeline.conditionalAutoMerge", "0") or "0").strip().lower()
            combined_flag = str(store.get_setting("pipeline.autoApproveCombinedGovernance", "1") or "1").strip().lower()
            self.merge_gate = MergeGate(
                autonomous_merge_enabled=auto_flag in ("1", "true", "yes"),
                auto_approve_combined_governance=combined_flag in ("1", "true", "yes"),
                auto_approve_owner_gate=str(store.get_setting("pipeline.autoApproveOwnerGate", "1") or "1").strip().lower() in ("1", "true", "yes"),
            )
        self.task_orchestrator = TaskOrchestrator(store=store)

        self.scheduler = Scheduler(
            store=store,
            quota_ledger=quota_ledger,
            login_checker=self.logins,
            runners=self.runners,
        )
        self.economics = PipelineEconomics(store, event_bus)
        self.ci_pipeline = CiPipelineManager(
            vcs=self.vcs,
            store=store,
            scheduler=self.scheduler,
            runners=self.runners,
            runner_resolver=self._resolve_runner,
            event_bus=event_bus,
            # Real GitHub and CircleCI only: a fake VCS in tests has no PR checks to read.
            evidence_ops=EvidenceOps() if isinstance(self.vcs, SubprocessGitGh) else None,
        )
        self.release_mgr = ReleaseManager(vcs=self.vcs, smoke_runner=smoke_runner)

        # Stop audit M2: how long and how often a phase may wait out engine cooldowns before parking.
        self._max_cooldown_wait_seconds = 6 * 3600
        self._max_cooldown_waits = 3
        # Records what recovery tried and how it ended. Instrumentation only: it never changes engine behaviour.
        self.recovery = SafeRecorder(self.store)
        # Phases parked by a temporary problem get tried again later in the same run (docs/STOP_AUDIT.md M1).
        self._park_retry_delays: tuple[float, ...] = PARK_RETRY_DELAYS_SECONDS
        # Phases whose branch is brought up to date with main before their retry (docs/STOP_AUDIT.md M4).
        self._refresh_from_main: set[str] = set()
        # Phases whose latest park this run was only "no independent reviewer is available" (never a failure).
        self._reviewer_wait_parks: set[str] = set()
        # Set by the last pre-flight check: True only when git could not reach GitHub (the connection dropped).
        self._preflight_network_down = False
        # How long, and how often, the evidence step waits for a required CI job that is still running.
        self._ci_pending_wait_seconds = 45 * 60.0
        self._ci_pending_poll_seconds = 30.0
        # True only when a stop cut the CI wait short while required jobs were still running.
        self._ci_wait_interrupted = False
        self._wait_step_seconds = 30.0
        self._stop_requested = False
        self._is_running = False
        self._pause_requested = False
        self._pause_reason = None
        self._phase_task = None
        self._loop = None
        self._engine_thread_id = None
        self._lease_lost_error: BaseException | None = None
        self._activity: dict[str, Any] | None = None
        self._run_started_at: str | None = None
        event_bus.subscribe("*", self._track_activity)

    # Plain-English labels for what the engine is doing, shown in Mission Control "Now running".
    _ACTIVITY_LABELS = {
        "ci_wait": "Waiting for CI checks to finish",
        "ci_rerun": "Re-running CI checks",
        "merge": "Merging the pull request",
        "release": "Publishing the release",
        "internet_down": "Waiting for the internet to come back",
    }

    def _set_activity(self, label: str, *, project_id: str | None = None, phase_id: str | None = None,
                      phase_title: str | None = None) -> None:
        prev = self._activity or {}
        self._activity = {
            "project_id": project_id or prev.get("project_id"),
            "phase_id": phase_id if phase_id is not None else prev.get("phase_id"),
            "phase_title": phase_title if phase_title is not None else prev.get("phase_title"),
            "label": label,
            "since": datetime.now(timezone.utc).isoformat(),
        }

    def _track_activity(self, event: Event) -> None:
        """Keep a live 'what is running now' record from the events the engine already emits."""
        try:
            if not self._is_running:
                return
            kind = event.kind
            payload = event.payload or {}
            title = (self.store.get_phase(event.phase_id) or {}).get("title") if event.phase_id else None
            if kind.startswith("timing.") and kind.endswith(".start"):
                label = self._ACTIVITY_LABELS.get(str(payload.get("activity") or ""))
                if label:
                    self._set_activity(label, phase_id=event.phase_id, phase_title=title)
            elif kind == "phase.started":
                self._set_activity("Preparing the workspace", phase_id=event.phase_id, phase_title=title)
            elif kind in ("phase.implementing", "runner.invoked"):
                self._set_activity("The AI engine is writing code", phase_id=event.phase_id, phase_title=title)
            elif kind == "phase.resumed":
                self._set_activity("Resuming and checking the pull request", phase_id=event.phase_id, phase_title=title)
            elif kind == "phase.merging":
                self._set_activity("Merging the pull request", phase_id=event.phase_id, phase_title=title)
        except Exception:  # tracking must never disturb a run
            logger.debug("Activity tracking failed", exc_info=True)

    @property
    def current_activity(self) -> dict[str, Any] | None:
        """What the running engine is doing now, or None when idle."""
        if not self._is_running or not self._activity:
            return None
        return {**self._activity, "run_started_at": self._run_started_at}

    def request_pause(self) -> None:
        """Interrupt the active phase and checkpoint it before stopping."""
        if not self._is_running:
            return
        self._pause_requested = True
        if self._engine_thread_id is not None:
            stop_runner_process(self._engine_thread_id)
        if self._loop and self._phase_task:
            self._loop.call_soon_threadsafe(self._phase_task.cancel)

    @property
    def pause_reason(self) -> str | None:
        return self._pause_reason

    def request_stop(self) -> None:
        """Signal the engine to halt cleanly at the current phase boundary (BLUEPRINT 5, 5d)."""
        self._stop_requested = True
        logger.info("Stop requested at phase boundary.")

    def cancel_stop(self) -> None:
        """Cancel an armed stop-after-current-phase request (BLUEPRINT 5e)."""
        self._stop_requested = False
        logger.info("Stop request cancelled.")

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    @property
    def is_running(self) -> bool:
        return self._is_running

    @property
    def stop_flag_path(self) -> Path | None:
        """Path to STOP.flag inside the Night-Shift data folder, or None for in-memory stores."""
        return (self.data_dir / STOP_FLAG_FILENAME) if self.data_dir is not None else None

    def is_stop_flag_present(self) -> bool:
        """True when STOP.flag exists in the Night-Shift data folder."""
        path = self.stop_flag_path
        return bool(path is not None and path.exists())

    def _park_for_stop_flag(
        self,
        project: ProjectConfig,
        phase: PhaseDefinition,
        runner_name: str = "none",
    ) -> dict[str, Any]:
        """Park ``phase`` cleanly between steps because STOP.flag is present."""
        self._park_phase(
            project.id,
            phase,
            reason=STOP_FLAG_REASON,
            next_step=STOP_FLAG_NEXT_STEP,
        )
        return {
            "phase_id": phase.id,
            "title": phase.title,
            "runner": runner_name,
            "status": "PARKED",
            "detail": STOP_FLAG_REASON,
            "stop_flag": True,
        }

    def pre_flight_checks(self, project: ProjectConfig) -> tuple[bool, str]:
        """Verify disk space, git/gh auth, network reachability, and repo state (BLUEPRINT 5d)."""
        self._preflight_network_down = False  # only the git check below may set it for this call
        # 1. Disk space (> 5 GB free)
        try:
            total, used, free = shutil.disk_usage(project.local_path if project.local_path.exists() else Path("."))
            if free < 5 * 1024 * 1024 * 1024:
                return False, f"Low disk space: {free / (1024*1024*1024):.1f} GB free (< 5 GB required)"
        except Exception:
            pass

        # 2. Network and VCS health
        git_stat = self.logins.check_tool("git", repo=project.repo, force=True)
        if git_stat.state in ("Logged out", "Unknown (network)"):
            self._preflight_network_down = git_stat.state == "Unknown (network)"
            return False, f"Git pre-flight failed: {git_stat.detail}"

        gh_stat = self.logins.check_tool("gh", repo=project.repo, force=True)
        if gh_stat.state == "Logged out":
            return False, f"GitHub CLI not logged in: {gh_stat.detail}"

        # 3. Branch protection check
        protected = self.vcs.check_branch_protection(project.repo, branch="main")
        if not protected:
            logger.warning("Branch protection is not enabled on main for %s", project.repo)
            self.events.emit(
                Event(
                    kind="branch_protection.missing",
                    plain_text=f"Warning: GitHub branch protection is not enabled on main for {project.repo}.",
                    level="warn",
                )
            )

        return True, "Pre-flight checks passed"

    async def execute_plan(
        self,
        project: ProjectConfig,
        phases: list[PhaseDefinition],
        *,
        plan_id: str = "plan_default",
        reset_breaker: bool = False,
    ) -> list[dict[str, Any]]:
        """Run the continuous failover loop across all plan phases.

        ``reset_breaker`` is True only when the owner pressed Start run. Automatic re-runs (crash recovery,
        quota or internet waits) keep the breaker state, so an unattended run cannot start new phases after
        three parked phases in a row.
        """
        self._stop_requested = False
        self._pause_requested = False
        self._pause_reason = None
        self._loop = asyncio.get_running_loop()
        self._engine_thread_id = threading.get_ident()
        reset_runner_stop(self._engine_thread_id)
        self._is_running = True
        self._run_started_at = datetime.now(timezone.utc).isoformat()
        self._activity = None
        self._set_activity("Starting the run", project_id=project.id)
        set_keep_awake(True)

        lock = SingleInstanceLock(project.id)
        if not lock.acquire():
            set_keep_awake(False)
            self._is_running = False
            raise RuntimeError(f"Another NightShift process is already running for project {project.id}")

        summary_rows: list[dict[str, Any]] = []
        stopped_emitted = False
        run_start_id = None

        try:
            # Retired phases stay in the plan and history but are never started or re-checked.
            retired_ids = {str(p["id"]) for p in self.store.list_phases(plan_id) if p.get("retired_at")}
            phases = drop_retired(phases, retired_ids)
            # Validate plan DAG
            ordered_phases = validate_plan_dag(phases)
            phases_by_id = {p.id: p for p in ordered_phases}

            # Ensure project exists in store
            if self.store.get_project(project.id) is None:
                self.store.create_project(
                    project.id,
                    project.name,
                    project.repo,
                    str(project.local_path),
                    build_rules=project.build_rules,
                    ui_contract=project.ui_contract,
                    release_workflow=project.release_workflow,
                    artifact_glob=project.artifact_glob,
                    artifact_prefix=project.artifact_prefix,
                    tag_prefix=project.tag_prefix,
                    output_dir=str(project.output_dir),
                    critical_paths_json=json.dumps(project.critical_paths),
                    required_ci_jobs_json=json.dumps(project.required_ci_jobs),
                    required_artifacts_by_job_json=json.dumps(project.required_artifacts_by_job),
                    min_gate_duration_seconds=project.min_gate_duration_seconds,
                    min_build_duration_seconds=project.min_build_duration_seconds,
                    screenshot_manifest_path=project.screenshot_manifest_path,
                )

            # Resolve repository and project first, then load shared + project lessons (start and resume).
            startup_standards(self.store, self.events, project_id=project.id, repo=project.repo,
                              moment="start" if reset_breaker else "resume")

            self.scheduler.max_implement_attempts = int(self.store.get_setting("guard.maxAttempts", str(self.scheduler.max_implement_attempts)))
            self.scheduler.max_ci_fix_rounds = int(self.store.get_setting("guard.maxCiRetries", str(self.scheduler.max_ci_fix_rounds)))
            self.scheduler.max_run_invocations = int(self.store.get_setting("guard.maxRunInvocations", str(self.scheduler.max_run_invocations)))
            self.scheduler.total_invocations_count = 0

            # Persist plan in store
            if not self.store.get_plan(plan_id):
                self.store.create_plan(plan_id, project.id, f"Run for {project.name}")
            for p in ordered_phases:
                previous = self.store.get_phase(p.id) or {}
                self.store.upsert_phase(
                    p.id,
                    plan_id,
                    p.title,
                    p.branch,
                    prompt=p.prompt,
                    depends_on_json=json.dumps(p.depends_on),
                    size=p.size, ladder=p.ladder, timeout_minutes=p.timeout_minutes,
                    auto_merge=p.auto_merge, release_after_merge=p.release_after_merge, force_rerun=p.force_rerun,
                    require_codex_review=bool(p.require_codex_review),
                    position=p.position,
                    status=previous.get("status", "pending"),
                    attempt=previous.get("attempt", 0),
                    pr_number=previous.get("pr_number"),
                )

            run_start_id = self.events.emit(Event(
                kind="run.started",
                plain_text=f"Started run for {project.name} (project {project.id}).",
                level="info",
                payload={"project_id": project.id},
            ))

            # Crash recovery on startup: WIP-checkpoint & release leases for orphaned RUNNING tasks (AGENT_PIPELINE §4)
            def _crash_checkpoint(orphan_task: dict[str, Any]) -> None:
                orphan_phase = str(orphan_task.get("phase_id") or "")
                orphan_branch = str(orphan_task.get("branch") or "")
                orphan_wt = WORKTREE_ROOT / orphan_phase.replace("/", "_").replace("\\", "_")
                if orphan_branch and orphan_wt.exists():
                    try:
                        self.vcs.create_checkpoint_commit_and_push(
                            orphan_wt,
                            orphan_branch,
                            "nightshift: crash-checkpoint",
                        )
                    except Exception as exc:
                        logger.warning("Crash-checkpoint failed for orphaned task %s: %s", orphan_task.get("id"), exc)

            # Attempts a crash left STARTED are closed as INCONCLUSIVE before this run records new ones.
            self.recovery.reconcile()
            recovered_tasks = self.task_orchestrator.recover_orphaned_running_tasks(
                is_pid_alive=is_process_alive,
                checkpoint_fn=_crash_checkpoint,
            )
            for recovered_id in recovered_tasks:
                self.events.emit(Event(
                    kind="task.recovered",
                    plain_text=f"Recovered orphaned task {recovered_id} after previous worker exit.",
                    level="warn",
                    payload={"project_id": project.id, "task_id": recovered_id},
                ))
                # task.recovered means a stale or dead-worker lease was cleared at startup. It is not a remedy
                # with a verified result, so the attempt is INCONCLUSIVE until later work shows the task resumed.
                orphan_attempt = self.recovery.begin(
                    "orphan_lease_release", "clear_stale_lease", category="recovery", value="task.recovered",
                    excerpt=f"task {recovered_id}", project_id=project.id, task_id=recovered_id,
                    idempotency_key=f"orphan_lease_release:{recovered_id}:{run_start_id}",
                )
                self.recovery.finish(orphan_attempt, "INCONCLUSIVE",
                                     evidence="lease cleared; resumption of the task was not verified")

            completed_ids: set[str] = set()
            parked_ids: set[str] = set()
            # Pressing Start run is a fresh decision: a breaker tripped by an earlier run must not block it.
            if reset_breaker:
                self.scheduler.circuit_breaker.reset()

            for phase in ordered_phases:
                # 1. Honour Stop-after-current-phase or STOP.flag at boundary
                if self.is_stop_flag_present():
                    stopped_emitted = True
                    self.events.emit(Event(
                        kind="run.stopped",
                        plain_text=(
                            "Stopped because STOP.flag is in the Night-Shift data folder. "
                            "Remove STOP.flag and start or resume manually."
                        ),
                        level="info",
                        phase_id=phase.id,
                        payload={"project_id": project.id, "stop_flag": True},
                    ))
                    break
                if self._stop_requested:
                    stopped_emitted = True
                    self.events.emit(Event(
                        kind="run.stopped",
                        plain_text="Stop after current phase requested. Halting cleanly at phase boundary.",
                        level="info",
                        phase_id=phase.id,
                        payload={"project_id": project.id},
                    ))
                    break

                # 2. Check circuit breaker (3 parked phases in a row -> stop starting new phases)
                if self.scheduler.circuit_breaker.is_tripped:
                    self.events.emit(Event(
                        kind="circuit_breaker.tripped",
                        plain_text="Circuit breaker tripped after 3 consecutive parked phases. Pausing new phase starts.",
                        level="warn",
                        phase_id=phase.id,
                        payload={"project_id": project.id},
                    ))
                    break

                # 3. Skip already merged phases unless force_rerun
                self._set_activity(f"Checking whether {phase.title} is already merged", phase_id=phase.id, phase_title=phase.title)
                if not phase.force_rerun:
                    merged_pr = self.vcs.find_merged_pr(project.repo, phase.branch)
                    if not merged_pr:
                        merged_pr = self._merged_pr_from_stored_number(project, phase)
                    merge_sha = ((merged_pr or {}).get("mergeCommit") or {}).get("oid")
                    if merge_sha and self.vcs.find_merged_pr(project.repo, f"nightshift/revert-{merge_sha}"):
                        merged_pr = None
                        parked = self.store.get_parked(phase.id) or {}
                        phase = replace(phase, prompt=(
                            f"{phase.prompt}\n\nThe previous merge {merge_sha} was reverted after the main build failed. "
                            f"Restore the reverted changes on top of current main, fix the build failure, and open a new PR. "
                            f"Failure: {parked.get('reason', 'Inspect the failed main build.')}"
                        ))
                    if merged_pr:
                        prior = self.store.get_phase(phase.id) or {}
                        if prior.get("status") in ("merging", "merged", "releasing", "verifying_build") or (prior.get("status") == "parked" and prior.get("pr_number")):
                            row = self._finish_merged_delivery(project, phase, merged_pr, "none")
                            summary_rows.append(row)
                            # SKIPPED = historic merge with no delivery: still a completed dependency.
                            if row["status"] in ("COMPLETED", "SKIPPED"):
                                completed_ids.add(phase.id)
                            else:
                                parked_ids.add(phase.id)
                            continue
                        self.store.update_phase(phase.id, status="merged", pr_number=merged_pr["number"])
                        completed_ids.add(phase.id)
                        summary_rows.append({
                            "phase_id": phase.id,
                            "title": phase.title,
                            "runner": "none",
                            "status": "SKIPPED",
                            "detail": f"Already merged PR #{merged_pr['number']}",
                        })
                        self.events.emit(Event(
                            kind="phase.skipped",
                            plain_text=f"Skipping {phase.title}: already merged via PR #{merged_pr['number']}.",
                            level="info",
                            phase_id=phase.id,
                        ))
                        continue

                # 3b. Without required CI jobs the merge gate can never pass: stop before any AI work is spent.
                if not project.required_ci_jobs:
                    reason = NO_REQUIRED_JOBS_REASON
                    self._park_phase(project.id, phase, reason=reason, next_step="Set the project's required CI jobs")
                    parked_ids.add(phase.id)
                    summary_rows.append({"phase_id": phase.id, "title": phase.title, "runner": "none", "status": "PARKED", "detail": reason})
                    continue

                # 4. Pre-flight check before phase
                self._set_activity(f"Getting ready to start {phase.title}", phase_id=phase.id, phase_title=phase.title)
                pf_ok, pf_msg = self.pre_flight_checks(project)
                if not pf_ok:
                    # Network or git/gh auth loss backoff: pause without burning attempts (BLUEPRINT 5d, 5f)
                    if "network" in pf_msg.lower() or "git" in pf_msg.lower():
                        logger.warning("Transient pre-flight issue, pausing %.1fs without burning attempts: %s", self._network_backoff_seconds, pf_msg)
                        self.events.emit(Event(
                            kind="preflight.backoff",
                            plain_text=f"Pausing with backoff without burning attempts: {pf_msg}",
                            level="warn",
                            phase_id=phase.id,
                        ))
                        if "network" in pf_msg.lower():
                            with timed_activity(self.events, "internet_down", phase_id=phase.id):
                                await asyncio.sleep(self._network_backoff_seconds)
                        else:
                            await asyncio.sleep(self._network_backoff_seconds)
                        pf_ok, pf_msg = self.pre_flight_checks(project)
                    if not pf_ok:
                        self._park_phase(project.id, phase, reason=f"Pre-flight failed: {pf_msg}", next_step="Fix pre-flight issue")
                        parked_ids.add(phase.id)
                        # A dropped connection is not a failing phase: no AI ran and none was wasted, so it never
                        # counts toward the circuit breaker. The parked phase is retried later in the run (M1).
                        # Only a real connectivity loss qualifies (git reported "Unknown (network)"); a git or gh
                        # login failure, low disk and every other pre-flight failure still count.
                        if not self._preflight_network_down:
                            self.scheduler.circuit_breaker.record_phase_result(parked=True)
                        summary_rows.append({"phase_id": phase.id, "title": phase.title, "runner": "none", "status": "PARKED", "detail": pf_msg})
                        continue

                # 5. Determine base branch (stack on parent branch if parent is parked)
                base_branch = resolve_base_branch(phase, phases_by_id, parked_ids, default_base="main")
                if base_branch != "main":
                    for dep in phase.depends_on:
                        if dep in parked_ids:
                            parked_rec = self.store.get_parked(dep)
                            if parked_rec:
                                children = json.loads(parked_rec.get("stacked_children_json") or "[]")
                                if phase.id not in children:
                                    children.append(phase.id)
                                    self.store.park_phase(
                                        dep,
                                        reason=parked_rec["reason"],
                                        next_step=parked_rec["next_step"],
                                        stacked_children=children,
                                    )

                if (self.store.get_phase(phase.id) or {}).get("status") == "paused":
                    self.store.update_phase(phase.id, status="pending")
                # 6. Execute single phase through state machine
                if self._pause_requested:
                    self._pause_reason = "owner_pause"
                    self.store.update_phase(phase.id, status="paused")
                    stopped_emitted = True
                    break
                self._phase_task = asyncio.create_task(self._execute_phase(project, phase, plan_id, base_branch, dependencies_merged=all(dep in completed_ids for dep in phase.depends_on)))
                try:
                    row = await self._phase_task
                finally:
                    self._phase_task = None
                summary_rows.append(row)
                if row["status"] == "PAUSED":
                    stopped_emitted = True
                    break

                if row.get("stop_flag"):
                    parked_ids.add(phase.id)
                    stopped_emitted = True
                    self.events.emit(Event(
                        kind="run.stopped",
                        plain_text=(
                            f"Stopped cleanly after {phase.title} because STOP.flag is in the Night-Shift data folder. "
                            "Remove STOP.flag and start or resume manually."
                        ),
                        level="info",
                        phase_id=phase.id,
                        payload={"project_id": project.id, "stop_flag": True},
                    ))
                    self._write_digest_safely(project, summary_rows, current_phase_title=phase.title)
                    break

                if row["status"] in ("COMPLETED", "MERGED"):
                    if self.vcs.find_merged_pr(project.repo, phase.branch):
                        completed_ids.add(phase.id)
                    else:
                        parked_ids.add(phase.id)
                    self.scheduler.circuit_breaker.record_phase_result(parked=False)
                elif row["status"] == "PARKED":
                    parked_ids.add(phase.id)
                    if not self._parked_waiting_for_reviewer(phase):
                        self.scheduler.circuit_breaker.record_phase_result(parked=True)

                # Update deck data & morning digest after each phase
                self._write_digest_safely(project, summary_rows, current_phase_title=phase.title)

            if not stopped_emitted:
                stopped_emitted = await self._retry_transient_parks(
                    project, ordered_phases, phases_by_id, plan_id, parked_ids, completed_ids, summary_rows,
                )

        finally:
            set_keep_awake(False)
            lock.release()
            self._is_running = False
            self._activity = None
            self._loop = None
            reset_runner_stop(self._engine_thread_id)
            self._engine_thread_id = None
            if self._pause_reason:
                self.events.emit(Event(kind="run.paused", plain_text="The run is paused.", payload={"project_id": project.id}))
            elif not stopped_emitted:
                self.events.emit(Event(
                    kind="run.finished",
                    plain_text=f"Finished run for {project.name}.",
                    level="info",
                    payload={"project_id": project.id},
                ))
            if run_start_id is not None:
                self._record_lessons_safely(project, run_start_id)

        if summary_rows:
            self._write_digest_safely(project, summary_rows)
        return summary_rows

    def _merged_pr_from_stored_number(self, project: ProjectConfig, phase: PhaseDefinition) -> dict[str, Any] | None:
        """Find a merged PR by the number stored on the phase when the branch lookup finds nothing.

        Branches are often deleted or renamed after merge, so ``gh pr list --head <branch>`` can come back
        empty for a phase whose PR was merged long ago. The stored PR number is the stronger evidence.
        """
        prior = self.store.get_phase(phase.id) or {}
        number = prior.get("pr_number")
        if not number:
            return None
        try:
            state = self.vcs.get_pr_state(project.repo, int(number))
        except Exception:
            logger.warning("Could not check stored PR #%s for phase %s.", number, phase.id, exc_info=True)
            return None
        if state and str(state.get("state", "")).upper() == "MERGED":
            return {"number": int(number), "url": state.get("url", ""), "mergeCommit": state.get("mergeCommit")}
        return None

    def _record_lessons_safely(self, project: ProjectConfig, run_start_id: int) -> None:
        try:
            record_run_lesson_occurrences(self.store, run_start_id)
        except Exception:
            logger.warning("Could not record lesson occurrences.", exc_info=True)
            try:
                self.events.emit(Event(
                    kind="lessons.occurrences_failed",
                    level="warn",
                    plain_text="Lesson statistics could not be updated. The run is unaffected.",
                    payload={"project_id": project.id},
                ))
            except Exception:
                logger.warning("Could not record the lesson statistics warning.", exc_info=True)

    def _write_digest_safely(
        self, project: ProjectConfig, summary_rows: list[dict[str, Any]], *, current_phase_title: str | None = None,
    ) -> None:
        try:
            if current_phase_title is None:
                deck = generate_deck_data(self.store, project.id)
            else:
                deck = generate_deck_data(self.store, project.id, current_phase_title=current_phase_title)
            write_morning_digest(project.output_dir, project.name, summary_rows, deck)
        except Exception as exc:
            logger.warning("Could not write the morning digest.", exc_info=True)
            reason = f"{type(exc).__name__}: {exc}"[:200]
            try:
                self.events.emit(Event(
                    kind="digest.failed",
                    level="warn",
                    plain_text="The morning digest could not be updated. The run is unaffected.",
                    payload={"project_id": project.id, "error": reason, "output_dir": str(project.output_dir)},
                ))
            except Exception:
                logger.warning("Could not record the morning digest warning.", exc_info=True)

    def _has_ambiguous_remote_operation(self, task: dict[str, Any] | None) -> bool:
        """True when the task is blocked on an ambiguous remote call or has any ambiguous outbox row."""
        if not task or not task.get("id"):
            return False
        if str(task.get("block_reason") or "") == "ambiguous_remote_operation":
            return True
        ops = self.store.list_remote_operations(task_id=str(task["id"]))
        return any(str(op.get("status") or "") == "ambiguous" for op in ops)

    def _is_transient_park(self, phase: PhaseDefinition) -> bool:
        """True when the phase is parked by a problem that can clear by itself (network, GitHub, CI, cooldown).

        Safety stops (diff guard, weakened tests, owner approval, governance, contract changes) never match.
        Ambiguous remote operations fail closed and never auto-retry blindly.
        """
        parked = self.store.get_parked(phase.id) or {}
        if not parked or parked.get("dismissed_at"):
            return False
        reason = str(parked.get("reason") or "")
        # A setup park never clears by itself, even when an older task block on the branch looks temporary.
        if reason == NO_REQUIRED_JOBS_REASON:
            return False
        task = self.store.get_task_by_branch(phase.branch) or self.store.get_task(f"task-{phase.id}") or {}
        if self._has_ambiguous_remote_operation(task):
            return False
        if any(reason.startswith(prefix) for prefix in TRANSIENT_PARK_PREFIXES):
            return True
        return task.get("status") == "BLOCKED" and str(task.get("block_reason") or "") in TRANSIENT_BLOCK_REASONS

    async def _retry_transient_parks(
        self,
        project: ProjectConfig,
        ordered_phases: list[PhaseDefinition],
        phases_by_id: dict[str, PhaseDefinition],
        plan_id: str,
        parked_ids: set[str],
        completed_ids: set[str],
        summary_rows: list[dict[str, Any]],
    ) -> bool:
        """Try temporarily parked phases again after 5, 15 and 45 minutes. True when Stop or Pause ended the run."""
        total = len(self._park_retry_delays)
        for attempt, delay in enumerate(self._park_retry_delays, start=1):
            retry = [p for p in ordered_phases if p.id in parked_ids and self._is_transient_park(p)]
            if not retry:
                return False
            at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).strftime("%H:%M UTC")
            titles = ", ".join(p.title for p in retry)
            self.events.emit(Event(
                kind="park.retry_scheduled",
                level="info",
                plain_text=f"{len(retry)} parked phase(s) hit a temporary problem. Trying again at {at} (try {attempt} of {total}): {titles}.",
                payload={"project_id": project.id, "phase_ids": [p.id for p in retry], "attempt": attempt, "delay_seconds": delay},
            ))
            self._set_activity(f"Waiting until {at} to retry {titles}", project_id=project.id)
            if not await self._wait_interruptible(delay):
                return self._end_wait_for_owner(project)
            for phase in retry:
                if self._stop_requested or self._pause_requested or self.is_stop_flag_present():
                    return self._end_wait_for_owner(project)
                # The owner may have retired or resumed the phase during the wait: check again before any AI call.
                if (self.store.get_phase(phase.id) or {}).get("retired_at") or not self._is_transient_park(phase):
                    continue
                if not project.required_ci_jobs:
                    self._park_phase(project.id, phase, reason=NO_REQUIRED_JOBS_REASON, next_step="Set the project's required CI jobs")
                    continue
                self._set_activity(f"Retrying {phase.title}", phase_id=phase.id, phase_title=phase.title)
                pf_ok, pf_msg = self.pre_flight_checks(project)
                if not pf_ok:
                    self._park_phase(project.id, phase, reason=f"Pre-flight failed: {pf_msg}", next_step="Fix pre-flight issue")
                    continue
                self.events.emit(Event(
                    kind="phase.retrying",
                    level="info",
                    plain_text=f"Trying {phase.title} again (try {attempt} of {total}) after a temporary problem.",
                    phase_id=phase.id,
                    payload={"project_id": project.id, "attempt": attempt},
                ))
                base_branch = resolve_base_branch(phase, phases_by_id, parked_ids - {phase.id}, default_base="main")
                refresh = self._needs_main_refresh(phase)
                if refresh:
                    self._refresh_from_main.add(phase.id)
                retry_attempt = self._begin_retry_attempt(project, phase, attempt, total, refresh)
                self._phase_task = asyncio.create_task(self._execute_phase(
                    project, phase, plan_id, base_branch,
                    dependencies_merged=all(dep in completed_ids for dep in phase.depends_on),
                ))
                try:
                    row = await self._phase_task
                except BaseException:
                    self.recovery.finish(retry_attempt, "INCONCLUSIVE", evidence="the retry raised or was cancelled")
                    raise
                finally:
                    self._phase_task = None
                summary_rows.append(row)
                merged = row["status"] in ("COMPLETED", "MERGED") and bool(self.vcs.find_merged_pr(project.repo, phase.branch))
                self._finish_retry_attempt(retry_attempt, row, merged)
                if row["status"] == "PAUSED":
                    return True
                if row["status"] == "PARKED":
                    self._keep_retried_task_blocked(phase)
                if merged:
                    parked_ids.discard(phase.id)
                    completed_ids.add(phase.id)
                self._write_digest_safely(project, summary_rows, current_phase_title=phase.title)
        return False

    def _begin_retry_attempt(self, project: ProjectConfig, phase: PhaseDefinition, attempt: int, total: int, refresh: bool) -> str | None:
        """Record an M1 retry (M4 when the branch is first updated from main) as STARTED. Never raises."""
        try:
            parked = self.store.get_parked(phase.id) or {}
            reason = str(parked.get("reason") or "")
            task = self.store.get_task_by_branch(phase.branch) or self.store.get_task(f"task-{phase.id}") or {}
            block = str(task.get("block_reason") or "") if task.get("status") == "BLOCKED" else ""
            value = block or reason
            return self.recovery.begin(
                "M4_refresh_from_main" if refresh else "M1_retry_parked_phase",
                f"retry {attempt} of {total}" + (" after updating the branch from main" if refresh else ""),
                category=classify_error(value, detail=reason), value=value, excerpt=reason,
                project_id=project.id, phase_id=phase.id, task_id=str(task.get("id") or "") or None,
                idempotency_key=f"retry:{phase.id}:{parked.get('parked_at') or '-'}:{attempt}",
            )
        except Exception:
            logger.warning("Could not record the retry attempt for %s", phase.id, exc_info=True)
            return None

    def _finish_retry_attempt(self, attempt_id: str | None, row: dict[str, Any], merged: bool) -> None:
        """Close a retry attempt. Only a merged pull request counts as VERIFIED; running the retry proves nothing."""
        status = str(row.get("status") or "")
        if merged:
            self.recovery.finish(attempt_id, "VERIFIED", method="merged_pr_found", evidence=status)
        elif status == "PARKED":
            self.recovery.finish(attempt_id, "FAILED", evidence=str(row.get("detail") or "parked again"))
        else:
            self.recovery.finish(attempt_id, "INCONCLUSIVE", evidence=f"phase ended {status or 'unknown'} without a merged pull request")

    def _eligible_cooldown_reset(self, allowed_engines: set[str] | None) -> datetime | None:
        """Earliest cooldown reset among enabled engines that routing turned down only for their cooldown.

        When the last route decision names its blockers, only engines it reports as cooling down count, so a
        disabled, over-budget or unrelated engine never delays the phase. ``None`` means do not wait.
        """
        route = getattr(self.scheduler, "last_route_decision", None)
        reason = str(getattr(route, "reason", "") or "")
        cooling_named = set(re.findall(r"([\w.-]+) is cooling down until", reason))
        # The scheduler leaves cooling engines out before routing, so the route reports them as excluded;
        # its own record of why says which of those exclusions were cooldowns.
        cooled = set(getattr(self.scheduler, "last_cooldown_excluded", frozenset()) or ())
        cooling_named |= {name for name in re.findall(r"([\w.-]+)(?::| is) excluded for this step", reason) if name in cooled}
        if reason and not cooling_named:
            return None
        resets: list[datetime] = []
        now = datetime.now(timezone.utc)
        for row in self.store.list_engines():
            eng_id, runner = str(row.get("id") or ""), str(row.get("runner") or "")
            if not int(row.get("enabled") or 0):
                continue
            if allowed_engines is not None and eng_id not in allowed_engines and runner not in allowed_engines:
                continue
            if cooling_named and eng_id not in cooling_named and runner not in cooling_named:
                continue
            reset = self.quota.get_reset_at(runner, str(row.get("model") or "")) or self.quota.get_reset_at(runner)
            if reset is not None and reset > now:
                resets.append(reset)
        return min(resets) if resets else None

    def _needs_main_refresh(self, phase: PhaseDefinition) -> bool:
        """True when the phase stopped because main moved, or its merge failed (often a conflict with main)."""
        task = self.store.get_task_by_branch(phase.branch) or self.store.get_task(f"task-{phase.id}") or {}
        if self._has_ambiguous_remote_operation(task):
            return False
        reason = str((self.store.get_parked(phase.id) or {}).get("reason") or "")
        if reason.startswith("Merge failed"):
            return True
        return str(task.get("block_reason") or "") in REFRESH_FROM_MAIN_BLOCK_REASONS

    async def _refresh_branch_from_main(
        self,
        project: ProjectConfig,
        phase: PhaseDefinition,
        wt_dir: Path,
        *,
        task_id: str | None = None,
        lease_token: str | None = None,
    ) -> None:
        """Merge the latest main into the phase branch and push it, so CI re-checks the up-to-date head.

        A conflict is undone (never committed) and handed to a fixer AI in its own round, with the conflict in
        its prompt. CI, the diff guards and the independent review then check what it pushed.
        """
        ok, msg = self.vcs.merge_main_into_branch(wt_dir)
        if not ok:
            self.vcs.abort_merge(wt_dir)
            self.events.emit(Event(
                kind="branch.refresh_conflict",
                level="warn",
                plain_text=f"{phase.title}: main could not be merged into {phase.branch} automatically. Handing the conflict to an AI to resolve.",
                phase_id=phase.id,
                payload={"project_id": project.id, "detail": str(msg)[:300]},
            ))
            await self._resolve_main_conflict(
                project, phase, wt_dir, str(msg), task_id=task_id, lease_token=lease_token
            )
            return
        if task_id and lease_token:
            self.task_orchestrator.verify_lease(task_id, lease_token)
        try:
            self.vcs.create_checkpoint_commit_and_push(wt_dir, phase.branch, f"nightshift: update {phase.branch} from main")
        except Exception as exc:
            logger.warning("Could not push %s after updating it from main: %s", phase.branch, exc)
            return
        self.events.emit(Event(
            kind="branch.refreshed",
            level="info",
            plain_text=f"Updated {phase.branch} from main; CI checks the new head before merging {phase.title}.",
            phase_id=phase.id,
            payload={"project_id": project.id},
        ))

    def _keep_retried_task_blocked(self, phase: PhaseDefinition) -> None:
        """A retry that fails again on the same head reuses the earlier BLOCKED transition key, which the
        orchestrator treats as already applied, so the task can stay in VERIFYING after adopting its PR.
        Put it back to BLOCKED (its block reason is kept), matching the parked phase."""
        task = self.store.get_task_by_branch(phase.branch) or self.store.get_task(f"task-{phase.id}")
        if task and task.get("status") not in ("BLOCKED", "MERGED", "RELEASED", "FAILED"):
            t_id = str(task["id"])
            tok = self.task_orchestrator.acquire_lease(t_id, lease_seconds=self._lease_seconds)
            try:
                epoch = self._task_transition_epoch(t_id)
                self._safe_task_transition(
                    t_id,
                    "BLOCKED",
                    idempotency_key=f"keep-blocked:{t_id}:{task.get('block_reason') or 'parked'}:{epoch}",
                    reason=str(task.get("block_detail") or task.get("block_reason") or "Phase remained parked after retry"),
                    updates={
                        "blocked_from_status": str(task.get("status") or ""),
                        "block_reason": str(task.get("block_reason") or ""),
                    },
                    lease_token=tok,
                )
            finally:
                self.task_orchestrator.release_lease(t_id, tok)

    async def _resolve_main_conflict(
        self,
        project: ProjectConfig,
        phase: PhaseDefinition,
        wt_dir: Path,
        conflict: str,
        *,
        task_id: str | None = None,
        lease_token: str | None = None,
    ) -> None:
        """Explicit fix round for a conflict with main: a fixer merges main, resolves it, tests, commits and pushes.

        It is an AI invocation like any CI fix: it respects the run's invocation cap and is counted in usage and
        the economics ledger, and the fixer's provider is recorded as a contributor before it runs.
        """
        task = (self.store.get_task(task_id) if task_id else None) or self.store.get_task_by_branch(phase.branch)             or self.store.get_task(f"task-{phase.id}") or {}
        if not self.scheduler.has_run_budget_remaining():
            self.events.emit(Event(
                kind="branch.refresh_conflict",
                level="warn",
                plain_text=f"{phase.title}: the run's AI call limit is reached, so the conflict with main is not fixed in this run.",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))
            return
        choice = self.scheduler.select_engine(
            phase_id=phase.id,
            step_kind="ci_fix",
            task_id=str(task.get("id") or "") or None,
            risk_class=str(task.get("risk_class") or phase.risk_class or "business_logic"),
            role="fixer",
            allowed_engines=set(self.runners.keys()) if (self._restrict_to_registered_runners and self.runners) else None,
            enforce_pipeline_safeguards=True,
        )
        runner = (self.runners.get(choice.engine) or self._resolve_runner(choice.engine)) if choice else None
        if not choice or runner is None:
            self.events.emit(Event(
                kind="branch.refresh_conflict",
                level="warn",
                plain_text=f"{phase.title}: no AI is free to resolve the conflict with main now; the retry carries on and CI decides.",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))
            return
        instruction = (
            f"Branch `{phase.branch}` conflicts with `main`. Run `git fetch origin main` and `git merge origin/main`, "
            "resolve every conflict so both sides' intent is kept, run the project's tests, then commit the merge and "
            f"push `{phase.branch}`. Change nothing unrelated to the conflict. Never push to main.\n\n"
            f"Conflict report:\n{conflict[:4000]}"
        )
        # The fixer contributes code, so it can never review its own conflict resolution.
        if task.get("id"):
            self.store.record_task_contributing_provider(str(task["id"]), provider_for_engine(choice.engine))
        self.events.emit(Event(
            kind="branch.conflict_fix",
            level="info",
            plain_text=f"{choice.engine} is resolving the conflict between {phase.branch} and main.",
            phase_id=phase.id,
            payload={"project_id": project.id, "engine": choice.engine},
        ))
        self.scheduler.record_invocation()
        self.quota.record_usage(choice.engine, choice.model or "", event="dispatch")
        t_fix = active_time()
        res = None
        try:
            res = await runner.run(instruction, wt_dir, model=choice.model or None, effort=choice.effort, timeout_seconds=45 * 60)
        except Exception as exc:
            logger.warning("Conflict fix by %s failed for %s: %s", choice.engine, phase.id, exc)
        if task.get("id"):
            raw = ((res.stdout if res.rc == 0 else res.stderr) if res is not None else "") or ""
            tin, tout = parse_cli_usage(raw)
            try:
                self.economics.record_ledger_event(
                    task_id=str(task["id"]),
                    role="fixer",
                    engine_id=choice.engine,
                    provider=provider_for_engine(choice.engine),
                    model=choice.model or choice.engine,
                    risk_class=str(task.get("risk_class") or "business_logic"),
                    tokens_in=tin or (len(instruction) // 4),
                    tokens_out=tout or (len(raw) // 4),
                    wall_seconds=round(active_time() - t_fix, 3),
                    outcome="ok" if (res is not None and res.rc == 0 and not res.timed_out) else "retry",
                )
            except Exception:
                logger.warning("Could not record the conflict fixer's cost for %s.", phase.id, exc_info=True)
        # Deliver the resolution: a fixer without GitHub access only commits locally. An unfinished merge is
        # undone instead, so conflict markers are never pushed.
        if self.vcs.has_unresolved_merge(wt_dir):
            self.vcs.abort_merge(wt_dir)
            self.events.emit(Event(
                kind="branch.refresh_conflict",
                level="warn",
                plain_text=f"{phase.title}: {choice.engine} did not finish resolving the conflict with main; nothing was pushed.",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))
            return
        if task_id and lease_token:
            self.task_orchestrator.verify_lease(task_id, lease_token)
        try:
            self.vcs.create_checkpoint_commit_and_push(wt_dir, phase.branch, f"nightshift: resolve conflict with main on {phase.branch}")
        except Exception as exc:
            self.events.emit(Event(
                kind="branch.refresh_conflict",
                level="warn",
                plain_text=f"{phase.title}: the conflict resolution could not be pushed: {str(exc)[:200]}",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))

    def _end_wait_for_owner(self, project: ProjectConfig) -> bool:
        """Stop or Pause pressed during a retry wait: end the run the same way a phase boundary does."""
        if self._pause_requested:
            self._pause_reason = "owner_pause"
            return True
        if self.is_stop_flag_present():
            self.events.emit(Event(
                kind="run.stopped",
                plain_text=(
                    "Stopped while waiting to retry a parked phase because STOP.flag is in the Night-Shift data folder."
                ),
                level="info",
                payload={"project_id": project.id, "stop_flag": True},
            ))
            return True
        self.events.emit(Event(
            kind="run.stopped",
            plain_text="Stop requested while waiting to retry a parked phase. Halting cleanly.",
            level="info",
            payload={"project_id": project.id},
        ))
        return True

    def _note_park_cause(self, phase: PhaseDefinition, block_reason: str) -> None:
        """Remember, for this run only, whether a phase parked just because no reviewer was available."""
        if block_reason in WAITING_BLOCK_REASONS:
            self._reviewer_wait_parks.add(phase.id)
        else:
            self._reviewer_wait_parks.discard(phase.id)

    def _parked_waiting_for_reviewer(self, phase: PhaseDefinition) -> bool:
        """True when the phase's latest park in this run was only a wait for an independent reviewer.

        The cause is taken from the review step's own block reason, never from saved rows or message text,
        so an old BLOCKED row cannot hide a new failure and the wording of a reason cannot change the answer.
        """
        return phase.id in self._reviewer_wait_parks

    async def _wait_for_required_ci_jobs(self, project: ProjectConfig, phase: PhaseDefinition, sha: str, observed: list[Any]) -> list[Any]:
        """Give a required CI job that is still running time to finish before the evidence check judges it.

        The watch can end while a slower required job (for example the package build) is still running. That is
        a wait, not a failure, so the jobs are read again until none is pending, a required job has already
        failed (nothing left to wait for), the wait budget is spent or a stop is requested. The caller checks
        the stop flag afterwards; whatever is observed otherwise goes to the normal evidence check.
        """
        required = set(project.required_ci_jobs or [])

        def relevant(jobs: list[Any]) -> list[Any]:
            return [j for j in jobs if not required or getattr(j, "name", "") in required]

        def state(j: Any) -> str:
            return str(getattr(j, "status", "") or "").strip().lower()

        def pending(jobs: list[Any]) -> list[str]:
            if any(state(j) in CI_FAILED_STATES for j in relevant(jobs)):
                return []
            return sorted(str(getattr(j, "name", "")) for j in relevant(jobs) if state(j) in CI_PENDING_STATES)

        self._ci_wait_interrupted = False
        names = pending(observed)
        if not names:
            return observed
        if self._stop_requested:
            self._ci_wait_interrupted = True
            return observed
        self.events.emit(Event(
            kind="ci.waiting_for_jobs",
            plain_text=f"Waiting for CI to finish: {', '.join(names)}",
            phase_id=phase.id,
        ))
        poll = max(float(self._ci_pending_poll_seconds), 0.001)
        deadline = time.monotonic() + self._ci_pending_wait_seconds
        while names and time.monotonic() < deadline:
            await asyncio.sleep(poll)
            if self._stop_requested:
                self._ci_wait_interrupted = True
                break
            try:
                observed = self.vcs.get_commit_ci_checks(project.repo, sha, branch=phase.branch)
            except Exception:  # a passing network or API error is not a verdict: keep waiting
                logger.warning("Could not read CI jobs for %s; will retry", sha, exc_info=True)
                continue
            names = pending(observed)
        return observed

    def _park_phase(self, project_id: str, phase: PhaseDefinition, *, reason: str, next_step: str) -> None:
        self.store.park_phase(phase.id, reason=reason, next_step=next_step)
        self.events.emit(Event(
            kind="phase.parked",
            plain_text=f"Parked {phase.title}: {reason}",
            level="warn",
            phase_id=phase.id,
            payload={"project_id": project_id},
        ))

    def _ensure_pipeline_task(
        self,
        project: ProjectConfig,
        phase: PhaseDefinition,
        plan_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Ensure a durable pipeline task and frozen requirement contract exist for ``phase``."""
        existing = self.store.get_task_by_branch(phase.branch)
        if existing is not None and existing.get("plan_id") == plan_id and existing.get("phase_id") == phase.id:
            contract = self.store.get_task_contract(str(existing["contract_id"]))
            if contract is not None:
                return self._sync_review_requirement(existing, phase), contract
        task_id = f"task-{phase.id}"
        if self.store.get_task(task_id) is not None:
            existing = self.store.get_task(task_id)
            assert existing is not None
            contract = self.store.get_task_contract(str(existing["contract_id"]))
            if contract is not None:
                return self._sync_review_requirement(existing, phase), contract
        return self.store.create_task_with_contract(
            task_id=task_id,
            phase_id=phase.id,
            plan_id=plan_id,
            title=phase.title,
            branch=phase.branch,
            risk_class=phase.risk_class,
            allowed_globs=list(phase.allowed_globs),
            forbidden_globs=list(phase.forbidden_globs) if phase.forbidden_globs is not None else None,
            owner_approval_required=phase.owner_approval_required,
            require_codex_review=bool(phase.require_codex_review),
        )

    async def _wait_interruptible(self, seconds: float) -> bool:
        """Sleep up to ``seconds`` in short steps; False when Pause or Stop was pressed meanwhile."""
        remaining = max(0.0, float(seconds))
        while remaining > 0:
            if self._stop_requested or self._pause_requested or self.is_stop_flag_present():
                return False
            step = min(self._wait_step_seconds, remaining)
            await asyncio.sleep(step)
            remaining -= step
        return not (self._stop_requested or self._pause_requested or self.is_stop_flag_present())

    def _sync_review_requirement(self, task: dict[str, Any], phase: PhaseDefinition) -> dict[str, Any]:
        """Carry the phase's current Codex-review setting (Plan Builder) onto an existing task.

        Routing, the conflict check, CI review and the merge gate then all read the same value.
        """
        wanted = 1 if phase.require_codex_review else 0
        if int(task.get("require_codex_review") or 0) == wanted:
            return task
        self.store.update_task_fields(str(task["id"]), require_codex_review=wanted)
        return self.store.get_task(str(task["id"])) or task

    def _required_reviewer_conflict(self, task_id: str) -> str:
        """Plain-English reason when the task's required reviewer already contributed to it, else ""."""
        task = self.store.get_task(task_id) or {}
        reserved = required_review_providers(task)
        try:
            contributed = {
                provider_for_engine(p) for p in json.loads(str(task.get("contributing_providers_json") or "[]")) if p
            }
        except (TypeError, ValueError):
            contributed = set()
        clash = sorted(reserved & contributed)
        if not clash:
            return ""
        return (
            "Codex (openai) already wrote part of this branch, so it cannot review it; another AI that did not "
            f"write it will review instead. Contributors recorded: {', '.join(sorted(contributed))}."
        )

    def _task_transition_epoch(self, task_id: str) -> int:
        """Return the count of completed retry/block cycles so same-cycle replays reuse keys."""
        transitions = self.store.list_task_transitions(task_id)
        return sum(
            1
            for tx in transitions
            if tx.get("to_status") in ("BLOCKED", "FAILED")
            or (tx.get("from_status") == "APPROVED" and tx.get("to_status") == "VERIFYING")
        )

    def _safe_task_transition(
        self,
        task_id: str,
        to_status: str,
        *,
        idempotency_key: str,
        reason: str,
        actor: str = "engine",
        updates: dict[str, Any] | None = None,
        lease_token: str | None = None,
    ) -> dict[str, Any] | None:
        """Advance ``task_id`` through ``TaskOrchestrator`` when the transition is legal from its current state."""
        cur = self.store.get_task(task_id)
        if cur is None or cur["status"] == to_status:
            return cur
        return self.task_orchestrator.transition(
            task_id,
            to_status,
            idempotency_key=idempotency_key,
            reason=reason,
            actor=actor,
            updates=updates,
            lease_token=lease_token,
        )

    async def _execute_phase(
        self,
        project: ProjectConfig,
        phase: PhaseDefinition,
        plan_id: str,
        base_branch: str,
        dependencies_merged: bool = True,
    ) -> dict[str, Any]:
        """Execute a single phase from worktree preparation through delivery and release."""
        if phase.branch.strip().lower() in ("main", "master"):
            raise ValueError(f"Hard guard violation: phase '{phase.id}' cannot target protected branch '{phase.branch}'.")

        wt_dir = WORKTREE_ROOT / phase.id.replace("/", "_").replace("\\", "_")
        active_runner_name = "unknown"
        t0 = time.time()
        self._reviewer_wait_parks.discard(phase.id)

        # Ensure a durable pipeline task + frozen requirement contract + lease exist before any worktree/push (AGENT_PIPELINE §3.1)
        pipeline_task, pipeline_contract = self._ensure_pipeline_task(project, phase, plan_id)
        task_id = str(pipeline_task["id"])
        lease_token = self.task_orchestrator.acquire_lease(task_id, lease_seconds=self._lease_seconds)
        self._lease_lost_error = None
        worker_tid = threading.get_ident()
        phase_loop = self._loop

        def _on_lease_lost(exc: BaseException) -> None:
            self._lease_lost_error = exc
            stop_runner_process(worker_tid)
            if phase_loop is not None and self._phase_task is not None:
                try:
                    phase_loop.call_soon_threadsafe(self._phase_task.cancel)
                except RuntimeError:
                    pass

        try:
            # Step 1: Prepare worktree
            self.store.update_phase(phase.id, status="preparing_worktree")
            self.events.emit(Event(
                kind="phase.started",
                plain_text=f"Preparing worktree for {phase.title} on branch {phase.branch} (base: {base_branch}).",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))

            self.task_orchestrator.verify_lease(task_id, lease_token)
            try:
                self.vcs.prepare_worktree(project.local_path, wt_dir, phase.branch, base_branch=base_branch)
            except Exception as e:
                self._park_phase(project.id, phase, reason=f"Worktree creation failed: {e}", next_step="Inspect repo / disk")
                return {"phase_id": phase.id, "title": phase.title, "runner": "none", "status": "PARKED", "detail": str(e)}
            if pipeline_task["status"] == "BLOCKED" and pipeline_task.get("block_reason") == "owner_pause":
                pipeline_task = self.task_orchestrator.resume_from_blocked(
                    task_id,
                    restart_to_queued=True,
                    actor="engine",
                    idempotency_key=f"owner-resume:{task_id}:{self._task_transition_epoch(task_id)}",
                    lease_token=lease_token,
                )
            with LeaseHeartbeat(
                self.task_orchestrator,
                task_id,
                lease_token,
                lease_seconds=self._lease_seconds,
                interval_seconds=self._lease_heartbeat_interval,
                on_lease_lost=_on_lease_lost,
            ):
                if phase.id in self._refresh_from_main:
                    # Inside the lease and the pause handler: Pause during the conflict fix checkpoints as usual.
                    self._refresh_from_main.discard(phase.id)
                    await self._refresh_branch_from_main(
                        project, phase, wt_dir, task_id=task_id, lease_token=lease_token
                    )
                if self.is_stop_flag_present():
                    return self._park_for_stop_flag(project, phase)
                return await self._execute_phase_leased(
                    project=project,
                    phase=phase,
                    plan_id=plan_id,
                    base_branch=base_branch,
                    dependencies_merged=dependencies_merged,
                    wt_dir=wt_dir,
                    pipeline_task=pipeline_task,
                    pipeline_contract=pipeline_contract,
                    lease_token=lease_token,
                )
        except asyncio.CancelledError:
            if self._lease_lost_error is not None:
                lost_err = self._lease_lost_error
                self._lease_lost_error = None
                if isinstance(lost_err, LeaseConflictError):
                    raise lost_err
                raise LeaseConflictError(str(lost_err)) from lost_err
            if not self._pause_requested:
                raise
            reset_runner_stop(threading.get_ident())
            try:
                # Pause can land mid conflict fix: undo an unfinished merge so no conflict markers are saved.
                if self.vcs.has_unresolved_merge(wt_dir):
                    self.vcs.abort_merge(wt_dir)
            except Exception:
                logger.exception("Could not undo an unfinished merge before the pause checkpoint for %s", phase.id)
            try:
                self.task_orchestrator.verify_lease(task_id, lease_token)
                self.vcs.create_checkpoint_commit_and_push(wt_dir, phase.branch, f"nightshift: checkpoint {phase.id} owner pause")
            except LeaseConflictError:
                raise
            except Exception:
                logger.exception("Pause checkpoint failed for %s", phase.id)
            current = self.store.get_task(task_id)
            if current and current["status"] != "BLOCKED":
                self._safe_task_transition(task_id, "BLOCKED", idempotency_key=f"owner-pause:{task_id}:{self._task_transition_epoch(task_id)}", reason="owner_pause", lease_token=lease_token,
                                           updates={"blocked_from_status": current["status"], "block_reason": "owner_pause",
                                                    "block_detail": str((self.store.get_phase(phase.id) or {}).get("status") or "")})
            self._pause_reason = "owner_pause"
            self.store.update_phase(phase.id, status="paused")
            return {"phase_id": phase.id, "title": phase.title, "runner": active_runner_name, "status": "PAUSED", "detail": "owner_pause"}
        finally:
            self.task_orchestrator.release_lease(task_id, lease_token)

    async def _execute_phase_leased(
        self,
        *,
        project: ProjectConfig,
        phase: PhaseDefinition,
        plan_id: str,
        base_branch: str,
        dependencies_merged: bool,
        wt_dir: Path,
        pipeline_task: dict[str, Any],
        pipeline_contract: dict[str, Any],
        lease_token: str,
    ) -> dict[str, Any]:
        """Execute a single phase while holding a fenced task lease."""
        task_id = str(pipeline_task["id"])
        active_runner_name = "unknown"
        t0 = time.time()
        phase_clock = SleepClock()
        contract_allowed_globs = json.loads(str(pipeline_contract.get("allowed_globs_json") or "[]"))
        contract_forbidden_globs = json.loads(str(pipeline_contract.get("forbidden_globs_json") or "[]"))

        guardrail_header = build_guardrail_header(phase.branch, project.ui_contract or "")

        # Step 2: Reconcile PR state via durable outbox before implementation (AGENT_PIPELINE §4)
        def _active_prs_for_branch() -> list[dict[str, Any]]:
            prs = self.vcs.list_prs_for_branch(project.repo, phase.branch)
            filtered: list[dict[str, Any]] = []
            for pr in prs:
                if str(pr.get("state", "")).upper() == "MERGED":
                    m_sha = str((pr.get("mergeCommit") or {}).get("oid") or "")
                    if m_sha and self.vcs.find_merged_pr(project.repo, f"nightshift/revert-{m_sha}"):
                        continue
                filtered.append(pr)
            return filtered

        pr_reconcile = self.task_orchestrator.reconcile_pr_create(
            task_id=task_id,
            branch=phase.branch,
            lease_token=lease_token,
            pr_list_lookup=_active_prs_for_branch,
        )
        pr_op_key = str(pr_reconcile.data.get("op_key") or f"pr_create:{task_id}:{phase.branch}")
        pr_number: int | None = None
        pr_url: str | None = None

        if pr_reconcile.action == "blocked":
            block_reason = str(pr_reconcile.data.get("block_reason") or "pr_reconcile_blocked")
            self._safe_task_transition(
                task_id,
                "BLOCKED",
                idempotency_key=f"pr-reconcile-blocked:{task_id}:{block_reason}:{self._task_transition_epoch(task_id)}",
                reason=pr_reconcile.detail,
                updates={"block_reason": block_reason, "block_detail": pr_reconcile.detail},
                lease_token=lease_token,
            )
            self._park_phase(project.id, phase, reason=pr_reconcile.detail, next_step="Inspect existing PR state on GitHub")
            return {"phase_id": phase.id, "title": phase.title, "runner": "none", "status": "PARKED", "detail": pr_reconcile.detail}

        if pr_reconcile.action == "adopted_merged_pr":
            merged_pr = dict(pr_reconcile.data)
            return self._finish_merged_delivery(project, phase, merged_pr, "none", lease_token=lease_token)

        existing_pr = pr_reconcile.data if pr_reconcile.action == "adopted_open_pr" else self.vcs.find_open_pr(project.repo, phase.branch)

        if existing_pr:
            pr_number = int(existing_pr["number"])
            pr_url = str(existing_pr["url"])
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "QUEUED":
                self._safe_task_transition(
                    task_id,
                    "RUNNING",
                    idempotency_key=f"adopt-open-pr-run:{task_id}:{pr_number}:{self._task_transition_epoch(task_id)}",
                    reason=f"Adopting open PR #{pr_number}",
                    lease_token=lease_token,
                )
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "RUNNING":
                self._safe_task_transition(
                    task_id,
                    "VERIFYING",
                    idempotency_key=f"adopt-open-pr-verify:{task_id}:{pr_number}:{self._task_transition_epoch(task_id)}",
                    reason=f"Resumed open PR #{pr_number} at CI watch",
                    updates={"pr_number": pr_number, "head_sha": existing_pr.get("headRefOid")},
                    lease_token=lease_token,
                )
            elif cur_task and cur_task["status"] == "BLOCKED":
                # A task parked earlier stays BLOCKED. Resuming at CI watch re-runs every check, so move
                # it back to VERIFYING; otherwise the live steps keep showing the old step as Failed.
                self._safe_task_transition(
                    task_id,
                    "VERIFYING",
                    idempotency_key=f"adopt-open-pr-unblock:{task_id}:{pr_number}:{self._task_transition_epoch(task_id)}",
                    reason=f"Resumed parked PR #{pr_number} at CI watch",
                    updates={"pr_number": pr_number, "head_sha": existing_pr.get("headRefOid")},
                    lease_token=lease_token,
                )
                ensure_review_fix_extra_rounds_on_resume(self.store, task_id)
            self.store.update_phase(phase.id, status="watching_ci", pr_number=pr_number)
            self.events.emit(Event(
                kind="phase.resumed",
                plain_text=f"PR #{pr_number} already open for {phase.branch} -> skipping implementation, resuming at CI watch.",
                phase_id=phase.id,
            ))
        else:
            # Implementation ladder loop with mid-phase handoff & fast switch-back
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "QUEUED":
                self._safe_task_transition(
                    task_id,
                    "RUNNING",
                    idempotency_key=f"start-running:{task_id}:{self._task_transition_epoch(task_id)}",
                    reason=f"Lease acquired and worktree ready for {phase.title}",
                    lease_token=lease_token,
                )
            self.store.update_phase(phase.id, status="implementing")
            self.events.emit(Event(
                kind="phase.implementing",
                plain_text=f"Starting implementation of {phase.title}.",
                phase_id=phase.id,
            ))

            prompt_path = wt_dir / ".nightshift_prompt.md"
            prompt_body = guardrail_header + phase.prompt
            if (wt_dir / ".git").exists():
                ensure_worktree_git_excluded(wt_dir)
            repomix_state = self.store.get_token_tool_state("repomix")
            if repomix_state and bool(repomix_state.get("enabled", 0)):
                tm = ToolManager(store=self.store)
                rm_res = RepomixAdapter(tm).generate_repo_map(wt_dir)
                if rm_res.ok and rm_res.content:
                    prompt_body = RepomixAdapter.inject_into_prompt(prompt_body, rm_res.content)
                elif rm_res.warning:
                    self.events.emit(Event(
                        kind="token_optimizer.warning",
                        plain_text=rm_res.warning,
                        level="warn",
                        phase_id=phase.id,
                    ))
            prompt_body = append_lessons(
                prompt_body, store=self.store, events=self.events, phase_id=phase.id,
                task_id=task_id, stage="implement",
                context=lambda: {"project_id": project.id, "paths": contract_allowed_globs},
            )
            prompt_path.write_text(prompt_body, encoding="utf-8")

            implement_attempts = 0
            cooldown_waits = 0
            cooldown_attempt: str | None = None
            diff_guard_retries = 0
            delivered = False
            pending_choice = None

            while implement_attempts < self.scheduler.max_implement_attempts:
                if self.is_stop_flag_present():
                    return self._park_for_stop_flag(project, phase, active_runner_name)
                if not self.scheduler.has_run_budget_remaining():
                    self._park_phase(
                        project.id,
                        phase,
                        reason="Runaway protection: max AI invocations per run reached",
                        next_step="Review run logs and resume next night",
                    )
                    return {
                        "phase_id": phase.id,
                        "title": phase.title,
                        "runner": active_runner_name,
                        "status": "PARKED",
                        "detail": "Max AI invocations per run reached",
                    }

                implement_attempts += 1
                self.store.update_phase(phase.id, attempt=implement_attempts)
                task_risk_class = str(
                    (self.store.get_task(task_id) or pipeline_task).get("risk_class")
                    or pipeline_contract.get("risk_class")
                    or "business_logic"
                )
                allowed_coder_engines = (
                    set(self.runners.keys())
                    if (self._restrict_to_registered_runners and self.runners)
                    else None
                )

                if pending_choice is not None:
                    pending_budget = self.economics.check_hard_budgets(
                        task_id=task_id,
                        role="coder",
                        engine_id=pending_choice.engine,
                    )
                    if not pending_budget.allowed:
                        pending_choice = None

                if pending_choice is None:
                    self.scheduler.last_route_decision = None
                    self.scheduler.last_cooldown_excluded = frozenset()
                choice = pending_choice or self.scheduler.select_engine(
                    phase_id=phase.id,
                    step_kind="implement",
                    current_engine=active_runner_name if active_runner_name != "unknown" else None,
                    task_id=task_id,
                    risk_class=task_risk_class,
                    role="coder",
                    allowed_engines=allowed_coder_engines,
                    enforce_pipeline_safeguards=True,
                )
                pending_choice = None
                if choice and cooldown_attempt:
                    self.recovery.finish(cooldown_attempt, "VERIFIED", method="engine_eligible_after_wait", evidence=choice.engine)
                    cooldown_attempt = None
                if not choice:
                    if cooldown_attempt:
                        self.recovery.finish(cooldown_attempt, "FAILED", evidence="still no eligible engine after the wait")
                        cooldown_attempt = None
                    # All engines exhausted, blocked by safeguards, or cooling down. Only a cooldown on an engine
                    # that could otherwise do this step is worth waiting for; settings and budgets park at once.
                    earliest = self._eligible_cooldown_reset(allowed_coder_engines)
                    earliest_str = earliest.strftime("%H:%M UTC") if earliest else "soon"
                    wait_s = (earliest - datetime.now(timezone.utc)).total_seconds() if earliest else 0.0
                    # Capacity, not a failure (stop audit M2): wait out the cooldown and carry on.
                    if earliest and 0 < wait_s <= self._max_cooldown_wait_seconds and cooldown_waits < self._max_cooldown_waits:
                        cooldown_waits += 1
                        implement_attempts -= 1  # waiting is not a coding attempt
                        self.events.emit(Event(
                            kind="quota.waiting",
                            plain_text=f"Every eligible engine is cooling down. Waiting until {earliest_str}, then continuing {phase.title}.",
                            phase_id=phase.id,
                        ))
                        cooldown_attempt = self.recovery.begin(
                            "M2_wait_for_cooldown", "wait_for_engine_reset", category="quota", value="quota.waiting",
                            excerpt=f"waiting until {earliest_str}", project_id=project.id, phase_id=phase.id,
                            idempotency_key=f"cooldown:{phase.id}:{pipeline_task['id']}:{cooldown_waits}:{earliest_str}:{uuid.uuid4().hex}",
                        )
                        try:
                            waited = await self._wait_interruptible(wait_s + 30)
                        except BaseException:
                            # A pause cancels the phase task, so the wait raises instead of returning False.
                            self.recovery.finish(cooldown_attempt, "INCONCLUSIVE", evidence="wait cancelled by pause or stop")
                            cooldown_attempt = None
                            raise
                        if not waited:
                            self.recovery.finish(cooldown_attempt, "INCONCLUSIVE", evidence="wait ended by stop or pause")
                            cooldown_attempt = None
                            if self.is_stop_flag_present():
                                return self._park_for_stop_flag(project, phase)
                        if waited:
                            continue
                    route = getattr(self.scheduler, "last_route_decision", None)
                    blocker = str(getattr(route, "reason", "") or "").strip()
                    detail = blocker or f"cooldown, budget, or routing safeguard; earliest reset {earliest_str}"
                    self.events.emit(Event(
                        kind="quota.exhausted",
                        plain_text=f"No eligible engine available: {detail}.",
                        phase_id=phase.id,
                    ))
                    self._park_phase(project.id, phase, reason=f"No eligible engine available: {detail}", next_step="Check budget caps, free-only mode, or the engine ladder, then resume")
                    return {"phase_id": phase.id, "title": phase.title, "runner": "none", "status": "PARKED", "detail": f"No eligible engine available: {detail}"}

                active_runner_name = choice.engine
                runner_obj = self.runners.get(active_runner_name) or self._resolve_runner(active_runner_name)
                if not runner_obj:
                    raise RuntimeError(f"No runner available for engine '{active_runner_name}'")

                # Record step in SQLite before execution
                step_id = self.store.record_step(phase.id, "implement", active_runner_name)
                self.scheduler.record_invocation()
                self.store.increment_task_counter(task_id, "attempt_count")
                self.store.record_task_contributing_provider(
                    str(pipeline_task["id"]),
                    provider_for_engine(active_runner_name),
                )

                self.events.emit(Event(
                    kind="runner.invoked",
                    plain_text=f"Dispatching {phase.title} attempt {implement_attempts} to {active_runner_name} (model: {choice.model or 'default'}; {choice.reason}).",
                    phase_id=phase.id,
                ))

                instruction = (
                    "Read and execute every instruction in .nightshift_prompt.md in the current directory. "
                    "When done, commit your work and push the branch. If GitHub is unreachable, commit locally: Night-Shift pushes the branch and opens the PR. "
                    "Write the pull request description to .nightshift/pr_body.md (not committed): what changed and why, "
                    "and a table that maps each requirement to the test that proves it. Night-Shift uses it as the PR description."
                )
                if implement_attempts > 1 and (wt_dir / ".nightshift" / "handoff.md").exists():
                    instruction += (
                        " HANDOFF NOTE: Read .nightshift/handoff.md for prior progress and any findings to fix."
                    )

                # Capture remote SHA BEFORE runner execution for accurate NO-OP detection
                sha_before = self.vcs.remote_branch_sha(project.local_path, phase.branch)
                inv_timeout = self.scheduler.invocation_timeout_seconds(
                    phase.id, active_runner_name, min(phase.timeout_minutes, int(self.store.get_setting("guard.runnerTimeoutMinutes", "90") or "90")) * 60
                )
                attempt_t0 = active_time()
                try:
                    res = await runner_obj.run(
                        instruction,
                        wt_dir,
                        model=choice.model or None,
                        effort=choice.effort,
                        timeout_seconds=inv_timeout,
                    )
                    if self._pause_requested:
                        raise asyncio.CancelledError
                except asyncio.CancelledError:
                    if self._pause_requested:
                        self.store.increment_task_counter(task_id, "attempt_count", -1)
                        self.store.update_phase(phase.id, attempt=max(0, implement_attempts - 1))
                    raise
                attempt_wall_s = round(max(0.01, active_time() - attempt_t0), 3)

                if phase_clock.jumped():
                    self.logins.check_all(repo=project.repo, force=True)

                # Misconfigured CLI argument error -> mark misconfigured & skip without burning an attempt
                combined_err = f"{res.stdout}\n{res.stderr}".lower()
                if res.rc != 0 and any(
                    pat in combined_err
                    for pat in (
                        "cannot be used with",
                        "unexpected argument",
                        "unknown option",
                        "unrecognized arguments",
                        "invalid argument",
                        "error: found argument",
                        "unknown flag",
                    )
                ):
                    implement_attempts = max(0, implement_attempts - 1)
                    self.store.update_phase(phase.id, attempt=implement_attempts)
                    self.store.increment_task_counter(task_id, "attempt_count", -1)
                    self.scheduler.mark_engine_misconfigured(active_runner_name)
                    self.events.emit(
                        Event(
                            kind="runner.misconfigured",
                            plain_text=f"{active_runner_name} failed argument parsing and was marked misconfigured (not counted as an attempt).",
                            level="warn",
                            phase_id=phase.id,
                            payload={"engine": active_runner_name},
                        )
                    )
                    continue

                # Record A/B samples for enabled token optimizer tools (BLUEPRINT 5g)
                # Parse token usage from runner output
                raw_output = res.stdout if res.rc == 0 else res.stderr
                tokens_in, tokens_out = parse_cli_usage(raw_output)
                turns = 1
                retry_turns = 0
                success = res.rc == 0

                # Record A/B samples for all enabled tools
                tm = ToolManager(store=self.store)
                enabled_tools = []
                for spec in tm.list_specs():
                    if spec.catalogue_only:
                        continue
                    db_state = self.store.get_token_tool_state(spec.name)
                    if db_state and bool(db_state.get("enabled", 0)):
                        enabled_tools.append(spec.name)

                if enabled_tools:
                    for tool_name in enabled_tools:
                        self.store.record_token_ab_run(
                            tool=tool_name,
                            enabled=True,
                            phase_kind=phase.ladder if phase.ladder else "default",
                            engine=active_runner_name,
                            tokens_in=tokens_in,
                            tokens_out=tokens_out,
                            turns=turns,
                            retry_turns=retry_turns,
                            success=success,
                        )

                # Persist redacted raw log as a file (BLUEPRINT 5d)
                logs_dir = project.output_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                raw_log_path = logs_dir / f"{phase.id}_attempt_{implement_attempts}_{active_runner_name}.log"
                raw_log_content = redact_secrets(f"RC={res.rc}\n--- STDOUT ---\n{res.stdout}\n--- STDERR ---\n{res.stderr}\n")
                raw_log_path.write_text(raw_log_content, encoding="utf-8")

                # The agent may have committed without pushing (no GitHub from its sandbox):
                # push its commits and open the PR so its work is not mistaken for a NO-OP.
                if res.rc == 0:
                    self.task_orchestrator.verify_lease(task_id, lease_token)
                    delivered_locally, delivery_note = self.vcs.deliver_local_work(
                        project.repo,
                        wt_dir,
                        phase.branch,
                        title=phase.title,
                        body=agent_pr_body(wt_dir) or f"Opened by Night-Shift for phase {phase.id}: {phase.title}.",
                    )
                    if delivered_locally:
                        self.events.emit(Event(kind="runner.delivered", plain_text=delivery_note, phase_id=phase.id))

                # Verify deliverable (open PR or new commit pushed) & NO-OP check
                ok_deliv, deliv_reason = verify_deliverable(
                    self.vcs,
                    project.repo,
                    phase.branch,
                    previous_sha=sha_before,
                    local_repo=project.local_path,
                )

                # Run diff guards and re-estimate job size from actual diff (BLUEPRINT 5h, AGENT_PIPELINE §3)
                diff_text = self.vcs.get_diff(wt_dir)
                changed_files = self.vcs.list_changed_files(wt_dir)
                diff_entries = self.vcs.list_changed_entries(wt_dir)
                test_snapshots = self.vcs.get_test_file_snapshots(wt_dir, diff_entries)
                findings = check_diff_guards(
                    wt_dir,
                    changed_files,
                    diff_text,
                    diff_entries=diff_entries,
                    allowed_globs=contract_allowed_globs,
                    forbidden_globs=contract_forbidden_globs,
                    test_file_snapshots=test_snapshots,
                )
                effective_size = (
                    self.scheduler.router.estimate_job_size(phase.prompt, changed_files, diff_text)
                    if diff_text
                    else phase.size
                )
                if effective_size != phase.size:
                    self.store.update_phase(phase.id, size=effective_size)

                non_split_findings = [f for f in findings if f.guard != "governance_split_required"]
                for f in findings:
                    deferred_split = f.guard == "governance_split_required" and not non_split_findings
                    self.store.record_guard_result(
                        phase.id,
                        f.guard,
                        passed=deferred_split,
                        detail=(
                            "Combined feature+test PR deferred to MergeGate owner approval"
                            if deferred_split
                            else f.message
                        ),
                    )

                elapsed_min = max(0.01, phase_clock.elapsed() / 60.0)
                attempt_ok = bool(res.rc == 0 and ok_deliv and not non_split_findings)
                self.economics.record_ledger_event(
                    task_id=task_id,
                    role="coder",
                    engine_id=active_runner_name,
                    model=choice.model or active_runner_name,
                    risk_class=task_risk_class,
                    tokens_in=tokens_in or (len(prompt_body) // 4),
                    tokens_out=tokens_out or (len(raw_output or "") // 4),
                    wall_seconds=attempt_wall_s,
                    outcome="ok" if attempt_ok else "retry",
                )
                if attempt_ok:
                    delivered = True
                    self.store.update_step(step_id, rc=0, verified=1, detail=deliv_reason)
                    self.store.record_duration("implement", active_runner_name, phase_clock.elapsed())
                    self.store.update_engine_stats(active_runner_name, effective_size, success=True, minutes=elapsed_min)

                    # Evaluate A/B results for enabled tools (BLUEPRINT 5g)
                    ab = ABFramework(self.store, self.events)
                    tm = ToolManager(store=self.store)
                    for spec in tm.list_specs():
                        if spec.catalogue_only:
                            continue
                        db_state = self.store.get_token_tool_state(spec.name)
                        if db_state and bool(db_state.get("enabled", 0)):
                            ab.evaluate_and_apply(spec.name, phase.ladder if phase.ladder else "default")

                    self.events.emit(Event(
                        kind="runner.completed",
                        plain_text=f"{active_runner_name} delivered {phase.title}: {deliv_reason}",
                        phase_id=phase.id,
                        raw_path=str(raw_log_path),
                    ))
                    break

                # Failure, diff-guard finding, or quota exhaustion -> self-heal / mid-phase handoff
                self.store.update_engine_stats(active_runner_name, effective_size, success=False, minutes=elapsed_min)
                failure_reason = "Diff guard failed: " + "; ".join(f.message for f in non_split_findings) if non_split_findings else deliv_reason if not ok_deliv else res.stderr[:200]
                self.store.update_step(step_id, rc=res.rc, verified=0, detail=failure_reason)
                if self.is_stop_flag_present():
                    return self._park_for_stop_flag(project, phase, active_runner_name)
                if non_split_findings:
                    diff_guard_retries += 1
                    findings_summary = "\n".join(f"- [{f.guard}] {f.message}" for f in non_split_findings)
                    prompt_path.write_text(
                        append_lessons(
                            guardrail_header + phase.prompt + f"\n\nDIFF GUARD FINDINGS TO FIX:\n{findings_summary}\n",
                            store=self.store, events=self.events, phase_id=phase.id, task_id=task_id,
                            stage="implement", context=lambda: {"project_id": project.id, "paths": changed_files},
                        ),
                        encoding="utf-8",
                    )
                    if diff_guard_retries < 2:
                        pending_choice = choice
                        continue

                # Look for next engine to hand off to
                next_choice = self.scheduler.select_engine(
                    phase_id=phase.id,
                    step_kind="implement",
                    current_engine=active_runner_name,
                    exclude_engines={active_runner_name},
                    task_id=task_id,
                    risk_class=task_risk_class,
                    role="coder",
                    allowed_engines=allowed_coder_engines,
                    enforce_pipeline_safeguards=True,
                )
                pending_choice = next_choice
                next_engine = next_choice.engine if next_choice else "none"

                self.scheduler.create_mid_phase_handoff(
                    vcs=self.vcs,
                    worktree_dir=wt_dir,
                    phase_id=phase.id,
                    phase_title=phase.title,
                    from_engine=active_runner_name,
                    to_engine=next_engine,
                    reason=failure_reason,
                    last_error=res.stderr or res.stdout,
                    branch=phase.branch,
                )
                self.events.emit(Event(
                    kind="phase.handoff",
                    plain_text=f"{active_runner_name} exhausted/failed on {phase.title}; handed off to {next_engine}.",
                    phase_id=phase.id,
                    raw_path=str(raw_log_path),
                ))

            if not delivered:
                self._park_phase(project.id, phase, reason="Exhausted implementer attempts without valid delivery", next_step="Manual inspection")
                return {"phase_id": phase.id, "title": phase.title, "runner": active_runner_name, "status": "PARKED", "detail": "Exhausted implementer attempts"}

            pr_info = self.vcs.find_open_pr(project.repo, phase.branch)
            if not pr_info:
                self._park_phase(project.id, phase, reason="No open PR found after implementation delivery", next_step="Open PR manually")
                return {"phase_id": phase.id, "title": phase.title, "runner": active_runner_name, "status": "PARKED", "detail": "No open PR found"}
            pr_number = int(pr_info["number"])
            pr_url = str(pr_info["url"])
            existing_pr_op = self.store.get_remote_operation(pr_op_key)
            if existing_pr_op is None or str(existing_pr_op.get("status") or "") != "succeeded":
                self.task_orchestrator.complete_remote_operation(
                    pr_op_key,
                    status="succeeded",
                    result=dict(pr_info),
                    lease_token=lease_token,
                )
            self.store.update_phase(phase.id, pr_number=pr_number)
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "RUNNING":
                self._safe_task_transition(
                    task_id,
                    "VERIFYING",
                    idempotency_key=f"delivered-pr:{task_id}:{pr_number}:{pr_info.get('headRefOid') or ''}:{self._task_transition_epoch(task_id)}",
                    reason=f"Verified deliverable PR #{pr_number}",
                    updates={"pr_number": pr_number, "head_sha": pr_info.get("headRefOid")},
                    lease_token=lease_token,
                )

        # Check resumed PRs before CI and check the final head again after fixes.
        def park_on_diff_guard() -> dict[str, Any] | None:
            cur_diff = self.vcs.get_diff(wt_dir)
            cur_files = self.vcs.list_changed_files(wt_dir)
            cur_entries = self.vcs.list_changed_entries(wt_dir)
            cur_snapshots = self.vcs.get_test_file_snapshots(wt_dir, cur_entries)
            findings = check_diff_guards(
                wt_dir,
                cur_files,
                cur_diff,
                diff_entries=cur_entries,
                allowed_globs=contract_allowed_globs,
                forbidden_globs=contract_forbidden_globs,
                test_file_snapshots=cur_snapshots,
            )
            non_split_findings = [f for f in findings if f.guard != "governance_split_required"]
            if not non_split_findings:
                return None
            for finding in non_split_findings:
                self.store.record_guard_result(phase.id, finding.guard, passed=False, detail=finding.message)
            reason = "Diff guard failed: " + "; ".join(f.message for f in non_split_findings)
            self._park_phase(project.id, phase, reason=reason, next_step="Fix the diff guard findings")
            return {"phase_id": phase.id, "title": phase.title, "runner": active_runner_name, "status": "PARKED", "detail": reason}

        guard_failure = park_on_diff_guard()
        if guard_failure:
            return guard_failure

        # The preferred reviewer already wrote to this branch: say so, keep the recorded contributors,
        # and carry on; another independent AI reviews instead (owner rule, 6 Dec 2026; issue #96).
        conflict = self._required_reviewer_conflict(task_id)
        if conflict:
            self.events.emit(Event(kind="routing.conflict", plain_text=conflict, phase_id=phase.id, level="warn"))

        if self.is_stop_flag_present():
            return self._park_for_stop_flag(project, phase, active_runner_name)

        # Step 3: CI Watch and Self-Healing Fix Loop
        self.store.update_phase(phase.id, status="watching_ci")
        diff_text = self.vcs.get_diff(wt_dir)
        changed_files = self.vcs.list_changed_files(wt_dir)
        risk = assess_diff_risk(changed_files, diff_text, critical_paths=project.critical_paths)

        def on_ci_status(s: str) -> None:
            self.store.update_phase(phase.id, status=s)

        def on_ci_observation(observations: list[Any]) -> None:
            # Display-only readings for the app, kept apart from the evidence the merge gate reads.
            for obs in observations:
                self.store.record_ci_observation(
                    task_id=task_id,
                    repo=project.repo,
                    head_sha=obs.head_sha,
                    job=obs.job,
                    status=obs.status,
                    observed_sha=obs.observed_sha,
                    provider=obs.provider,
                    details_url=obs.details_url,
                    build_id=obs.build_id,
                    note=obs.note,
                )

        cur_task_before_ci = self.store.get_task(task_id) or pipeline_task
        existing_contrib_providers = {
            provider_for_engine(p)
            for p in json.loads(str(cur_task_before_ci.get("contributing_providers_json") or "[]"))
            if p
        }

        ci_res: CiWatchResult = await self.ci_pipeline.watch_and_heal(
            repo=project.repo,
            local_repo=project.local_path,
            worktree_dir=wt_dir,
            phase_id=phase.id,
            phase_title=phase.title,
            branch=phase.branch,
            pr_number=pr_number,
            initial_engine=active_runner_name,
            risk=risk,
            max_retries=self.scheduler.max_ci_fix_rounds,
            guardrail_header=guardrail_header,
            on_status_change=on_ci_status,
            task_contract=pipeline_contract,
            contributing_providers=existing_contrib_providers,
            risk_class=str(cur_task_before_ci.get("risk_class") or pipeline_contract.get("risk_class") or "business_logic"),
            critical_paths=project.critical_paths,
            require_independent_reviewer=self.merge_gate.require_independent_reviewer,
            require_codex_review=bool(phase.require_codex_review),
            on_ci_observation=on_ci_observation,
            before_push=lambda: self.task_orchestrator.verify_lease(task_id, lease_token),
            should_stop=self.is_stop_flag_present,
        )

        for fixer_engine in ci_res.contributing_engines:
            self.store.record_task_contributing_provider(
                str(pipeline_task["id"]),
                provider_for_engine(fixer_engine),
            )

        if ci_res.effective_risk_class:
            cur_t = self.store.get_task(task_id)
            if cur_t and cur_t.get("risk_class") != ci_res.effective_risk_class:
                self.store.update_task_fields(task_id, lease_token=lease_token, risk_class=ci_res.effective_risk_class)

        if ci_res.review_result is not None and ci_res.checked_sha:
            rev = ci_res.review_result
            self.store.record_evidence(
                task_id=task_id,
                contract_sha256=str(pipeline_contract["contract_sha256"]),
                commit_sha=ci_res.checked_sha,
                kind="review",
                source=f"review:{rev.reviewer_engine or ci_res.reviewer_engine}",
                metadata={
                    "reviewer_engine": rev.reviewer_engine or ci_res.reviewer_engine,
                    "reviewer_provider": rev.reviewer_provider or ci_res.reviewer_provider,
                    "reviewer_tier": rev.reviewer_tier or ci_res.reviewer_tier,
                    "verdict": rev.verdict,
                    "summary": rev.summary,
                    "p1_count": len(rev.p1_findings),
                    "p2_count": len(rev.p2_findings),
                    "errors": list(rev.errors),
                },
                verified=bool(rev.valid and rev.verdict == "APPROVE" and not rev.p1_findings),
                rejection_reason="" if (rev.valid and rev.verdict == "APPROVE") else (ci_res.block_reason or "review_rejected"),
            )

        if not ci_res.passed:
            if ci_res.block_reason:
                cur_t = self.store.get_task(task_id)
                if cur_t and cur_t["status"] != "BLOCKED":
                    self._safe_task_transition(
                        task_id,
                        "BLOCKED",
                        idempotency_key=f"review-blocked:{task_id}:{ci_res.checked_sha or 'none'}:{ci_res.block_reason}:{self._task_transition_epoch(task_id)}",
                        reason=ci_res.detail,
                        updates={
                            "blocked_from_status": "REVIEWING" if cur_t["status"] == "REVIEWING" else "VERIFYING",
                            "head_sha": ci_res.checked_sha,
                            "block_reason": ci_res.block_reason,
                            "block_detail": ci_res.detail,
                            "next_step": ci_res.next_step or "Provide an eligible independent reviewer or resolve review findings",
                        },
                        lease_token=lease_token,
                    )
            if ci_res.stopped_by_flag or ci_res.detail == STOP_FLAG_REASON:
                return self._park_for_stop_flag(project, phase, ci_res.last_engine or active_runner_name)
            self._note_park_cause(phase, ci_res.block_reason or "")
            self._park_phase(project.id, phase, reason=ci_res.detail,
                             next_step=ci_res.next_step or "Fix remaining CI or review failure")
            return {"phase_id": phase.id, "title": phase.title, "runner": ci_res.last_engine, "status": "PARKED", "detail": ci_res.detail}

        # Step 3b: Authoritative CI & screenshot evidence integrity check (Amendment F / Phase 8d)
        expected_base_sha = ci_res.expected_base_sha or self.vcs.remote_branch_sha(project.local_path, "main")
        current_base_sha = self.vcs.remote_branch_sha(project.local_path, "main")
        if not ci_res.checked_sha:
            missing_sha_reason = "CI evidence rejected (missing_commit_sha): Could not determine verified PR head commit SHA."
            self.store.record_guard_result(phase.id, "evidence:missing_commit_sha", passed=False, detail=missing_sha_reason)
            self._park_phase(project.id, phase, reason=missing_sha_reason, next_step="Re-run CI on a verified PR head commit")
            return {
                "phase_id": phase.id,
                "title": phase.title,
                "runner": ci_res.last_engine,
                "status": "PARKED",
                "detail": missing_sha_reason,
            }

        if ci_res.checked_sha:
            observed_jobs = (
                list(ci_res.ci_jobs)
                if ci_res.ci_jobs
                else self.vcs.get_commit_ci_checks(project.repo, ci_res.checked_sha, branch=phase.branch)
            )
            observed_jobs = await self._wait_for_required_ci_jobs(project, phase, ci_res.checked_sha, observed_jobs)
            if self._ci_wait_interrupted:
                # The owner stopped the run while CI was still going: that is a stop, not a failed check.
                stop_reason = "Run stopped while CI was still running"
                self._note_park_cause(phase, "stopped_while_ci_running")
                self._park_phase(project.id, phase, reason=stop_reason, next_step="Start the run again")
                return {"phase_id": phase.id, "title": phase.title, "runner": ci_res.last_engine, "status": "PARKED", "detail": stop_reason}
            ci_ev = validate_ci_evidence(
                expected_commit_sha=ci_res.checked_sha,
                required_jobs=project.required_ci_jobs,
                observed_jobs=observed_jobs,
                required_artifacts_by_job=project.required_artifacts_by_job,
                expected_base_sha=expected_base_sha,
                current_base_sha=current_base_sha,
                min_gate_duration_s=project.min_gate_duration_seconds,
                min_build_duration_s=project.min_build_duration_seconds,
                gate_job_names=project.gate_job_names(),
            )
            persist_ci_evidence(
                self.store,
                task_id=task_id,
                contract_sha256=str(pipeline_contract["contract_sha256"]),
                commit_sha=ci_res.checked_sha,
                kind="ci_check",
                observed_jobs=observed_jobs,
                validation=ci_ev,
            )
            if not ci_ev.verified:
                ev_reason = f"CI evidence rejected ({ci_ev.rejection_reason}): {'; '.join(ci_ev.details)}"
                self.store.record_guard_result(phase.id, f"evidence:{ci_ev.rejection_reason}", passed=False, detail=ev_reason)
                self._safe_task_transition(
                    task_id,
                    "BLOCKED",
                    idempotency_key=f"ci-evidence-rejected:{task_id}:{ci_res.checked_sha}:{ci_ev.rejection_reason}:{self._task_transition_epoch(task_id)}",
                    reason=ev_reason,
                    updates={
                        "blocked_from_status": "VERIFYING",
                        "head_sha": ci_res.checked_sha,
                        "expected_base_sha": expected_base_sha,
                        "block_reason": ci_ev.rejection_reason,
                        "block_detail": ev_reason,
                        "next_step": "Re-run real CI checks on the exact head SHA with required artifacts",
                    },
                    lease_token=lease_token,
                )
                self._park_phase(
                    project.id,
                    phase,
                    reason=ev_reason,
                    next_step="Re-run real CI checks on the exact head SHA with required artifacts",
                )
                return {
                    "phase_id": phase.id,
                    "title": phase.title,
                    "runner": ci_res.last_engine,
                    "status": "PARKED",
                    "detail": ev_reason,
                }

            if project.screenshot_manifest_path:
                manifest_spec = project.screenshot_manifest_path
                producer_job_name = project.screenshot_job_name.strip()
                if not producer_job_name and "desktop-frontend" in project.required_ci_jobs:
                    producer_job_name = "desktop-frontend"

                producer_job = None
                if producer_job_name and ci_ev.job_results.get(producer_job_name) == (True, ""):
                    candidate_job = _select_observed_job(producer_job_name, observed_jobs, ci_res.checked_sha)
                    if (
                        candidate_job is not None
                        and candidate_job.commit_sha == ci_res.checked_sha
                        and (candidate_job.status or "").strip().lower() == "success"
                        and candidate_job.build_id
                    ):
                        producer_job = candidate_job

                shot_manifest_bytes = None
                shot_renderer = "playwright-mockbridge"
                if producer_job is None:
                    detail_msg = (
                        f"Configured screenshot producer job '{producer_job_name}' has no verified successful build on {ci_res.checked_sha[:7]}."
                        if producer_job_name
                        else "No screenshot_job_name configured and default 'desktop-frontend' is not in required_ci_jobs; cannot verify screenshot producer build."
                    )
                    shot_ev = EvidenceValidationResult(
                        verified=False,
                        rejection_reason="missing_screenshot_producer_job",
                        details=[detail_msg],
                    )
                    expected_shot_build = ""
                else:
                    expected_shot_build = producer_job.build_id
                    shot_stage_dir = Path(tempfile.mkdtemp(prefix="nightshift-screenshots-"))
                    try:
                        downloaded_manifest, dl_err = self.vcs.download_job_screenshot_evidence(
                            project.repo,
                            producer_job,
                            manifest_spec,
                            shot_stage_dir,
                        )
                        if downloaded_manifest is None:
                            shot_ev = EvidenceValidationResult(
                                verified=False,
                                rejection_reason="missing_screenshot_manifest",
                                details=[dl_err or f"Failed to retrieve screenshot manifest from build '{expected_shot_build}'."],
                            )
                        else:
                            try:
                                parsed_shot = json.loads(downloaded_manifest.read_text(encoding="utf-8"))
                                if isinstance(parsed_shot, dict):
                                    r_val = str(parsed_shot.get("renderer") or parsed_shot.get("controlled_renderer") or "").strip()
                                    if r_val:
                                        shot_renderer = r_val
                            except Exception:
                                pass
                            try:
                                shot_manifest_bytes = downloaded_manifest.read_bytes()
                            except OSError:
                                pass
                            shot_ev = validate_screenshot_manifest(
                                downloaded_manifest,
                                expected_commit_sha=ci_res.checked_sha,
                                expected_build_id=expected_shot_build,
                                screenshots_root=downloaded_manifest.parent,
                            )
                    finally:
                        shutil.rmtree(shot_stage_dir, ignore_errors=True)
                persist_screenshot_evidence(
                    self.store,
                    task_id=task_id,
                    contract_sha256=str(pipeline_contract["contract_sha256"]),
                    commit_sha=ci_res.checked_sha,
                    manifest_path=Path(manifest_spec),
                    validation=shot_ev,
                    build_id=expected_shot_build,
                    renderer=shot_renderer,
                )
                if shot_ev.verified:
                    try:
                        job_name_for_project(project)
                    except RerunError:
                        pass
                    else:
                        with timed_activity(self.events, "ci_rerun", phase_id=phase.id, task_id=task_id, engine=ci_res.last_engine):
                            await asyncio.to_thread(
                                rerun_ui_contract, self.store, project, phase.id, ci_res.checked_sha, shot_manifest_bytes
                            )
                if not shot_ev.verified:
                    shot_reason = f"Screenshot manifest rejected ({shot_ev.rejection_reason}): {'; '.join(shot_ev.details)}"
                    self.store.record_guard_result(phase.id, f"screenshot:{shot_ev.rejection_reason}", passed=False, detail=shot_reason)
                    self._safe_task_transition(
                        task_id,
                        "BLOCKED",
                        idempotency_key=f"screenshot-rejected:{task_id}:{ci_res.checked_sha}:{shot_ev.rejection_reason}:{self._task_transition_epoch(task_id)}",
                        reason=shot_reason,
                        updates={
                            "blocked_from_status": "VERIFYING",
                            "head_sha": ci_res.checked_sha,
                            "expected_base_sha": expected_base_sha,
                            "block_reason": shot_ev.rejection_reason,
                            "block_detail": shot_reason,
                            "next_step": "Regenerate verified screenshots and screenshot-manifest.json on CI",
                        },
                        lease_token=lease_token,
                    )
                    self._park_phase(
                        project.id,
                        phase,
                        reason=shot_reason,
                        next_step="Regenerate verified screenshots and screenshot-manifest.json on CI",
                    )
                    return {
                        "phase_id": phase.id,
                        "title": phase.title,
                        "runner": ci_res.last_engine,
                        "status": "PARKED",
                        "detail": shot_reason,
                    }

            task_updates: dict[str, Any] = {
                "head_sha": ci_res.checked_sha,
                "pr_number": pr_number,
                "expected_base_sha": expected_base_sha,
            }
            if ci_res.reviewer_provider:
                task_updates["review_sha"] = ci_res.checked_sha
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "VERIFYING":
                self._safe_task_transition(
                    task_id,
                    "REVIEWING",
                    idempotency_key=f"ci-verified:{task_id}:{ci_res.checked_sha}:{self._task_transition_epoch(task_id)}",
                    reason=f"CI and diff guards passed on {ci_res.checked_sha[:7]}",
                    updates=task_updates,
                    lease_token=lease_token,
                )
            else:
                self.store.update_task_fields(task_id, lease_token=lease_token, **task_updates)

        guard_failure = park_on_diff_guard()
        if guard_failure:
            return guard_failure

        detail = f"PR #{pr_number} green ({pr_url})"
        if ci_res.flaky:
            detail += " [flaky test resolved]"

        # Step 4: Merge PR if auto_merge is enabled (verify exact head SHA match + single MergeGate chokepoint)
        if self.is_stop_flag_present():
            return self._park_for_stop_flag(project, phase, ci_res.last_engine or active_runner_name)
        if phase.auto_merge and not dependencies_merged:
            reason = "Waiting for dependencies to merge before merging this PR"
            self._note_park_cause(phase, "dependencies_unmerged")
            self._park_phase(project.id, phase, reason=reason, next_step="Merge dependencies and resume")
            return {"phase_id": phase.id, "title": phase.title, "runner": ci_res.last_engine, "status": "PARKED", "detail": reason}

        if phase.auto_merge:
            latest_pr = self.vcs.find_open_pr(project.repo, phase.branch)
            if (
                not ci_res.checked_sha or not latest_pr or not latest_pr.get("headRefOid")
                or str(latest_pr["headRefOid"]) != ci_res.checked_sha
            ):
                mismatch_reason = (
                    f"Hard guard: PR #{pr_number} head SHA changed after CI passed "
                    f"(checked {str(ci_res.checked_sha)[:7]}, now {str((latest_pr or {}).get('headRefOid'))[:7]})."
                )
                self.store.record_guard_result(phase.id, "exact_head_sha", passed=False, detail=mismatch_reason)
                self._park_phase(project.id, phase, reason=mismatch_reason, next_step="Re-run CI on the latest head commit")
                return {
                    "phase_id": phase.id,
                    "title": phase.title,
                    "runner": ci_res.last_engine,
                    "status": "PARKED",
                    "detail": mismatch_reason,
                }

            # Mandatory single MergeGate chokepoint (AGENT_PIPELINE §1, §3)
            fresh_task = self.store.get_task(str(pipeline_task["id"])) or pipeline_task
            fresh_contract = self.store.get_task_contract(str(fresh_task["contract_id"])) or pipeline_contract
            final_diff = self.vcs.get_diff(wt_dir)
            final_entries = self.vcs.list_changed_entries(wt_dir)
            final_snapshots = self.vcs.get_test_file_snapshots(wt_dir, final_entries)
            auth = self.merge_gate.authorize_merge(
                task=fresh_task,
                contract=fresh_contract,
                head_sha=ci_res.checked_sha,
                expected_base_sha=fresh_task.get("expected_base_sha") or expected_base_sha,
                current_base_sha=self.vcs.remote_branch_sha(project.local_path, "main"),
                diff_entries=final_entries,
                diff_content=final_diff,
                test_file_snapshots=final_snapshots,
                evidence_records=self.store.list_evidence_records(task_id, commit_sha=ci_res.checked_sha),
                required_ci_jobs=project.required_ci_jobs,
                require_screenshot_evidence=bool(project.screenshot_manifest_path),
                require_review_evidence=True,
                reviewer_provider=ci_res.reviewer_provider or None,
                reviewer_engine=ci_res.reviewer_engine or None,
                reviewer_tier=ci_res.reviewer_tier or None,
                critical_paths=project.critical_paths,
                require_codex_review=phase.require_codex_review,
            )
            if auth.effective_risk_class and fresh_task.get("risk_class") != auth.effective_risk_class:
                self.store.update_task_fields(task_id, lease_token=lease_token, risk_class=auth.effective_risk_class)
            if not auth.allowed:
                self.store.record_guard_result(
                    phase.id,
                    f"merge_gate:{auth.block_reason or 'blocked'}",
                    passed=False,
                    detail=auth.reason,
                )
                next_action = (
                    "Owner review and approval required before merge"
                    if auth.block_reason == "awaiting_owner_approval"
                    else (
                        "Approve combined feature + test PR in Needs your attention"
                        if auth.block_reason == "awaiting_combined_governance_approval"
                        else "Resolve MergeGate finding and re-verify"
                    )
                )
                cur_task = self.store.get_task(task_id)
                if cur_task and cur_task["status"] != "BLOCKED":
                    self._safe_task_transition(
                        task_id,
                        "BLOCKED",
                        idempotency_key=f"merge-gate-blocked:{task_id}:{ci_res.checked_sha}:{auth.block_reason}:{self._task_transition_epoch(task_id)}",
                        reason=auth.reason,
                        updates={
                            "blocked_from_status": "REVIEWING",
                            "head_sha": ci_res.checked_sha,
                            "block_reason": auth.block_reason,
                            "block_detail": auth.reason,
                            "next_step": next_action,
                        },
                        lease_token=lease_token,
                    )
                else:
                    self.store.update_task_fields(
                        task_id,
                        lease_token=lease_token,
                        blocked_from_status="REVIEWING",
                        head_sha=ci_res.checked_sha,
                        block_reason=auth.block_reason,
                        block_detail=auth.reason,
                        next_step=next_action,
                    )
                self._note_park_cause(phase, auth.block_reason or "")
                self._park_phase(project.id, phase, reason=auth.reason, next_step=next_action)
                return {
                    "phase_id": phase.id,
                    "title": phase.title,
                    "runner": ci_res.last_engine,
                    "status": "PARKED",
                    "detail": auth.reason,
                }

            self.store.record_guard_result(phase.id, "merge_gate", passed=True, detail=auth.reason)
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "REVIEWING":
                self._safe_task_transition(
                    task_id,
                    "APPROVED",
                    idempotency_key=f"merge-approved:{task_id}:{ci_res.checked_sha}:{self._task_transition_epoch(task_id)}",
                    reason=auth.reason,
                    updates={"approved_sha": ci_res.checked_sha},
                    lease_token=lease_token,
                )

            # Durable merge outbox reconciliation (AGENT_PIPELINE §4)
            merge_reconcile = self.task_orchestrator.reconcile_merge_outcome(
                task_id=task_id,
                pr_number=pr_number,
                approved_sha=ci_res.checked_sha,
                lease_token=lease_token,
                pr_state_lookup=lambda: self.vcs.get_pr_state(project.repo, pr_number),
                expected_base_sha=fresh_task.get("expected_base_sha"),
                current_base_sha=self.vcs.remote_branch_sha(project.local_path, "main"),
            )
            if merge_reconcile.action == "base_moved":
                self._safe_task_transition(
                    task_id,
                    "VERIFYING",
                    idempotency_key=f"base-moved:{task_id}:{ci_res.checked_sha}:{merge_reconcile.data.get('current_base_sha', '')}:{self._task_transition_epoch(task_id)}",
                    reason=merge_reconcile.detail,
                    lease_token=lease_token,
                )
                self._park_phase(project.id, phase, reason=merge_reconcile.detail, next_step="Update branch from main and re-verify")
                return {"phase_id": phase.id, "title": phase.title, "runner": ci_res.last_engine, "status": "PARKED", "detail": merge_reconcile.detail}

            if merge_reconcile.action == "blocked":
                block_reason = str(merge_reconcile.data.get("block_reason") or "ambiguous_remote_operation")
                self._safe_task_transition(
                    task_id,
                    "BLOCKED",
                    idempotency_key=f"merge-reconcile-blocked:{task_id}:{ci_res.checked_sha}:{block_reason}:{self._task_transition_epoch(task_id)}",
                    reason=merge_reconcile.detail,
                    updates={"block_reason": block_reason, "block_detail": merge_reconcile.detail},
                    lease_token=lease_token,
                )
                self._park_phase(project.id, phase, reason=merge_reconcile.detail, next_step="Reconcile PR merge state manually")
                return {"phase_id": phase.id, "title": phase.title, "runner": ci_res.last_engine, "status": "PARKED", "detail": merge_reconcile.detail}

            self.store.update_phase(phase.id, status="merging")
            merge_sha_adopted = str(merge_reconcile.data.get("merge_sha") or "")
            pr_after: dict[str, Any] | None = None
            if merge_reconcile.action != "adopted_merged_pr":
                op_key = str(merge_reconcile.data.get("op_key") or f"pr_merge:{task_id}:{pr_number}:{ci_res.checked_sha}")
                self.events.emit(Event(
                    kind="phase.merging",
                    plain_text=f"Merging PR #{pr_number} cleanly into main.",
                    phase_id=phase.id,
                    payload={"project_id": project.id},
                ))
                self.task_orchestrator.verify_lease(task_id, lease_token)
                try:
                    with timed_activity(self.events, "merge", phase_id=phase.id, task_id=task_id, engine=ci_res.last_engine):
                        merge_ok, merge_msg = self.vcs.merge_pr(
                            project.repo,
                            pr_number,
                            project.local_path,
                            match_head_commit=ci_res.checked_sha,
                        )
                except Exception as merge_exc:
                    merge_ok, merge_msg = False, str(merge_exc)

                if not merge_ok:
                    # Reconcile after error/timeout before declaring failure (fail closed if ambiguous)
                    post_reconcile = self.task_orchestrator.reconcile_merge_outcome(
                        task_id=task_id,
                        pr_number=pr_number,
                        approved_sha=ci_res.checked_sha,
                        lease_token=lease_token,
                        pr_state_lookup=lambda: self.vcs.get_pr_state(project.repo, pr_number),
                    )
                    if post_reconcile.action == "adopted_merged_pr":
                        merge_sha_adopted = str(post_reconcile.data.get("merge_sha") or "")
                    else:
                        if post_reconcile.action != "blocked":
                            self.task_orchestrator.complete_remote_operation(
                                op_key,
                                status="failed",
                                result={"error": merge_msg},
                                lease_token=lease_token,
                            )
                        self._safe_task_transition(
                            task_id,
                            "BLOCKED",
                            idempotency_key=f"merge-failed:{task_id}:{ci_res.checked_sha}:{self._task_transition_epoch(task_id)}",
                            reason=f"Merge failed: {merge_msg}",
                            updates={"block_reason": str(post_reconcile.data.get("block_reason") or "merge_failed"), "block_detail": merge_msg},
                            lease_token=lease_token,
                        )
                        self._park_phase(project.id, phase, reason=f"Merge failed: {merge_msg}", next_step="Resolve merge conflict or checks")
                        return {"phase_id": phase.id, "title": phase.title, "runner": ci_res.last_engine, "status": "PARKED", "detail": f"Merge failed: {merge_msg}"}
                else:
                    try:
                        pr_after = self.vcs.get_pr_state(project.repo, pr_number)
                    except Exception as post_err:
                        pr_after = None
                        post_err_msg = str(post_err)
                    else:
                        post_err_msg = ""
                    merge_sha_adopted = str(((pr_after or {}).get("mergeCommit") or {}).get("oid") or "")
                    pr_state_after = str((pr_after or {}).get("state") or "").upper()
                    if pr_state_after != "MERGED" or not merge_sha_adopted:
                        err_detail = post_err_msg or (
                            f"PR #{pr_number} merge commit could not be verified (state={pr_state_after or 'missing'})"
                        )
                        self.task_orchestrator.complete_remote_operation(
                            op_key,
                            status="ambiguous",
                            result={"error": err_detail},
                            lease_token=lease_token,
                        )
                        self._safe_task_transition(
                            task_id,
                            "BLOCKED",
                            idempotency_key=f"merge-unverified:{task_id}:{ci_res.checked_sha}:{self._task_transition_epoch(task_id)}",
                            reason=err_detail,
                            updates={"block_reason": "ambiguous_remote_operation", "block_detail": err_detail},
                            lease_token=lease_token,
                        )
                        self._park_phase(
                            project.id,
                            phase,
                            reason=err_detail,
                            next_step="Reconcile PR merge commit SHA on GitHub",
                        )
                        return {
                            "phase_id": phase.id,
                            "title": phase.title,
                            "runner": ci_res.last_engine,
                            "status": "PARKED",
                            "detail": err_detail,
                        }
                    self.task_orchestrator.complete_remote_operation(
                        op_key,
                        status="succeeded",
                        result={"merge_sha": merge_sha_adopted},
                        lease_token=lease_token,
                    )

            merged_at_now = datetime.now(timezone.utc).isoformat()
            cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "REVIEWING":
                self._safe_task_transition(
                    task_id,
                    "APPROVED",
                    idempotency_key=f"merge-approved-fallback:{task_id}:{ci_res.checked_sha}:{self._task_transition_epoch(task_id)}",
                    reason=f"Approved PR #{pr_number} before merge transition",
                    updates={"approved_sha": ci_res.checked_sha},
                    lease_token=lease_token,
                )
                cur_task = self.store.get_task(task_id)
            if cur_task and cur_task["status"] == "APPROVED":
                self._safe_task_transition(
                    task_id,
                    "MERGED",
                    idempotency_key=f"merged:{task_id}:{pr_number}:{merge_sha_adopted or ci_res.checked_sha}",
                    reason=f"Merged PR #{pr_number}",
                    updates={
                        "approved_sha": ci_res.checked_sha,
                        "merge_sha": merge_sha_adopted or None,
                        "merged_at": merged_at_now,
                    },
                    lease_token=lease_token,
                )
            elif cur_task and cur_task["status"] == "MERGED":
                self.store.update_task_fields(
                    task_id,
                    lease_token=lease_token,
                    approved_sha=ci_res.checked_sha,
                    merge_sha=merge_sha_adopted or None,
                    merged_at=merged_at_now,
                )
            elif cur_task:
                raise InvalidTransitionError(
                    f"Cannot mark PR #{pr_number} MERGED from task state {cur_task['status']}"
                )
            self.store.update_phase(phase.id, status="merged")
            self.events.emit(Event(
                kind="phase.merged",
                plain_text=f"Merged {phase.title} via PR #{pr_number}.",
                level="info",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))
            detail = f"Merged PR #{pr_number}"

            merged_pr = pr_after if pr_after is not None else {
                "number": pr_number,
                "url": pr_url or "",
                "state": "MERGED",
                "mergeCommit": {"oid": merge_sha_adopted},
            }
            result = self._finish_merged_delivery(project, phase, merged_pr, ci_res.last_engine, lease_token=lease_token)
            if result["status"] != "COMPLETED":
                return result
            detail = result["detail"]

        # Cleanup worktree
        self.vcs.remove_worktree(project.local_path, wt_dir)
        self.store.update_phase(phase.id, status="completed")
        self.events.emit(Event(
            kind="phase.completed",
            plain_text=f"Completed {phase.title}.",
            level="info",
            phase_id=phase.id,
            payload={"project_id": project.id},
        ))

        return {
            "phase_id": phase.id,
            "title": phase.title,
            "runner": ci_res.last_engine,
            "status": "COMPLETED",
            "detail": detail,
        }

    def _resolve_runner(self, engine_name: str) -> Runner | None:
        """Return (constructing and caching if needed) the runner for a configured engine."""
        runner_obj = self.runners.get(engine_name)
        if runner_obj:
            return runner_obj
        engines = self.store.list_engines()
        eng_row = next((e for e in engines if e["id"] == engine_name), None) or next(
            (e for e in engines if e["runner"] == engine_name), None
        )
        if not eng_row:
            return None
        runner_type = eng_row.get("runner", "")
        if runner_type and runner_type in self.runners:
            runner_obj = self.runners[runner_type]
        else:
            env = self.scheduler.router.build_isolated_environment(eng_row["id"])
            try:
                patterns = json.loads(eng_row.get("quota_patterns_json") or "[]")
            except Exception:
                patterns = []
            runner_obj = TemplateRunner(
                eng_row["runner"],
                eng_row.get("command_template") or [eng_row["runner"], "-p", "{instruction}"],
                quota_ledger=self.quota,
                quota_patterns=patterns,
                env=env,
                default_model=effective_model(eng_row),
            )
        self.runners[engine_name] = runner_obj
        return runner_obj

    @staticmethod
    def _uses_circleci_main_check(project: ProjectConfig) -> bool:
        """True when the project's main build runs on CircleCI only (no GitHub Actions workflows).

        Explicit opt-in: ``release_workflow`` set to "circleci". Otherwise auto-detected from the
        local checkout: ``.circleci/config.yml`` present and no ``.github/workflows`` directory.
        """
        if str(project.release_workflow or "").strip().lower() == "circleci":
            return True
        root = Path(project.local_path)
        return (root / ".circleci" / "config.yml").is_file() and not (root / ".github" / "workflows").is_dir()

    def _wait_for_circleci_main(
        self,
        project: ProjectConfig,
        merge_sha: str,
        *,
        timeout_seconds: float = 3600.0,
    ) -> tuple[bool | None, str]:
        """Wait for every required CircleCI job on the exact merge commit.

        Returns (True, msg) when all required jobs succeeded on ``merge_sha``; (False, msg) when a
        required job finished unsuccessfully; (None, msg) when the result could not be determined
        before the timeout (missing, still running, or bound to another commit).
        """
        required = [str(j) for j in project.required_ci_jobs]
        if not merge_sha:
            return None, "Merged commit SHA is required"
        if not required:
            return None, "No required CircleCI jobs configured for this project"
        start = self._ci_clock()
        wake_clock = SleepClock()
        pending: list[str] = list(required)
        while True:
            if wake_clock.jumped():
                self.logins.check_all(repo=project.repo, force=True)
            try:
                observed = self.vcs.get_commit_ci_checks(project.repo, merge_sha, branch="main")
            except Exception as exc:  # transient API/network error: keep waiting
                observed = []
                logger.warning("CircleCI main check lookup failed for %s: %s", merge_sha[:7], exc)
            by_name = {j.name: j for j in observed if j.commit_sha == merge_sha}
            failed = [
                name for name in required
                if name in by_name and by_name[name].status in ("failed", "canceled", "cancelled", "error", "skipped")
            ]
            if failed:
                return False, f"CircleCI job(s) failed on main {merge_sha[:7]}: {', '.join(failed)}"
            pending = [name for name in required if name not in by_name or by_name[name].status != "success"]
            if not pending:
                return True, f"All {len(required)} required CircleCI jobs passed on main {merge_sha[:7]}"
            if self._ci_clock() - start >= timeout_seconds:
                return None, f"CircleCI jobs not finished on main {merge_sha[:7]}: {', '.join(pending)}"
            self._ci_poll_sleep(self._ci_poll_seconds)

    def _finish_merged_delivery(
        self,
        project: ProjectConfig,
        phase: PhaseDefinition,
        merged_pr: dict[str, Any],
        runner: str,
        *,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        """Resume post-merge delivery without repeating implementation, merge, or release."""
        prior = self.store.get_phase(phase.id) or {}
        plan = self.store.get_plan(str(prior.get("plan_id") or "")) if prior.get("plan_id") else None
        task = self.store.get_task_by_branch(phase.branch) or self.store.get_task(f"task-{phase.id}")
        merged_at = str(merged_pr.get("mergedAt") or "").strip()
        plan_created = str((plan or {}).get("created_at") or "").strip()
        has_merge_intent = False
        if task is not None:
            ops = self.store.list_remote_operations(task_id=str(task["id"]))
            has_merge_intent = any(op.get("op_kind") in ("pr_merge", "pr_create") for op in ops)

        is_historic_merge = (
            bool(merged_pr.get("historic"))
            or (bool(merged_at and plan_created) and merged_at < plan_created)
            or (
                runner == "none"
                and prior.get("status") == "pending"
                and not prior.get("started_at")
                and not has_merge_intent
            )
        )
        if is_historic_merge:
            self.store.update_phase(phase.id, status="merged", pr_number=merged_pr.get("number"))
            detail = f"historic merge, no delivery (PR #{merged_pr.get('number')})"
            self.events.emit(
                Event(
                    kind="phase.skipped",
                    plain_text=f"Skipping {phase.title}: {detail}.",
                    level="info",
                    phase_id=phase.id,
                    payload={"project_id": project.id},
                )
            )
            return {
                "phase_id": phase.id,
                "title": phase.title,
                "runner": runner,
                "status": "SKIPPED",
                "detail": detail,
            }

        self.store.update_phase(phase.id, status="verifying_build", pr_number=merged_pr.get("number"))
        merge_sha = (merged_pr.get("mergeCommit") or {}).get("oid")
        acquired_temp_lease: str | None = None
        temp_heartbeat: LeaseHeartbeat | None = None
        rel_work_tmp: Path | None = None
        try:
            if not merge_sha:
                raise RuntimeError("Could not determine the merged commit SHA")

            effective_lease = lease_token
            if task is not None and not effective_lease:
                t_id = str(task["id"])
                acquired_temp_lease = self.task_orchestrator.acquire_lease(
                    t_id,
                    lease_seconds=self._lease_seconds,
                )
                effective_lease = acquired_temp_lease
                temp_heartbeat = LeaseHeartbeat(
                    self.task_orchestrator,
                    t_id,
                    acquired_temp_lease,
                    lease_seconds=self._lease_seconds,
                    interval_seconds=self._lease_heartbeat_interval,
                ).start()

            if task is not None and effective_lease:
                t_id = str(task["id"])
                pr_num_val = merged_pr.get("number")
                for op in self.store.list_remote_operations(task_id=t_id, op_kind="pr_merge"):
                    if str(op.get("status") or "") in ("pending", "ambiguous") and (
                        pr_num_val is None or str(op.get("target_ref") or "") == str(pr_num_val)
                    ):
                        self.task_orchestrator.begin_remote_operation(
                            task_id=t_id,
                            op_kind="pr_merge",
                            idempotency_key=str(op["idempotency_key"]),
                            lease_token=effective_lease,
                            target_ref=str(op["target_ref"]),
                            allow_takeover=True,
                        )
                        self.task_orchestrator.complete_remote_operation(
                            str(op["idempotency_key"]),
                            status="succeeded",
                            result={"merge_sha": str(merge_sha)},
                            lease_token=effective_lease,
                        )
                cur_after_merge = self.store.get_task(t_id)
                if cur_after_merge and cur_after_merge["status"] == "APPROVED":
                    self._safe_task_transition(
                        t_id,
                        "MERGED",
                        idempotency_key=f"merged:{t_id}:{pr_num_val or 'pr'}:{merge_sha}",
                        reason=f"Reconciled merged PR #{pr_num_val or '?'}",
                        updates={
                            "merge_sha": str(merge_sha),
                            "merged_at": merged_at or datetime.now(timezone.utc).isoformat(),
                        },
                        lease_token=effective_lease,
                    )

            circleci_main = self._uses_circleci_main_check(project)
            with timed_activity(self.events, "ci_wait", phase_id=phase.id, task_id=str(task["id"]) if task else None, engine=runner):
                if circleci_main:
                    ok, msg = self._wait_for_circleci_main(project, str(merge_sha), timeout_seconds=3600)
                    run_id = None
                else:
                    ok, msg, run_id = self.vcs.watch_workflow_run(project.repo, branch="main", workflow=project.release_workflow, timeout_seconds=3600, commit_sha=merge_sha)
            if ok is False:
                if task is not None and effective_lease:
                    revert_op_key = f"revert_pr_create:{task['id']}:{merge_sha}"
                    rev_reconcile = self.task_orchestrator.reconcile_revert_pr_create(
                        task_id=str(task["id"]),
                        merge_sha=str(merge_sha),
                        lease_token=effective_lease,
                        pr_list_lookup=lambda: self.vcs.list_prs_for_branch(
                            project.repo, f"nightshift/revert-{merge_sha}"
                        ),
                    )
                    if rev_reconcile.action in ("adopted_open_pr", "adopted_merged_pr"):
                        reverted, revert_msg = (
                            True,
                            f"Reverted {str(merge_sha)[:7]} via existing revert PR #{rev_reconcile.data.get('number')}.",
                        )
                    elif rev_reconcile.action == "blocked":
                        reverted, revert_msg = False, rev_reconcile.detail
                    else:
                        try:
                            reverted, revert_msg = self.ci_pipeline.handle_post_merge_failure(
                                project.local_path, merge_sha, phase.id, msg, project.repo
                            )
                        except Exception as rev_exc:
                            self.task_orchestrator.complete_remote_operation(
                                revert_op_key,
                                status="ambiguous",
                                result={"error": str(rev_exc)},
                                lease_token=effective_lease,
                            )
                            raise
                        self.task_orchestrator.complete_remote_operation(
                            revert_op_key,
                            status="succeeded" if reverted else "ambiguous",
                            result={"detail": revert_msg} if reverted else {"error": revert_msg},
                            lease_token=effective_lease,
                        )
                else:
                    reverted, revert_msg = self.ci_pipeline.handle_post_merge_failure(
                        project.local_path, merge_sha, phase.id, msg, project.repo
                    )
                if reverted:
                    if task is not None:
                        self.economics.record_task_terminal_outcome(
                            task_id=str(task["id"]),
                            outcome="reverted",
                            risk_class=str(task.get("risk_class") or "business_logic"),
                        )
                    if task is not None and effective_lease:
                        post_fail_updates = {
                            "blocked_from_status": "MERGED",
                            "merge_sha": str(merge_sha),
                            "block_reason": "post_merge_failed",
                            "block_detail": revert_msg,
                            "next_step": "Review and merge the opened revert PR via MergeGate, then ship a new fix",
                        }
                        cur_pm = self.store.get_task(str(task["id"]))
                        if cur_pm and cur_pm["status"] == "BLOCKED":
                            self.store.update_task_fields(str(task["id"]), lease_token=effective_lease, **post_fail_updates)
                        else:
                            self._safe_task_transition(
                                str(task["id"]),
                                "BLOCKED",
                                idempotency_key=f"post-merge-failed:{task['id']}:{merge_sha}:{self._task_transition_epoch(task['id'])}",
                                reason=revert_msg,
                                updates=post_fail_updates,
                                lease_token=effective_lease,
                            )
                    return {"phase_id": phase.id, "title": phase.title, "runner": runner, "status": "PARKED", "detail": revert_msg}
                raise RuntimeError(f"Main build failed: {msg}")
            if ok is not True or (run_id is None and not circleci_main):
                raise RuntimeError(f"Could not verify main build: {msg}")

            # Post-merge exact merge_sha CI evidence verification (Amendment F / Phase 8d)
            post_jobs = self.vcs.get_commit_ci_checks(project.repo, str(merge_sha), branch="main")
            post_ev = validate_ci_evidence(
                expected_commit_sha=str(merge_sha),
                required_jobs=project.required_ci_jobs,
                observed_jobs=post_jobs,
                required_artifacts_by_job=project.required_artifacts_by_job,
                expected_branch="main",
                min_gate_duration_s=project.min_gate_duration_seconds,
                min_build_duration_s=project.min_build_duration_seconds,
                gate_job_names=project.gate_job_names(),
            )
            if task is not None:
                persist_ci_evidence(
                    self.store,
                    task_id=str(task["id"]),
                    contract_sha256=str(task["contract_sha256"]),
                    commit_sha=str(merge_sha),
                    kind="post_merge_ci",
                    observed_jobs=post_jobs,
                    validation=post_ev,
                )
            if not post_ev.verified:
                post_reason = (
                    f"Post-merge CI evidence rejected on {str(merge_sha)[:7]} "
                    f"({post_ev.rejection_reason}): {'; '.join(post_ev.details)}"
                )
                self.store.record_guard_result(
                    phase.id,
                    f"post_merge_evidence:{post_ev.rejection_reason}",
                    passed=False,
                    detail=post_reason,
                )
                if task is not None and effective_lease:
                    self._safe_task_transition(
                        str(task["id"]),
                        "BLOCKED",
                        idempotency_key=f"post-merge-evidence-rejected:{task['id']}:{merge_sha}:{post_ev.rejection_reason}:{self._task_transition_epoch(task['id'])}",
                        reason=post_reason,
                        updates={
                            "blocked_from_status": "MERGED",
                            "merge_sha": str(merge_sha),
                            "block_reason": post_ev.rejection_reason,
                            "block_detail": post_reason,
                            "next_step": "Verify full post-merge CI run on exact merge_sha before releasing",
                        },
                        lease_token=effective_lease,
                    )
                self._park_phase(
                    project.id,
                    phase,
                    reason=post_reason,
                    next_step="Verify full post-merge CI run on exact merge_sha before releasing",
                )
                return {
                    "phase_id": phase.id,
                    "title": phase.title,
                    "runner": runner,
                    "status": "PARKED",
                    "detail": post_reason,
                }

            if not phase.release_after_merge:
                if task is not None:
                    ci_mins = round(sum(float(getattr(j, "duration_seconds", 0.0) or 0.0) for j in post_jobs) / 60.0, 3)
                    self.economics.record_task_terminal_outcome(
                        task_id=str(task["id"]),
                        outcome="accepted",
                        risk_class=str(task.get("risk_class") or "business_logic"),
                        ci_minutes=ci_mins,
                    )
                self.store.unpark_phase(phase.id)
                self.store.update_phase(phase.id, status="completed")
                self.events.emit(Event(
                    kind="phase.completed",
                    plain_text=f"Completed {phase.title}.",
                    level="info",
                    phase_id=phase.id,
                    payload={"project_id": project.id},
                ))
                return {"phase_id": phase.id, "title": phase.title, "runner": runner, "status": "COMPLETED", "detail": f"Merged PR #{merged_pr.get('number')}; main build passed"}
            if self.is_stop_flag_present():
                return self._park_for_stop_flag(project, phase, runner)
            self.store.update_phase(phase.id, status="releasing")

            # Durable release reconciliation via remote_operations outbox (AGENT_PIPELINE §4)
            rel_op_key: str | None = None
            asset_op_key: str | None = None
            prepared_artifacts: list[Path] | None = None
            ci_reference = ""
            rel_work_tmp = project.output_dir / "temp_download"
            if circleci_main:
                # CircleCI-built projects: release the files the required jobs stored on the exact
                # merge commit, already verified above by the post-merge evidence check.
                prepared_artifacts, expected_checksums, ci_reference = self.release_mgr.prepare_circleci_artifacts(
                    post_jobs,
                    merge_sha=str(merge_sha),
                    required_jobs=project.required_ci_jobs,
                    work_tmp=rel_work_tmp,
                    artifact_glob=project.artifact_glob,
                )
            if task is None:
                raise RuntimeError("Cannot publish release without a durable pipeline task for outbox reconciliation")
            if task is not None:
                t_id = str(task["id"])
                assert effective_lease is not None
                # Derive exact required artifact names and SHA-256 checksums from the verified workflow output
                # before reconciling or adopting any existing GitHub release.
                if not circleci_main:
                    prepared_artifacts, expected_checksums = self.release_mgr.prepare_verified_artifacts(
                        project.repo,
                        run_id,
                        rel_work_tmp,
                        artifact_glob=project.artifact_glob,
                    )
                expected_globs = [project.artifact_glob] if project.artifact_glob else []
                rel_reconcile = self.task_orchestrator.reconcile_release_for_merge_sha(
                    task_id=t_id,
                    merge_sha=str(merge_sha),
                    expected_asset_names=list(expected_checksums.keys()),
                    expected_checksums=expected_checksums,
                    expected_asset_globs=expected_globs,
                    lease_token=effective_lease,
                    release_list_lookup=lambda: self.vcs.list_releases(project.repo),
                )
                if rel_reconcile.action == "adopted_release":
                    adopted_tag = str(rel_reconcile.data.get("tag") or "")
                    self.store.update_task_fields(t_id, lease_token=effective_lease, release_tag=adopted_tag)
                    primary_artifact = next(
                        (p for p in (prepared_artifacts or []) if p.name != "SHA256SUMS.txt"),
                        None,
                    )
                    existing_ver = self.store.get_release_verification(project.repo, adopted_tag)
                    if existing_ver and str(existing_ver.get("smoke_status") or "") == "rolled_back":
                        prev_good_tag = str(existing_ver.get("previous_good_tag") or "").strip()
                        rb_detail = (
                            f"Release {adopted_tag} was already rolled back"
                            + (f" to {prev_good_tag}" if prev_good_tag else "")
                            + "; preserving rollback decision without re-verifying or marking RELEASED."
                        )
                        rb_next_step = "Ship a new fix and release tag rather than re-verifying a rolled-back release"
                        rb_updates = {
                            "blocked_from_status": "MERGED",
                            "release_tag": adopted_tag,
                            "block_reason": "release_rolled_back",
                            "block_detail": rb_detail,
                            "next_step": rb_next_step,
                        }
                        cur_before_rb = self.store.get_task(t_id)
                        if cur_before_rb and cur_before_rb["status"] == "BLOCKED":
                            self.store.update_task_fields(t_id, lease_token=effective_lease, **rb_updates)
                        else:
                            self._safe_task_transition(
                                t_id,
                                "BLOCKED",
                                idempotency_key=f"release-rolled-back:{t_id}:{adopted_tag}:{self._task_transition_epoch(t_id)}",
                                reason=rb_detail,
                                updates=rb_updates,
                                lease_token=effective_lease,
                            )
                        self.events.emit(Event(
                            kind="release.rolled_back_preserved",
                            plain_text=rb_detail,
                            level="warn",
                            phase_id=phase.id,
                            payload={"project_id": project.id, "tag": adopted_tag},
                        ))
                        self._park_phase(
                            project.id,
                            phase,
                            reason=rb_detail,
                            next_step=rb_next_step,
                        )
                        return {
                            "phase_id": phase.id,
                            "title": phase.title,
                            "runner": runner,
                            "status": "PARKED",
                            "detail": rb_detail,
                        }
                    expected_art_sha = (
                        expected_checksums.get(primary_artifact.name, "")
                        if primary_artifact is not None
                        else ""
                    )
                    already_smoke_passed = bool(
                        existing_ver
                        and existing_ver.get("smoke_status") == "passed"
                        and existing_ver.get("merge_sha") == str(merge_sha)
                        and (not expected_art_sha or existing_ver.get("artifact_sha256") == expected_art_sha)
                    )
                    if not already_smoke_passed:
                        smoke_res = self.release_mgr.verify_and_record_release(
                            store=self.store,
                            repo=project.repo,
                            tag=adopted_tag,
                            merge_sha=str(merge_sha),
                            artifact_path=primary_artifact or (project.output_dir / "missing-artifact"),
                            smoke_command=project.smoke_command,
                            task_id=t_id,
                            contract_sha256=str(task["contract_sha256"]),
                            timeout_seconds=project.smoke_timeout_seconds,
                        )
                        if not smoke_res.passed:
                            smoke_block = (
                                "smoke_test_unavailable"
                                if smoke_res.status == "unavailable"
                                else "smoke_test_failed"
                            )
                            smoke_updates = {
                                "blocked_from_status": "MERGED",
                                "release_tag": adopted_tag,
                                "block_reason": smoke_block,
                                "block_detail": smoke_res.detail,
                                "next_step": (
                                    "Configure project smoke_command and re-verify release"
                                    if smoke_block == "smoke_test_unavailable"
                                    else "Roll back release to previous good tag and investigate smoke failure"
                                ),
                            }
                            cur_before_block = self.store.get_task(t_id)
                            if cur_before_block and cur_before_block["status"] == "BLOCKED":
                                self.store.update_task_fields(t_id, lease_token=effective_lease, **smoke_updates)
                            else:
                                self._safe_task_transition(
                                    t_id,
                                    "BLOCKED",
                                    idempotency_key=f"smoke-blocked:{t_id}:{adopted_tag}:{smoke_block}:{self._task_transition_epoch(t_id)}",
                                    reason=smoke_res.detail,
                                    updates=smoke_updates,
                                    lease_token=effective_lease,
                                )
                            self.events.emit(Event(
                                kind=f"release.{smoke_block}",
                                plain_text=f"Release {adopted_tag} blocked: {smoke_res.detail}",
                                level="error",
                                phase_id=phase.id,
                                payload={"project_id": project.id, "tag": adopted_tag},
                            ))
                            self._park_phase(
                                project.id,
                                phase,
                                reason=smoke_res.detail,
                                next_step="Roll back release or fix smoke verification",
                            )
                            return {
                                "phase_id": phase.id,
                                "title": phase.title,
                                "runner": runner,
                                "status": "PARKED",
                                "detail": smoke_res.detail,
                            }
                    cur_t = self.store.get_task(t_id)
                    verified_ts = (
                        str(existing_ver.get("verified_at"))
                        if already_smoke_passed and existing_ver and existing_ver.get("verified_at")
                        else datetime.now(timezone.utc).isoformat()
                    )
                    if (
                        cur_t
                        and cur_t["status"] == "BLOCKED"
                        and cur_t.get("blocked_from_status") == "MERGED"
                        and cur_t.get("block_reason") in ("smoke_test_unavailable", "smoke_test_failed")
                    ):
                        try:
                            cur_t = self.task_orchestrator.resume_from_blocked(
                                t_id,
                                current_merge_sha=str(merge_sha),
                                actor="engine",
                                idempotency_key=f"resume-smoke:{t_id}:{adopted_tag}:{merge_sha}:{self._task_transition_epoch(t_id)}",
                                lease_token=effective_lease,
                            )
                        except InvalidTransitionError as exc:
                            self._park_phase(
                                project.id,
                                phase,
                                reason=str(exc),
                                next_step="Revalidate task contract and merge SHA before completing release",
                            )
                            return {
                                "phase_id": phase.id,
                                "title": phase.title,
                                "runner": runner,
                                "status": "PARKED",
                                "detail": str(exc),
                            }
                    if cur_t and cur_t["status"] == "MERGED":
                        cur_t = self._safe_task_transition(
                            t_id,
                            "RELEASED",
                            idempotency_key=f"released:{t_id}:{adopted_tag}",
                            reason=f"Adopted verified release {adopted_tag} passed smoke test",
                            updates={"release_tag": adopted_tag, "smoke_verified_at": verified_ts},
                            lease_token=effective_lease,
                        )
                    if cur_t is None or cur_t["status"] != "RELEASED":
                        block_msg = (
                            f"Cannot complete adopted release {adopted_tag}: "
                            f"task {t_id} is {cur_t['status'] if cur_t else 'missing'}, not RELEASED."
                        )
                        self._park_phase(
                            project.id,
                            phase,
                            reason=block_msg,
                            next_step="Resolve blocking task state before completing release",
                        )
                        return {
                            "phase_id": phase.id,
                            "title": phase.title,
                            "runner": runner,
                            "status": "PARKED",
                            "detail": block_msg,
                        }
                    self.economics.record_task_terminal_outcome(
                        task_id=t_id,
                        outcome="accepted",
                        risk_class=str((self.store.get_task(t_id) or task).get("risk_class") or "business_logic"),
                        ci_minutes=round(sum(float(getattr(j, "duration_seconds", 0.0) or 0.0) for j in post_jobs) / 60.0, 3),
                        artifact_mb=round(
                            sum(p.stat().st_size for p in (prepared_artifacts or []) if p.exists()) / (1024 * 1024),
                            4,
                        ),
                    )
                    self.store.unpark_phase(phase.id)
                    self.store.update_phase(phase.id, status="completed")
                    self.events.emit(Event(
                        kind="release.adopted",
                        plain_text=f"Adopted existing verified release {adopted_tag} for {str(merge_sha)[:7]}.",
                        phase_id=phase.id,
                        payload={"project_id": project.id},
                    ))
                    return {"phase_id": phase.id, "title": phase.title, "runner": runner, "status": "COMPLETED", "detail": f"Merged PR #{merged_pr.get('number')} -> Adopted release {adopted_tag}"}
                if rel_reconcile.action == "blocked":
                    block_reason = str(rel_reconcile.data.get("block_reason") or "partial_release_repair")
                    self._safe_task_transition(
                        t_id,
                        "BLOCKED",
                        idempotency_key=f"release-blocked:{t_id}:{merge_sha}:{block_reason}:{self._task_transition_epoch(t_id)}",
                        reason=rel_reconcile.detail,
                        updates={"block_reason": block_reason, "block_detail": rel_reconcile.detail},
                        lease_token=effective_lease,
                    )
                    self._park_phase(
                        project.id,
                        phase,
                        reason=rel_reconcile.detail,
                        next_step=(
                            "Reconcile GitHub release state before retrying release"
                            if block_reason == "ambiguous_remote_operation"
                            else "Repair partial release with a fresh incremented tag"
                        ),
                    )
                    return {"phase_id": phase.id, "title": phase.title, "runner": runner, "status": "PARKED", "detail": rel_reconcile.detail}
                rel_op_key = str(rel_reconcile.data.get("op_key") or "")
                asset_op_key = str(rel_reconcile.data.get("asset_op_key") or "")

            publish_kwargs: dict[str, Any] = {
                "repo": project.repo,
                "merge_sha": merge_sha,
                "output_dir": project.output_dir,
                "title_note": phase.title,
                "workflow_name": project.release_workflow,
                "artifact_glob": project.artifact_glob,
                "tag_prefix": project.tag_prefix,
                "run_id": run_id,
            }
            if prepared_artifacts is not None:
                publish_kwargs["prepared_artifacts"] = prepared_artifacts
                publish_kwargs["temp_dir"] = rel_work_tmp
            if ci_reference:
                publish_kwargs["ci_reference"] = ci_reference
            if task is not None and effective_lease:
                self.task_orchestrator.verify_lease(str(task["id"]), effective_lease)
            with timed_activity(self.events, "release", phase_id=phase.id, task_id=str(task["id"]) if task else None, engine=runner):
                try:
                    tag, files = self.release_mgr.publish_verified_release(**publish_kwargs)
                except Exception as pub_err:
                    if task is not None and effective_lease and rel_op_key and asset_op_key:
                        self.task_orchestrator.complete_remote_operation(
                            rel_op_key,
                            status="ambiguous",
                            result={"error": str(pub_err)},
                            lease_token=effective_lease,
                        )
                        self.task_orchestrator.complete_remote_operation(
                            asset_op_key,
                            status="ambiguous",
                            result={"error": str(pub_err)},
                            lease_token=effective_lease,
                        )
                        cur_pub = self.store.get_task(str(task["id"]))
                        if cur_pub and cur_pub["status"] != "BLOCKED":
                            self._safe_task_transition(
                                str(task["id"]),
                                "BLOCKED",
                                idempotency_key=f"release-ambiguous:{task['id']}:{merge_sha}:{self._task_transition_epoch(task['id'])}",
                                reason=f"Release outcome ambiguous: {pub_err}",
                                updates={
                                    "blocked_from_status": str(cur_pub["status"]),
                                    "merge_sha": str(merge_sha),
                                    "block_reason": "ambiguous_remote_operation",
                                    "block_detail": str(pub_err),
                                    "next_step": "Reconcile GitHub release state before retrying release",
                                },
                                lease_token=effective_lease,
                            )
                    raise
            if task is not None and rel_op_key and asset_op_key:
                self.task_orchestrator.complete_remote_operation(
                    rel_op_key,
                    status="succeeded",
                    result={"tag": tag},
                    lease_token=effective_lease,
                )
                self.task_orchestrator.complete_remote_operation(
                    asset_op_key,
                    status="succeeded",
                    result={"tag": tag, "files": [f.name for f in files]},
                    lease_token=effective_lease,
                )
                self.store.update_task_fields(str(task["id"]), lease_token=effective_lease, release_tag=tag)

            # Mandatory post-release launch/smoke verification (Amendment H / AGENT_PIPELINE §9.3)
            primary_published = next(
                (f for f in files if not f.name.endswith("SHA256SUMS.txt")),
                project.output_dir / "missing-artifact",
            )
            smoke_res = self.release_mgr.verify_and_record_release(
                store=self.store,
                repo=project.repo,
                tag=tag,
                merge_sha=str(merge_sha),
                artifact_path=primary_published,
                smoke_command=project.smoke_command,
                task_id=str(task["id"]) if task is not None else None,
                contract_sha256=str(task["contract_sha256"]) if task is not None else None,
                timeout_seconds=project.smoke_timeout_seconds,
            )
            if not smoke_res.passed:
                smoke_block = (
                    "smoke_test_unavailable"
                    if smoke_res.status == "unavailable"
                    else "smoke_test_failed"
                )
                if task is not None and effective_lease:
                    self._safe_task_transition(
                        str(task["id"]),
                        "BLOCKED",
                        idempotency_key=f"smoke-blocked:{task['id']}:{tag}:{smoke_block}:{self._task_transition_epoch(task['id'])}",
                        reason=smoke_res.detail,
                        updates={
                            "blocked_from_status": "MERGED",
                            "release_tag": tag,
                            "block_reason": smoke_block,
                            "block_detail": smoke_res.detail,
                            "next_step": (
                                "Configure project smoke_command and re-verify release"
                                if smoke_block == "smoke_test_unavailable"
                                else "Roll back release to previous good tag and investigate smoke failure"
                            ),
                        },
                        lease_token=effective_lease,
                    )
                self.events.emit(Event(
                    kind=f"release.{smoke_block}",
                    plain_text=f"Release {tag} blocked: {smoke_res.detail}",
                    level="error",
                    phase_id=phase.id,
                    payload={"project_id": project.id, "tag": tag},
                ))
                self._park_phase(
                    project.id,
                    phase,
                    reason=smoke_res.detail,
                    next_step=(
                        "Configure project smoke_command and re-verify release"
                        if smoke_block == "smoke_test_unavailable"
                        else "Roll back release to previous good tag"
                    ),
                )
                return {
                    "phase_id": phase.id,
                    "title": phase.title,
                    "runner": runner,
                    "status": "PARKED",
                    "detail": f"Release {tag} blocked ({smoke_block}): {smoke_res.detail}",
                }

            if task is not None and effective_lease:
                cur_t = self.store.get_task(str(task["id"]))
                if cur_t and cur_t["status"] == "MERGED":
                    self._safe_task_transition(
                        str(task["id"]),
                        "RELEASED",
                        idempotency_key=f"released:{task['id']}:{tag}",
                        reason=f"Published release {tag} passed mandatory launch/smoke test",
                        updates={
                            "release_tag": tag,
                            "smoke_verified_at": smoke_res.verified_at or datetime.now(timezone.utc).isoformat(),
                        },
                        lease_token=effective_lease,
                    )
            if task is not None:
                self.economics.record_task_terminal_outcome(
                    task_id=str(task["id"]),
                    outcome="accepted",
                    risk_class=str((self.store.get_task(str(task["id"])) or task).get("risk_class") or "business_logic"),
                    ci_minutes=round(sum(float(getattr(j, "duration_seconds", 0.0) or 0.0) for j in post_jobs) / 60.0, 3),
                    artifact_mb=round(sum(f.stat().st_size for f in files if f.exists()) / (1024 * 1024), 4),
                )
            self.store.unpark_phase(phase.id)
            self.store.update_phase(phase.id, status="completed")
            self.events.emit(Event(
                kind="release.published",
                plain_text=f"Published verified release {tag} with SHA-256 checksums and passed launch smoke test.",
                phase_id=phase.id,
                payload={"project_id": project.id},
            ))
            return {"phase_id": phase.id, "title": phase.title, "runner": runner, "status": "COMPLETED", "detail": f"Merged PR #{merged_pr.get('number')} -> Released {tag} ({len(files)} files)"}
        except Exception as rel_err:
            logger.error("Post-merge release failed: %s", rel_err)
            self._park_phase(project.id, phase, reason=str(rel_err), next_step="Inspect the main build or release and resume")
            return {"phase_id": phase.id, "title": phase.title, "runner": runner, "status": "PARKED", "detail": f"Post-merge failure: {rel_err}"}
        finally:
            if rel_work_tmp is not None and rel_work_tmp.exists():
                shutil.rmtree(rel_work_tmp, ignore_errors=True)
            if temp_heartbeat is not None:
                temp_heartbeat.stop()
            if task is not None and acquired_temp_lease:
                self.task_orchestrator.release_lease(str(task["id"]), acquired_temp_lease)
