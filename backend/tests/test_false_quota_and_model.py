"""Regression: prompt text must not create a quota cooldown; owner recheck clears stale cooldowns; model display."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from nightshift.engine.logins import LoginCheckResult, LoginHealthChecker
from nightshift.engine.router import effective_model
from nightshift.quota.ledger import QuotaLedger
from nightshift.store import Store


def _ledger(tmp_path: Path) -> QuotaLedger:
    store = Store(tmp_path / "ns.db")
    store.migrate()
    return QuotaLedger(store)


def test_prompt_echo_and_ids_in_stderr_do_not_count_as_quota(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    stderr = (
        "user\nIf the service is at capacity, wait. Limit reached means stop.\n"
        "session id: 01a237d6-4290-75c1-8ef4-96ed9437bae6\n"
        "2026-12-02T17:44:29.230730Z task 5142 was cancelled\n"
    )
    assert ledger.quota_error_text(1, "", stderr, ["429", "capacity"]) == ""


def test_real_quota_errors_still_detected(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    assert ledger.quota_error_text(1, "", "ERROR: usage limit reached, try again at 3:10 AM")
    assert ledger.quota_error_text(1, "", "Error: HTTP 429 Too Many Requests")
    assert ledger.quota_error_text(1, "", "stream error: status 429")


@patch("nightshift.engine.logins.resolve_bin", return_value="codex.exe")
def test_owner_recheck_clears_stale_cooldown_but_routine_check_keeps_it(_bin: object, tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    ledger.record_quota_error("codex", "default", "usage limit; try again in 2 hours")
    checker = LoginHealthChecker(command_runner=lambda cmd, timeout: (0, "Logged in using ChatGPT", "", False), quota_ledger=ledger, store=ledger.store)
    assert checker.check_tool("codex", force=True).state.startswith("Limit reached")
    assert ledger.is_cooling_down("codex")
    res = checker.check_tool("codex", force=True, owner_recheck=True)
    assert res.state == "Ready"
    assert not ledger.is_cooling_down("codex")


def test_effective_model_follows_the_command_template() -> None:
    no_flag = {"model": "o3-mini", "command_template": ["codex", "exec", "--approve-for-me", "{instruction}"]}
    assert effective_model(no_flag) == ""
    with_flag = {"model": "o3-mini", "command_template": ["codex", "exec", "{instruction}", "--model", "{model}"]}
    assert effective_model(with_flag) == "o3-mini"
    assert effective_model({"model": "x", "command_template": "[]"}) == "x"


def test_real_error_right_after_prompt_echo_is_still_a_quota_error(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    nl = chr(10)
    tail = "ERROR: You've hit your usage limit. Try again later."
    for prefix in ("", "mcp startup: no servers" + nl):
        err = "user" + nl + "Do the thing with capacity and limit reached words" + nl + prefix + tail
        assert ledger.quota_error_text(1, "", err), err
    echo_only = nl.join(["user", "Please handle capacity and limit reached cases", "codex", "all good"])
    assert not ledger.quota_error_text(1, "", echo_only)
