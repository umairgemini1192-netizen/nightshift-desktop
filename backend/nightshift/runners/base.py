"""Base runner protocol and process execution contract for AI coding CLIs.

Implements least-privilege subprocess environment scrubbing and process-tree
termination per docs/AGENT_PIPELINE.md section 8 (Amendment E).

Honest trust-boundary note (§8.2):
    On Windows 11 without admin rights, every local AI CLI process runs under
    the same Windows user SID as the owner. Passing USERPROFILE / LOCALAPPDATA /
    APPDATA (required for CLI login sessions) means user-space env scrubbing and
    git worktrees are defense-in-depth, NOT a hard OS security sandbox.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Protocol

from nightshift.clock import SleepClock

# The packaged app is windowed (no console). Without this flag every CLI it starts
# (gh, git, agy, claude, ...) pops up its own console window on the owner's screen.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Base environment allowlist for least-privilege runner execution (AGENT_PIPELINE §8.1).
BASE_SCRUBBED_ENV_KEYS: tuple[str, ...] = (
    "SYSTEMROOT",
    "COMSPEC",
    "TEMP",
    "TMP",
    "PATHEXT",
    "PATH",
    "HOME",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "LANG",
    "LC_ALL",
)

SENSITIVE_ENV_PREFIXES: tuple[str, ...] = (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "OPENAI_API_KEY",
    "CLAUDE_",
    "CLAUDECODE",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "CIRCLE_TOKEN",
)

MAX_RUNNER_OUTPUT_BYTES: int = 10 * 1024 * 1024  # 10 MB per attempt (AGENT_PIPELINE §8.1)
IDLE_HANG_MARKER = "Runner idle hang:"
# The OS refused to start the CLI (e.g. command line too long): the AI never ran, so the
# call is logged as "launch_failed" and does not use up the engine's daily allowance.
LAUNCH_FAILED_MARKER = "Runner could not start:"
DEFAULT_IDLE_LIMIT_SECONDS = 20 * 60
# A runner counts as busy on CPU only while it uses at least this share of one core. Background ticks
# (an MCP heartbeat, a process waiting on a hung child) stay far below it, so they cannot keep a stalled
# run looking healthy. 5 Dec 2026: agy gained 0.38 s of CPU in 40 minutes while it waited on a hung build.
MIN_CPU_SHARE_FOR_ACTIVITY = 0.01
_CPU_UNITS_PER_SECOND = 10_000_000  # GetProcessTimes reports 100 ns units
# Folders whose changes are not progress: version control, dependencies and build output. A build writes
# here constantly, which would otherwise reset the watchdog however stuck the agent is.
WORKTREE_SCAN_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "__pycache__", "build", ".gradle", ".kotlin", ".cxx", ".pytest_cache",
})


@dataclass(frozen=True)
class RunnerResult:
    """Outcome of a single headless AI CLI invocation."""

    rc: int
    stdout: str
    stderr: str
    timed_out: bool = False
    quota_error: bool = False
    reset_at: str | None = None
    command: list[str] = field(default_factory=list)
    idle_hang: bool = False


def resolve_bin(name: str) -> str | None:
    """Resolve an executable binary on PATH, supporting Windows extensions and user CLI dirs."""
    if sys.platform == "win32":
        candidates = (f"{name}.exe", f"{name}.cmd", f"{name}.bat", name, f"{name}.ps1")
    else:
        candidates = (name,)
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found

    if sys.platform == "win32":
        extra_dirs: list[str] = []
        for env_key, sub in (
            ("APPDATA", "npm"),
            ("LOCALAPPDATA", os.path.join("Microsoft", "WinGet", "Links")),
            ("USERPROFILE", os.path.join(".local", "bin")),
            ("LOCALAPPDATA", "Programs"),
        ):
            base = os.environ.get(env_key)
            if base:
                p = os.path.join(base, sub)
                if os.path.isdir(p):
                    extra_dirs.append(p)
        if extra_dirs:
            search_path = os.pathsep.join(extra_dirs)
            for candidate in candidates:
                found = shutil.which(candidate, path=search_path)
                if found:
                    return found
    return None


def build_scrubbed_env(
    extra_env: dict[str, str] | None = None,
    *,
    base_env: dict[str, str] | None = None,
    allowed_keys: tuple[str, ...] = BASE_SCRUBBED_ENV_KEYS,
) -> dict[str, str]:
    """Construct a minimal allowlisted environment for a runner subprocess.

    Strips unrelated host secrets (AWS_*, OPENAI_API_KEY, GITHUB_TOKEN, GH_TOKEN, etc.)
    unless explicitly provided in ``extra_env`` for that single process.
    """
    source = os.environ if base_env is None else base_env
    scrubbed: dict[str, str] = {}
    allowed_upper = {k.upper() for k in allowed_keys}
    for key, val in source.items():
        up = key.upper()
        if up in allowed_upper:
            if any(up.startswith(pref) for pref in SENSITIVE_ENV_PREFIXES):
                continue
            scrubbed[key] = val
    scrubbed["DO_NOT_TRACK"] = "1"
    scrubbed["NO_COLOR"] = "1"
    if extra_env:
        scrubbed.update(extra_env)
    return scrubbed


def _truncate_output(text: str, max_bytes: int = MAX_RUNNER_OUTPUT_BYTES) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="replace") + "\n[TRUNCATED: output cap reached]"


def _attach_windows_kill_on_close_job(pid: int) -> int | None:
    """Attach a child process to a Windows Job Object with KILL_ON_JOB_CLOSE (no admin required).

    Returns the job handle to close when the process finishes/times out, or ``None`` if unavailable.
    """
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JobObjectExtendedLimitInformation = 9
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok_set:
            kernel32.CloseHandle(job)
            return None

        h_proc = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not h_proc:
            kernel32.CloseHandle(job)
            return None
        try:
            ok_assign = kernel32.AssignProcessToJobObject(job, h_proc)
            if not ok_assign:
                kernel32.CloseHandle(job)
                return None
        finally:
            kernel32.CloseHandle(h_proc)
        return int(job)
    except Exception:
        return None


def _close_windows_job(job_handle: int | None) -> None:
    if job_handle and sys.platform == "win32":
        try:
            ctypes.windll.kernel32.CloseHandle(job_handle)
        except Exception:
            pass


# Runner processes are registered by their executing thread so a bridge request can
# interrupt only the active engine, including children of the CLI.
_active_processes: dict[int, tuple[subprocess.Popen, int | None]] = {}
_process_lock = threading.Lock()
_stopped_threads: set[int] = set()


def reset_runner_stop(thread_id: int) -> None:
    with _process_lock:
        _stopped_threads.discard(thread_id)


def runner_stopped(thread_id: int | None = None) -> bool:
    """True when a bridge request has stopped the engine running on this thread."""
    with _process_lock:
        return (threading.get_ident() if thread_id is None else thread_id) in _stopped_threads


def _kill_process_tree(proc: subprocess.Popen, job: int | None) -> None:
    if sys.platform == "win32":
        if job is not None:
            ctypes.windll.kernel32.TerminateJobObject(ctypes.c_void_p(job), 1)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, creationflags=NO_WINDOW)
    else:
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass


def stop_runner_process(thread_id: int) -> None:
    with _process_lock:
        _stopped_threads.add(thread_id)
        active = _active_processes.get(thread_id)
        if active is not None:
            _kill_process_tree(*active)


def _process_cpu_time(proc: subprocess.Popen) -> int | None:
    if sys.platform != "win32":
        return None
    try:
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, proc.pid)
        if not handle:
            return None
        try:
            creation, exit_time, kernel_time, user_time = (ctypes.c_uint64() for _ in range(4))
            if not kernel.GetProcessTimes(ctypes.c_void_p(handle), ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel_time), ctypes.byref(user_time)):
                return None
            return kernel_time.value + user_time.value
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        return None


def _worktree_changed(cwd: Path | None, since: float, cap: int = 10000) -> bool:
    if cwd is None:
        return False
    pending = [str(cwd)]
    count = 0
    while pending and count < cap:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    count += 1
                    if count > cap:
                        break
                    if entry.name in WORKTREE_SCAN_SKIP_DIRS:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime > since:
                            return True
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def run_subprocess_with_timeout(
    args: list[str],
    cwd: Path | None = None,
    timeout_seconds: int = 3600,
    env: dict[str, str] | None = None,
    *,
    scrub_env: bool = False,
    max_output_bytes: int = MAX_RUNNER_OUTPUT_BYTES,
    strip_output: bool = True,
    idle_limit_seconds: float | None = DEFAULT_IDLE_LIMIT_SECONDS,
) -> tuple[int, str, str, bool]:
    """Execute command with strict timeout, optional env scrubbing, and process-tree termination.

    Returns (returncode, stdout, stderr, timed_out).
    """
    if not args:
        return 1, "", "No command arguments provided", False

    exe = resolve_bin(args[0])
    if not exe:
        return 127, "", f"Executable not found in PATH: {args[0]}", False

    if exe.lower().endswith(".ps1"):
        ps = shutil.which("powershell.exe") or "powershell.exe"
        cmd = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe] + args[1:]
    else:
        cmd = [exe] + args[1:]

    if scrub_env:
        exec_env = build_scrubbed_env(extra_env=env)
    else:
        exec_env = os.environ.copy()
        if env:
            exec_env.update(env)

    popen_kwargs: dict[str, object] = {
        "cwd": str(cwd) if cwd else None,
        "stdin": subprocess.DEVNULL,
        "shell": False,
        "env": exec_env,
        "creationflags": NO_WINDOW,
    }
    if sys.platform != "win32":
        popen_kwargs["start_new_session"] = True
    if strip_output:
        popen_kwargs.update({"text": True, "encoding": "utf-8", "errors": "replace"})

    with tempfile.TemporaryDirectory(prefix="nightshift-runner-") as temp_dir:
        with open(Path(temp_dir) / "stdout", "w+b") as stdout_file, open(Path(temp_dir) / "stderr", "w+b") as stderr_file:
            popen_kwargs.update(stdout=stdout_file, stderr=stderr_file)
            with _process_lock:
                if threading.get_ident() in _stopped_threads:
                    return 1, "", "Runner stopped", False
                try:
                    proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
                except Exception as e:
                    return 1, "", f"{LAUNCH_FAILED_MARKER} {e}", False
                job_handle = _attach_windows_kill_on_close_job(proc.pid)
                _active_processes[threading.get_ident()] = (proc, job_handle)

            def read_output(file):
                file.seek(0)
                output = file.read().decode("utf-8", errors="replace")
                if strip_output:
                    output = output.replace("\r\n", "\n").replace("\r", "\n")
                return output

            try:
                clock = SleepClock()
                last_activity = last_scan = 0.0
                scan_since = time.time()
                sizes = (0, 0)
                cpu_mark, cpu_mark_at = _process_cpu_time(proc), 0.0
                while True:
                    remaining = timeout_seconds - clock.elapsed()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, timeout_seconds)
                    try:
                        proc.communicate(timeout=min(remaining, 5.0))
                        break
                    except subprocess.TimeoutExpired:
                        now = clock.elapsed()
                        if now >= timeout_seconds:
                            raise
                        if idle_limit_seconds and idle_limit_seconds > 0:
                            new_sizes = (os.fstat(stdout_file.fileno()).st_size, os.fstat(stderr_file.fileno()).st_size)
                            new_cpu = _process_cpu_time(proc)
                            if any(new > old for new, old in zip(new_sizes, sizes)):
                                last_activity = now
                            if cpu_mark is not None and new_cpu is not None and now > cpu_mark_at:
                                # CPU since the mark must reach the minimum share of the time since the mark;
                                # small ticks accumulate but never reset the clock on their own.
                                needed = MIN_CPU_SHARE_FOR_ACTIVITY * (now - cpu_mark_at) * _CPU_UNITS_PER_SECOND
                                if new_cpu - cpu_mark >= needed:
                                    last_activity = now
                            elif new_cpu is not None:
                                cpu_mark, cpu_mark_at = new_cpu, now
                            sizes = new_sizes
                            if now - last_scan >= min(30.0, max(idle_limit_seconds / 2, 1.0)):
                                scan_started = time.time()
                                if _worktree_changed(cwd, scan_since):
                                    last_activity = now
                                scan_since, last_scan = scan_started, now
                            if last_activity == now and new_cpu is not None:
                                # Any activity starts a fresh CPU window, so earlier quiet time never dilutes
                                # later CPU use; the window is at most the idle limit long.
                                cpu_mark, cpu_mark_at = new_cpu, now
                            if now - last_activity >= idle_limit_seconds:
                                _kill_process_tree(proc, job_handle)
                                try:
                                    proc.communicate(timeout=10)
                                except Exception:
                                    pass
                                output = read_output(stdout_file)
                                if strip_output:
                                    output = output.strip()
                                return 1, _truncate_output(output, max_output_bytes), f"{IDLE_HANG_MARKER} no output, CPU or file changes for {idle_limit_seconds / 60:g} minutes", False
                raw_out, raw_err = read_output(stdout_file), read_output(stderr_file)
                if strip_output:
                    raw_out, raw_err = raw_out.strip(), raw_err.strip()
                return proc.returncode, _truncate_output(raw_out, max_output_bytes), _truncate_output(raw_err, max_output_bytes), False
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc, job_handle)
                try:
                    proc.communicate(timeout=10)
                except Exception:
                    pass
                return 124, read_output(stdout_file).strip()[-2000:], f"Command timed out after {timeout_seconds}s", True
            except Exception as e:
                if proc.poll() is None:
                    _kill_process_tree(proc, job_handle)
                    try:
                        proc.communicate(timeout=10)
                    except Exception:
                        pass
                return 1, "", str(e), False
            finally:
                with _process_lock:
                    _active_processes.pop(threading.get_ident(), None)
                _close_windows_job(job_handle)


class Runner(Protocol):
    """Protocol implemented by every AI CLI adapter."""

    name: str

    async def run(
        self,
        prompt: str,
        workdir: Path,
        *,
        model: str | None = None,
        effort: str = "medium",
        timeout_seconds: int = 3600,
    ) -> RunnerResult:
        """Execute a single prompt inside ``workdir`` and return the captured result."""
        ...


# Windows refuses to start a process whose command line is longer than 32,767 characters
# ("[WinError 206] The filename or extension is too long"), and .cmd/.bat shims go through
# cmd.exe, which stops at 8,191. A review prompt carries the whole diff and easily passes
# both, so the CLI never starts and the step fails in milliseconds with no output.
COMMAND_LINE_SAFE_CHARS = 30_000
SHELL_SHIM_SAFE_CHARS = 7_500
LONG_PROMPT_DIR = Path(".nightshift") / "instructions"


def command_line_too_long(cmd: list[str]) -> bool:
    """True when ``cmd`` would be too long for the OS to start it as one command line."""
    if not cmd:
        return False
    exe = (resolve_bin(cmd[0]) or cmd[0]).lower()
    limit = SHELL_SHIM_SAFE_CHARS if exe.endswith((".cmd", ".bat")) else COMMAND_LINE_SAFE_CHARS
    return len(subprocess.list2cmdline([exe, *cmd[1:]])) > limit


def long_prompt_pointer(relative_path: str) -> str:
    return (
        f"Your complete instructions are in the file {relative_path} (relative to the current directory). "
        "Read that whole file first, then follow every instruction in it exactly, "
        "including any required output format. Reply only in the way that file asks."
    )


@contextmanager
def command_line_safe(
    prompt: str, workdir: Path, build: Callable[[str], list[str]]
) -> Iterator[list[str]]:
    """Yield the command for ``prompt``; a prompt too long for argv goes to a file instead.

    The file sits under ``.nightshift/`` in the working directory (git-excluded in every
    Night-Shift worktree), the CLI is told to read it, and it is removed after the run.
    """
    cmd = build(prompt)
    if not command_line_too_long(cmd):
        yield cmd
        return
    relative = (LONG_PROMPT_DIR / f"{uuid.uuid4().hex}.md").as_posix()
    path = Path(workdir) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prompt, encoding="utf-8")
    try:
        yield build(long_prompt_pointer(relative))
    finally:
        try:
            path.unlink()
        except OSError:
            pass
