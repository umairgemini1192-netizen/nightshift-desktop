"""Issue 96: the app shows which AI can plan, code, triage, fix and review, and why not."""

from __future__ import annotations

import json
from pathlib import Path

from nightshift.engine.inventory import build_engine_inventory
from nightshift.engine.pipeline_economics import PipelineEconomics
from nightshift.quota.ledger import QuotaLedger
from nightshift.store import Store


def _store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "inv.db")
    store.migrate()
    return store


def _inventory(store: Store, *, free_only: bool = False, installed=lambda r: True, creds=lambda e: False):
    store.set_setting("pipeline.freeOnlyMode", "1" if free_only else "0")
    return {
        row["engineId"]: row
        for row in build_engine_inventory(
            store,
            QuotaLedger(store),
            latest_logins=store.get_latest_login_checks(),
            is_installed=installed,
            has_api_key=creds,
            hard_budget=PipelineEconomics(store).check_hard_budgets,
        )
    }


def test_ready_engine_can_take_every_role_and_review_note_names_provider(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("codex", "codex", "gpt-5", cost_tier="standard")
    store.record_login_check("codex", "Ready")
    row = _inventory(store)["codex"]
    assert row["ready"] and row["installed"] and row["signedInOk"] and row["limitOk"]
    assert row["provider"] == "openai"
    assert all(r["ok"] for r in row["roles"].values())
    assert row["roles"]["reviewer"]["reason"] == "Only work openai did not write"


def test_each_readiness_check_is_named(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("gemini", "gemini", "gemini-pro", enabled=0)
    store.upsert_engine("agy", "agy", "auto")
    store.upsert_engine("codex", "codex", "gpt-5")
    store.record_login_check("agy", "Logged out")
    store.record_login_check("codex", "Ready")
    rows = _inventory(store, installed=lambda runner: runner != "codex")
    assert rows["gemini"]["blocker"] == "Turned off by you"
    assert rows["agy"]["blocker"] == "Logged out" and rows["agy"]["signedIn"] == "Logged out"
    assert rows["codex"]["blocker"] == "Not installed" and not rows["codex"]["installed"]
    for row in rows.values():
        assert not row["ready"]
        assert all(not r["ok"] and r["reason"] == row["blocker"] for r in row["roles"].values())


def test_daily_limit_used_up_blocks_and_says_so(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("claude", "claude", "sonnet", budget_json=json.dumps({"weekly_percent": 100, "max_runs_today": 1}))
    store.record_login_check("claude", "Ready")
    quota = QuotaLedger(store)
    assert _inventory(store)["claude"]["limit"] == "0 of 1 calls used"
    quota.record_usage("claude", "sonnet", event="run")
    row = _inventory(store)["claude"]
    assert not row["limitOk"] and row["blocker"] == "Daily limit used (1 of 1)"


def test_free_only_mode_still_lets_claude_review_only(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("claude", "claude", "sonnet", cost_tier="gold")
    store.record_login_check("claude", "Ready")
    row = _inventory(store, free_only=True)["claude"]
    assert row["roles"]["reviewer"]["ok"]
    assert not row["roles"]["coder"]["ok"]
    assert row["roles"]["coder"]["reason"] == "Paid engine; free-only mode is on"
    assert row["ready"]


def test_nightly_cap_blocks_every_role_with_its_reason(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("codex", "codex", "gpt-5")
    store.record_login_check("codex", "Ready")
    store.set_setting("budget.maxNightInvocations", "0")
    row = _inventory(store)["codex"]
    assert not row["ready"]
    assert all(not r["ok"] and r["reason"].startswith("Over the night budget: Nightly AI invocation cap reached") for r in row["roles"].values())


def test_api_key_uses_the_routers_rule(tmp_path, monkeypatch):
    from nightshift.engine.router import Router

    store = _store(tmp_path)
    store.upsert_engine("deepseek", "claude-compatible", "deepseek-v4", cost_tier="economy")
    router = Router(store, QuotaLedger(store))
    eng = store.get_engine("deepseek")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(router.cred_store, "get_secret", lambda key: None)
    assert not router.has_api_key(eng)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")
    assert router.has_api_key(eng)
    monkeypatch.setattr(router.cred_store, "get_secret", lambda key: "k" if key == "api_key_deepseek-v4" else None)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert router.has_api_key(eng), "a key saved under the model name counts, as routing accepts it"


def test_economy_engine_on_trial_until_graduated(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("deepseek", "claude-compatible", "deepseek-v4", cost_tier="economy")
    base = dict(model="deepseek-v4", risk_class="business_logic", accepted_tasks=0, total_attempts=0, regression_count=0,
                avg_retries=0.0, avg_turnaround_min=0.0, total_cost_usd_est=0.0, cost_per_accepted_usd_est=0.0)
    store.upsert_model_score(engine_id="deepseek", role="coder", sample_tasks=10, benchmark_graduated=True, **base)
    store.upsert_model_score(engine_id="deepseek", role="reviewer", sample_tasks=3, benchmark_graduated=False, **base)
    rows = _inventory(store, creds=lambda e: True)
    row = rows["deepseek"]
    assert row["signedIn"] == "API key saved"
    assert row["roles"]["coder"]["ok"]
    assert row["roles"]["reviewer"] == {"ok": False, "reason": "Still on trial (3 of 10 practice tasks)"}
    assert _inventory(store)["deepseek"]["blocker"] == "No API key"


def test_economy_role_is_usable_when_any_kind_of_work_has_graduated(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("deepseek", "claude-compatible", "deepseek-v4", cost_tier="economy")
    base = dict(model="deepseek-v4", accepted_tasks=0, total_attempts=0, regression_count=0,
                avg_retries=0.0, avg_turnaround_min=0.0, total_cost_usd_est=0.0, cost_per_accepted_usd_est=0.0)
    store.upsert_model_score(engine_id="deepseek", role="coder", risk_class="business_logic", sample_tasks=2,
                             benchmark_graduated=False, **base)
    store.upsert_model_score(engine_id="deepseek", role="coder", risk_class="docs_format", sample_tasks=10,
                             benchmark_graduated=True, **base)
    row = _inventory(store, creds=lambda e: True)["deepseek"]
    assert row["roles"]["coder"]["ok"]


def test_router_decisions_record_role_provider_and_model(tmp_path):
    store = _store(tmp_path)
    store.record_router_decision("codex", "picked", role="reviewer", provider="openai", model="gpt-5")
    store.record_router_decision("BLOCKED", "nobody")
    newest, older = store.list_router_decisions(limit=2)
    assert (older["role"], older["provider"], older["model"]) == ("reviewer", "openai", "gpt-5")
    assert (newest["role"], newest["provider"], newest["model"]) == ("", "", "")


def test_bridge_serves_inventory_and_decision_roles(tmp_path):
    from nightshift.bridge import BridgeAPI
    from nightshift.events import EventBus
    from nightshift.modules.registry import ModuleRegistry

    with Store(tmp_path / "bridge.db") as store:
        store.migrate()
        store.upsert_engine("codex", "codex", "gpt-5")
        store.record_router_decision("codex", "picked", role="coder", provider="openai", model="gpt-5")
        bridge = BridgeAPI(store, EventBus(), ModuleRegistry())
        inventory = bridge.call("engines.inventory")
        assert inventory["ok"]
        row = next(r for r in inventory["data"] if r["engineId"] == "codex")
        assert set(row["roles"]) == {"planner", "coder", "triage", "fixer", "reviewer"}
        decision = bridge.call("engines.getLedger")["data"]["routerDecisions"][0]
        assert (decision["role"], decision["provider"], decision["model"]) == ("coder", "openai", "gpt-5")


def test_compatible_engine_follows_the_claude_login_guard(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("deepseek", "claude-compatible", "deepseek-v4", cost_tier="economy")
    store.record_login_check("claude", "Logged out")
    row = _inventory(store, creds=lambda e: True)["deepseek"]
    assert not row["signedInOk"] and row["blocker"] == "Claude login: Logged out"
    store.record_login_check("claude", "Ready")
    assert _inventory(store, creds=lambda e: True)["deepseek"]["signedIn"] == "API key saved"


def test_shows_the_model_that_really_runs(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("codex", "codex", "o3-mini", command_template=json.dumps(["codex", "exec", "{instruction}"]))
    store.upsert_engine("claude", "claude", "sonnet", command_template=json.dumps(["claude", "-p", "{instruction}", "--model", "{model}"]))
    rows = _inventory(store)
    assert rows["codex"]["model"] == ""
    assert rows["claude"]["model"] == "sonnet"


def test_tool_without_a_login_probe_is_not_shown_as_blocked(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("qwen", "qwen", "qwen-coder", cost_tier="standard")
    store.record_login_check("qwen", "Unknown (network)")
    row = _inventory(store)["qwen"]
    assert row["signedInOk"] and row["signedIn"] == "Unknown (network)" and row["ready"]
    store.upsert_engine("fresh", "fresh", "m")
    assert _inventory(store)["fresh"]["signedIn"] == "Not checked yet" and _inventory(store)["fresh"]["ready"]


def test_token_budget_is_named_when_it_is_the_blocker(tmp_path):
    store = _store(tmp_path)
    store.upsert_engine("claude", "claude", "sonnet", budget_json=json.dumps({"max_runs_today": 10, "max_tokens_today": 100}))
    store.record_login_check("claude", "Ready")
    QuotaLedger(store).record_usage("claude", "sonnet", 60, 40, event="run")
    row = _inventory(store)["claude"]
    assert not row["limitOk"] and row["limit"] == "Token budget used for today"
