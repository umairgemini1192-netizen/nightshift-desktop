"""A CLI the OS refuses to start never ran, so it must not use up a daily call allowance."""

from __future__ import annotations

import asyncio
from pathlib import Path

from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import base, claude
from nightshift.runners.base import LAUNCH_FAILED_MARKER, run_subprocess_with_timeout
from nightshift.store import Store

BUDGET = {"weekly_percent": 100, "max_runs_today": 2}


def _ledger(tmp_path: Path) -> QuotaLedger:
    store = Store(tmp_path / "ns.db")
    store.migrate()
    return QuotaLedger(store)


def test_popen_refusal_is_marked_as_launch_failure(tmp_path, monkeypatch):
    def refuse(*_a, **_k):
        raise OSError(206, "The filename or extension is too long")

    monkeypatch.setattr(base, "resolve_bin", lambda name: "C:/tools/claude.exe")
    monkeypatch.setattr(base.subprocess, "Popen", refuse)
    rc, out, err, timed_out = run_subprocess_with_timeout(["claude", "-p", "hi"], cwd=tmp_path, timeout_seconds=5)
    assert rc == 1 and out == "" and not timed_out
    assert err.startswith(LAUNCH_FAILED_MARKER) and "too long" in err


def test_launch_failures_do_not_use_up_the_daily_limit(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    monkeypatch.setattr(
        claude, "run_subprocess_with_timeout",
        lambda *a, **k: (1, "", f"{LAUNCH_FAILED_MARKER} [WinError 206] too long", False),
    )
    runner = claude.ClaudeRunner(quota_ledger=ledger)
    for _ in range(5):
        result = asyncio.run(runner.run("review", tmp_path))
        assert not result.quota_error

    events = [e["event"] for e in ledger._store.get_ledger_entries(runner="claude")]
    assert events == ["launch_failed"] * 5
    assert ledger.check_budget_cap("claude", BUDGET)
    assert ledger.daily_run_allowance("claude", BUDGET) == {"allowed": 2, "used": 0}


def test_real_runs_still_count(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    monkeypatch.setattr(claude, "run_subprocess_with_timeout", lambda *a, **k: (0, "done", "", False))
    runner = claude.ClaudeRunner(quota_ledger=ledger)
    asyncio.run(runner.run("review", tmp_path))
    asyncio.run(runner.run("review", tmp_path))
    assert ledger.daily_run_allowance("claude", BUDGET) == {"allowed": 2, "used": 2}
    assert not ledger.check_budget_cap("claude", BUDGET)
