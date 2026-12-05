"""Tests for quota ledger, cooldowns, reset parsing, and runner CLI command builders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nightshift.quota.ledger import QuotaLedger, parse_reset_time
from nightshift.runners import (
    AgyRunner,
    ClaudeRunner,
    CodexRunner,
    FakeRunner,
    GeminiRunner,
    RunnerResult,
    TemplateRunner,
)
from nightshift.store import Store


def test_parse_reset_time_formats() -> None:
    base = datetime(2026, 11, 25, 2, 0, 0, tzinfo=timezone.utc)

    # ISO format
    iso_res = parse_reset_time("Usage limit hit. Reset at 2026-11-25T04:15:00Z.", base_time=base)
    assert iso_res is not None
    assert "04:15:00" in iso_res

    # Delta minutes
    delta_res = parse_reset_time("Rate limit exceeded. Try again in 45 minutes.", base_time=base)
    assert delta_res is not None
    dt = datetime.fromisoformat(delta_res)
    assert (dt - base).total_seconds() == 45 * 60

    # Delta seconds
    delta_s = parse_reset_time("Please retry after 120 seconds.", base_time=base)
    assert delta_s is not None
    dt_s = datetime.fromisoformat(delta_s)
    assert (dt_s - base).total_seconds() == 120

    # Clock time HH:MM (later same day)
    clock_res = parse_reset_time("Limit reached. Back at 03:30.", base_time=base)
    assert clock_res is not None
    assert "03:30:00" in clock_res

    # Clock time HH:MM earlier in day -> rolls to next day
    clock_rollover = parse_reset_time("Back at 01:00.", base_time=base)
    assert clock_rollover is not None
    dt_roll = datetime.fromisoformat(clock_rollover)
    assert dt_roll > base


def test_quota_ledger_cooldown_tracking_and_expiry(tmp_path: Path) -> None:
    db = tmp_path / "quota.db"
    with Store(db) as store:
        store.migrate()
        ledger = QuotaLedger(store, default_cooldown_seconds=1800)

        assert not ledger.is_cooling_down("gemini")
        assert ledger.get_cooldown_remaining("gemini") == 0.0

        # Record quota error
        reset_str = ledger.record_quota_error("gemini", "gemini-2.5-pro", "Rate limit exceeded. Try again in 30 minutes.")
        assert ledger.is_cooling_down("gemini")
        remaining = ledger.get_cooldown_remaining("gemini")
        assert 1700 <= remaining <= 1800

        earliest = ledger.earliest_cooldown_expiry()
        assert earliest is not None
        assert earliest.isoformat() == reset_str

        # Other runner is not cooling down
        assert not ledger.is_cooling_down("claude")


def test_quota_ledger_budget_caps(tmp_path: Path) -> None:
    db = tmp_path / "quota_budget.db"
    with Store(db) as store:
        store.migrate()
        ledger = QuotaLedger(store)

        budget = {"max_runs_today": 2, "max_tokens_today": 1000}
        assert ledger.check_budget_cap("claude", budget)

        ledger.record_usage("claude", "claude-3-5-sonnet", tokens_in=200, tokens_out=300)
        assert ledger.check_budget_cap("claude", budget)

        ledger.record_usage("claude", "claude-3-5-sonnet", tokens_in=300, tokens_out=400)
        # 2 runs used, max is 2 -> cap reached
        assert not ledger.check_budget_cap("claude", budget)


def test_proven_runner_command_lines(tmp_path: Path) -> None:
    prompt = "Test prompt"

    # 1. Antigravity: agy -p <prompt> --dangerously-skip-permissions
    agy = AgyRunner()
    agy_cmd = agy.build_command(prompt, model="gemini-2.5-pro", effort="medium")
    assert agy_cmd == ["agy", "-p", prompt, "--dangerously-skip-permissions", "--model", "gemini-2.5-pro", "--effort", "medium"]

    # 2. Gemini: gemini -p <prompt> --approval-mode=yolo --skip-trust
    gemini = GeminiRunner()
    gemini_cmd = gemini.build_command(prompt, model="gemini-2.5-flash")
    assert gemini_cmd == ["gemini", "-p", prompt, "--approval-mode=yolo", "--skip-trust", "--model", "gemini-2.5-flash"]

    # 3. Codex: codex exec --approve-for-me <prompt>
    codex = CodexRunner()
    codex_cmd = codex.build_command(prompt, model="o3-mini")
    assert codex_cmd == ["codex", "exec", "--approve-for-me", prompt, "--model", "o3-mini"]

    # 4. Claude: claude -p <prompt> --permission-mode bypassPermissions --output-format text
    claude = ClaudeRunner()
    claude_cmd = claude.build_command(prompt, model="claude-3-7-sonnet", effort="high")
    assert claude_cmd == [
        "claude", "-p", prompt, "--permission-mode", "bypassPermissions",
        "--allowedTools", "Read Edit Write MultiEdit Glob Grep Bash NotebookEdit", "--output-format", "text",
        "--model", "claude-3-7-sonnet", "--effort", "high"
    ]


def test_template_runner_command_generation(tmp_path: Path) -> None:
    template = ["custom-ai", "--run", "{instruction}", "--model", "{model}", "--dir", "{workdir}"]
    runner = TemplateRunner("custom", template)
    cmd = runner.build_command("Do task", tmp_path, model="custom-v1", effort="medium")
    assert cmd == ["custom-ai", "--run", "Do task", "--model", "custom-v1", "--dir", str(tmp_path)]


@pytest.mark.asyncio
async def test_fake_runner_modes_and_call_tracking(tmp_path: Path) -> None:
    called_prompts: list[str] = []

    def on_call(p: str, wd: Path, m: str | None, eff: str) -> None:
        called_prompts.append(p)

    runner = FakeRunner(
        name="fake_test",
        responses=[
            RunnerResult(rc=0, stdout="First ok", stderr=""),
            RunnerResult(rc=1, stdout="", stderr="Rate limit hit", quota_error=True),
        ],
        on_call=on_call,
    )

    res1 = await runner.run("prompt 1", tmp_path)
    assert res1.rc == 0
    assert res1.stdout == "First ok"

    res2 = await runner.run("prompt 2", tmp_path)
    assert res2.rc == 1
    assert res2.quota_error is True

    assert called_prompts == ["prompt 1", "prompt 2"]
    assert len(runner.calls) == 2


@pytest.mark.asyncio
async def test_agy_success_counts_towards_daily_budget(tmp_path, monkeypatch):
    with Store(tmp_path / "budget.db") as store:
        store.migrate()
        ledger = QuotaLedger(store)
        monkeypatch.setattr("nightshift.runners.agy.run_subprocess_with_timeout", lambda *a, **k: (0, "done", "", False))
        await AgyRunner(ledger).run("work", tmp_path)
        assert not ledger.check_budget_cap("agy", {"max_runs_today": 1})

def test_budget_percentage_preserves_caps(tmp_path):
    with Store(tmp_path / "percentage.db") as store:
        store.migrate()
        ledger = QuotaLedger(store)
        budget = {"max_runs_today": 10, "max_tokens_today": 1000, "weekly_percent": 20}
        assert ledger.check_budget_cap("codex", budget)
        ledger.record_usage("codex", "", tokens_in=100)
        assert ledger.check_budget_cap("codex", budget)
        ledger.record_usage("codex", "", tokens_in=100)
        assert not ledger.check_budget_cap("codex", budget)
        assert not ledger.check_budget_cap("codex", {"weekly_percent": 0})


def test_cli_subprocesses_never_open_console_windows(monkeypatch, tmp_path) -> None:
    """The packaged app is windowed; every CLI it starts must run without a console window."""
    import subprocess as _sp

    from nightshift.runners import base

    seen: dict = {}

    class FakeProc:
        pid = 1234
        returncode = 0

        def communicate(self, timeout=None):
            return "ok", ""

    def fake_popen(cmd, **kwargs):
        seen.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(base.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(base, "resolve_bin", lambda name: name)
    base.run_subprocess_with_timeout(["git", "--version"], cwd=tmp_path, timeout_seconds=5)
    assert seen.get("creationflags") == getattr(_sp, "CREATE_NO_WINDOW", 0)
    assert seen.get("stdin") == _sp.DEVNULL

@pytest.mark.asyncio
@pytest.mark.parametrize("runner", [AgyRunner(), ClaudeRunner(), CodexRunner(), GeminiRunner(), TemplateRunner("custom", ["custom-ai", "{prompt}"])])
async def test_agent_launches_close_stdin(runner, monkeypatch, tmp_path):
    import subprocess
    from nightshift.runners import base

    calls = []

    class Process:
        pid = 1234
        returncode = 0

        def communicate(self, timeout=None):
            return "ok", ""

    monkeypatch.setattr(base, "resolve_bin", lambda name: name)
    monkeypatch.setattr(base, "_attach_windows_kill_on_close_job", lambda pid: None)
    monkeypatch.setattr(base.subprocess, "Popen", lambda cmd, **kwargs: calls.append((cmd, kwargs)) or Process())
    result = await runner.run("work", tmp_path)
    assert result.rc == 0
    assert len(calls) == 1
    assert calls[0][1]["stdin"] == subprocess.DEVNULL


def test_agy_isolation_probe_launch_closes_stdin(monkeypatch, tmp_path):
    import subprocess
    from nightshift.optimizer.agy_fast import _default_exec
    from nightshift.runners import base

    calls = []

    class Process:
        pid = 1234
        returncode = 0

        def communicate(self, timeout=None):
            return "ok", ""

    monkeypatch.setattr(base, "resolve_bin", lambda name: name)
    monkeypatch.setattr(base, "_attach_windows_kill_on_close_job", lambda pid: None)
    monkeypatch.setattr(base.subprocess, "Popen", lambda cmd, **kwargs: calls.append((cmd, kwargs)) or Process())
    assert _default_exec(["agy", "--version"], tmp_path, {}, 5)[0] == 0
    assert calls[0][1]["stdin"] == subprocess.DEVNULL



@pytest.mark.asyncio
@pytest.mark.parametrize("runner_name", ["codex", "claude", "agy", "gemini", "template"])
async def test_runner_quota_detection_uses_only_cli_errors(tmp_path, monkeypatch, runner_name):
    import importlib

    module = importlib.import_module(f"nightshift.runners.{runner_name}")
    with Store(tmp_path / "runner-quota.db") as store:
        store.migrate()
        ledger = QuotaLedger(store, default_cooldown_seconds=300)
        classes = {"codex": CodexRunner, "claude": ClaudeRunner, "agy": AgyRunner, "gemini": GeminiRunner}
        runner = (TemplateRunner("template", ["custom"], quota_ledger=ledger, quota_patterns=["special limit"])
                  if runner_name == "template" else classes[runner_name](ledger))
        transcript = "Implemented handling for rate limit errors and HTTP 429.\nDocs excerpt: retry on 429; reset at 2099-01-01T00:00:00Z."
        result_data = [1, transcript, "", False]
        monkeypatch.setattr(module, "run_subprocess_with_timeout", lambda *a, **k: tuple(result_data))

        result = await runner.run("work", tmp_path)
        assert not result.quota_error
        assert not ledger.is_cooling_down(runner_name)

        result_data[:] = [1, transcript, "Usage limit reached. Reset at 2099-02-03T04:05:06Z", False]
        result = await runner.run("work", tmp_path)
        assert result.quota_error
        assert result.reset_at == "2099-02-03T04:05:06+00:00"

        result_data[:] = [1, "ERROR: rate limit exceeded", "", False]
        before = datetime.now(timezone.utc)
        result = await runner.run("work", tmp_path)
        assert result.quota_error
        assert 299 <= (datetime.fromisoformat(result.reset_at) - before).total_seconds() <= 301

        result_data[:] = [0, "ERROR: rate limit exceeded\nDelivered the requested change.", "", False]
        result = await runner.run("work", tmp_path)
        assert not result.quota_error
        assert result.reset_at is None

        result_data[:] = [127, "", "command not found", False]
        result = await runner.run("work", tmp_path)
        assert result.quota_error
        assert result.reset_at is not None


def test_quota_error_line_formats_and_custom_patterns(tmp_path):
    with Store(tmp_path / "formats.db") as store:
        store.migrate()
        ledger = QuotaLedger(store)
        for line in ('Error: 429', 'stream error: usage limit', 'fatal: rate limit',
                     '{"error": "quota exceeded"}', '{"status": 429}'):
            assert ledger.is_quota_or_transient_error(1, line, "")
            assert ledger.is_quota_or_transient_error(0, line, "")
        assert ledger.is_quota_or_transient_error(1, "ERROR: special limit", "", ["special limit"])
        assert not ledger.is_quota_or_transient_error(1, 'Docs: {"status": 429}', "")
        assert not ledger.is_quota_or_transient_error(0, "done", "usage limit reached")
        assert ledger.is_quota_or_transient_error(1, "", "rate limit reached")
        assert not ledger.is_quota_or_transient_error(0, "", "rate limit reached")


@pytest.mark.parametrize("line", [
    '{"type":"error","message":"429 Too Many Requests"}',
    '{"type":"result","is_error":true,"result":"API Error: 429"}',
    '{"level":"error","message":"429"}',
    '{"error":{"message":"429"}}',
    '{"status":"failure","message":"429"}',
    '{"status":"failed","message":"429"}',
    '{"status":"error","message":"429"}',
    '{"status":500,"message":"rate limit"}',
    'API Error: 429',
    '[error] usage limit reached',
])
def test_structured_and_prefixed_quota_errors(tmp_path, line):
    with Store(tmp_path / "structured.db") as store:
        store.migrate()
        ledger = QuotaLedger(store)
        assert ledger.quota_error_text(0, line, "") == line
        assert ledger.quota_error_text(0, "banner", line) == line


def test_quota_error_excludes_prose_and_successful_json(tmp_path):
    with Store(tmp_path / "prose.db") as store:
        store.migrate()
        ledger = QuotaLedger(store)
        prose = "Error handling for HTTP 429 rate limit was implemented."
        successful_json = '{"status":"ok","note":"added 429 rate limit retry"}'
        for line in (prose, successful_json, '{"error":null,"note":"429"}'):
            assert not ledger.is_quota_or_transient_error(1, line, "")
            assert not ledger.is_quota_or_transient_error(0, "", line)
        assert ledger.is_quota_or_transient_error(0, "banner", "ERROR: 429")
        assert not ledger.is_quota_or_transient_error(0, "banner\nERROR: 429", "")


def test_missing_binary_is_transient(tmp_path):
    with Store(tmp_path / "missing.db") as store:
        store.migrate()
        assert QuotaLedger(store).is_quota_or_transient_error(127, "", "command not found")


@pytest.mark.parametrize("activity", ["silent", "output", "file", "cpu", "disabled", "cpu_trickle", "build_output"])
def test_idle_watchdog_activity_and_cleanup(tmp_path, monkeypatch, activity):
    import os
    import subprocess
    from nightshift.runners import base

    ticks = {"value": 0, "calls": 0, "killed": False}
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    temp_root = tmp_path / "capture"
    temp_root.mkdir()
    monkeypatch.setattr(base.tempfile, "tempdir", str(temp_root))
    monkeypatch.setattr(base, "resolve_bin", lambda _: "runner")
    monkeypatch.setattr(base, "_attach_windows_kill_on_close_job", lambda _: None)
    def cpu_time(_proc):
        if activity == "cpu":  # half of one core, in GetProcessTimes' 100 ns units
            return int(ticks["value"] * base._CPU_UNITS_PER_SECOND * 0.5)
        if activity == "cpu_trickle":  # a heartbeat: a sliver of CPU on every check
            return ticks["calls"] * 1000
        return None

    monkeypatch.setattr(base, "_process_cpu_time", cpu_time)
    monkeypatch.setattr(base, "_kill_process_tree", lambda *args: ticks.update(killed=True))
    monkeypatch.setattr(base, "SleepClock", lambda: type("Clock", (), {"elapsed": lambda self: ticks["value"]})())

    class Process:
        pid = 42
        returncode = 0

        def __init__(self, **kwargs):
            self.output = kwargs["stdout"]

        def communicate(self, timeout):
            if ticks["killed"]:
                return None, None
            ticks["calls"] += 1
            if ticks["calls"] == 9:
                return None, None
            ticks["value"] += 5
            if activity == "output":
                self.output.write(b"working\n")
                self.output.flush()
            if activity in ("file", "build_output"):
                folder = worktree / "app" / "build" if activity == "build_output" else worktree
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / "change"
                path.write_text(str(ticks["calls"]))
                os.utime(path, (base.time.time() + 1, base.time.time() + 1))
            raise subprocess.TimeoutExpired("runner", timeout)

    monkeypatch.setattr(base.subprocess, "Popen", lambda *args, **kwargs: Process(**kwargs))
    rc, out, err, timed_out = base.run_subprocess_with_timeout(
        ["runner"], cwd=worktree, timeout_seconds=60,
        idle_limit_seconds=0 if activity == "disabled" else 35,
    )
    stalled = activity in ("silent", "cpu_trickle", "build_output")
    assert ticks["killed"] == stalled
    assert (rc, timed_out) == ((1, False) if stalled else (0, False))
    assert err.startswith(base.IDLE_HANG_MARKER) == stalled
    assert out == ("\n".join(["working"] * 8) if activity == "output" else "")
    assert list(temp_root.iterdir()) == []


def test_runner_capture_preserves_output_and_newlines():
    import sys
    from nightshift.runners.base import run_subprocess_with_timeout

    cmd = [sys.executable, "-c", "import os; os.write(1, b'  a\\r\\nb\\xff  '); os.write(2, b' error\\r\\n')"]
    assert run_subprocess_with_timeout(cmd) == (0, "a\nb\ufffd", "error", False)
    assert run_subprocess_with_timeout(cmd, strip_output=False) == (0, "  a\r\nb\ufffd  ", " error\r\n", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("runner_class", [AgyRunner, ClaudeRunner, CodexRunner, GeminiRunner, TemplateRunner])
async def test_idle_hang_recorded_as_failure_not_quota(tmp_path, monkeypatch, runner_class):
    from nightshift.runners.base import IDLE_HANG_MARKER
    module = runner_class.__module__
    monkeypatch.setattr(f"{module}.run_subprocess_with_timeout", lambda *a, **k: (1, "quota exceeded", IDLE_HANG_MARKER + " no output", False))
    with Store(tmp_path / "ledger.db") as store:
        store.migrate()
        ledger = QuotaLedger(store)
        runner = TemplateRunner("custom", ["custom"], quota_ledger=ledger, quota_patterns=["idle"]) if runner_class is TemplateRunner else runner_class(ledger)
        result = await runner.run("work", tmp_path)
        assert result.idle_hang and result.rc == 1 and not result.quota_error
        assert not ledger.is_quota_or_transient_error(result.rc, result.stdout, result.stderr, ["idle"])
        assert [row["event"] for row in store.get_ledger_entries()] == ["idle_hang"]


def test_unexpected_watchdog_error_kills_runner_process(tmp_path, monkeypatch):
    from nightshift.runners import base

    killed = []
    monkeypatch.setattr(base.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(base, "resolve_bin", lambda _: "runner")
    monkeypatch.setattr(base, "_attach_windows_kill_on_close_job", lambda _: None)
    monkeypatch.setattr(base, "_kill_process_tree", lambda *args: killed.append(args))

    class Process:
        pid = 43
        returncode = None

        def __init__(self, **kwargs):
            pass

        def poll(self):
            return None

        def communicate(self, timeout):
            raise RuntimeError("boom")

    monkeypatch.setattr(base.subprocess, "Popen", lambda *a, **kw: Process(**kw))
    rc, out, err, timed_out = base.run_subprocess_with_timeout(["runner"], timeout_seconds=10)
    assert rc == 1 and "boom" in err and not timed_out
    assert len(killed) == 1


def test_runner_env_drops_inherited_claude_session_and_preserves_explicit_overrides(monkeypatch):
    from nightshift.runners.base import build_scrubbed_env

    inherited = {
        "CLAUDE_CODE_FOO": "session", "CLAUDECODE": "session", "CLAUDE_SESSION_ID": "session",
        "ANTHROPIC_BASE_URL": "inherited", "ANTHROPIC_API_KEY": "inherited",
        "ANTHROPIC_AUTH_TOKEN": "inherited",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PATH", "test-path")
    # Even callers extending the allowlist cannot accidentally inherit these values.
    env = build_scrubbed_env(allowed_keys=("PATH", *inherited))
    assert env["PATH"] == "test-path"
    assert not inherited.keys() & env.keys()
    explicit = {"ANTHROPIC_BASE_URL": "configured", "ANTHROPIC_AUTH_TOKEN": "configured-token"}
    assert all(build_scrubbed_env(extra_env=explicit)[key] == value for key, value in explicit.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("runner", [AgyRunner(), ClaudeRunner(), CodexRunner(), GeminiRunner(),
                                    TemplateRunner("custom", ["custom-ai", "{prompt}"],
                                                   env={"ANTHROPIC_BASE_URL": "configured",
                                                        "ANTHROPIC_AUTH_TOKEN": "configured-token"})])
async def test_agent_child_receives_scrubbed_environment(runner, monkeypatch, tmp_path):
    from nightshift.runners import base

    calls = []
    class Process:
        pid = 1234
        returncode = 0
        def communicate(self, timeout=None):
            return "ok", ""

    for key in ("CLAUDE_CODE_FOO", "CLAUDECODE", "CLAUDE_SESSION_ID", "ANTHROPIC_BASE_URL",
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.setenv(key, "inherited")
    monkeypatch.setattr(base, "resolve_bin", lambda name: name)
    monkeypatch.setattr(base, "_attach_windows_kill_on_close_job", lambda pid: None)
    monkeypatch.setattr(base.subprocess, "Popen", lambda cmd, **kwargs: calls.append(kwargs) or Process())
    await runner.run("work", tmp_path)
    env = calls[0]["env"]
    assert "PATH" in env
    assert all(key not in env for key in ("CLAUDE_CODE_FOO", "CLAUDECODE", "CLAUDE_SESSION_ID", "ANTHROPIC_API_KEY"))
    if isinstance(runner, TemplateRunner):
        assert env["ANTHROPIC_BASE_URL"] == "configured"
        assert env["ANTHROPIC_AUTH_TOKEN"] == "configured-token"
    else:
        assert "ANTHROPIC_BASE_URL" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env


def test_agent_probes_request_scrubbed_env(monkeypatch, tmp_path):
    from nightshift.engine import logins, router
    from nightshift.optimizer import agy_fast

    calls = []
    def capture(*args, **kwargs):
        calls.append((args, kwargs))
        return 0, "ok", "", False

    monkeypatch.setattr(agy_fast, "run_subprocess_with_timeout", capture)
    monkeypatch.setattr(logins, "run_subprocess_with_timeout", capture)
    monkeypatch.setattr(router, "run_subprocess_with_timeout", capture)
    agy_fast._default_exec(["agy", "--version"], tmp_path, {}, 5)
    router.test_engine_cli_version("claude")
    checker = logins.LoginHealthChecker()
    checker._runner(["claude", "auth", "status"], 5)
    assert all(kwargs["scrub_env"] is True for _, kwargs in calls)
    checker._runner(["gh", "auth", "status"], 5)
    assert calls[-1][1]["scrub_env"] is False


def test_idle_watchdog_cpu_window_restarts_after_other_activity(tmp_path, monkeypatch):
    """Long output-only stretches must not dilute later CPU use: 2% of a core after output still counts."""
    import subprocess
    from nightshift.runners import base

    state = {"t": 0, "cpu": 0, "calls": 0, "killed": False}
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(base, "resolve_bin", lambda _: "runner")
    monkeypatch.setattr(base, "_attach_windows_kill_on_close_job", lambda _: None)
    monkeypatch.setattr(base, "_process_cpu_time", lambda _: state["cpu"])
    monkeypatch.setattr(base, "_kill_process_tree", lambda *args: state.update(killed=True))
    monkeypatch.setattr(base, "SleepClock", lambda: type("Clock", (), {"elapsed": lambda self: state["t"]})())

    output_calls, total_calls = 720, 1200  # one hour of output with no CPU, then forty minutes of CPU only

    class Process:
        pid = 42
        returncode = 0

        def __init__(self, **kwargs):
            self.output = kwargs["stdout"]

        def communicate(self, timeout):
            if state["killed"]:
                return None, None
            state["calls"] += 1
            if state["calls"] == total_calls:
                return None, None
            state["t"] += 5
            if state["calls"] <= output_calls:
                self.output.write(b".")
                self.output.flush()
            else:
                state["cpu"] += int(0.02 * 5 * base._CPU_UNITS_PER_SECOND)
            raise subprocess.TimeoutExpired("runner", timeout)

    monkeypatch.setattr(base.subprocess, "Popen", lambda *args, **kwargs: Process(**kwargs))
    rc, _out, err, timed_out = base.run_subprocess_with_timeout(
        ["runner"], cwd=worktree, timeout_seconds=100_000, idle_limit_seconds=1200,
    )
    assert state["killed"] is False
    assert (rc, timed_out) == (0, False)
    assert not err.startswith(base.IDLE_HANG_MARKER)
