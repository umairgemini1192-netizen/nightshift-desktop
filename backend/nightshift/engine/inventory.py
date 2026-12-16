"""Who can do what: each configured AI engine, whether it is ready, and which roles it can take (issue 96).

Display only. The router still makes every real decision with its own hard checks; this mirrors the
checks that do not depend on a particular task, so the owner can see a gap before a run hits it.
It reads saved login checks and the local ledger only, so it never starts a CLI.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from nightshift.engine.pipeline_contracts import provider_for_engine
from nightshift.engine.pipeline_economics import BudgetCheckResult
from nightshift.engine.pipeline_review import RISK_CLASS_POLICIES, tier_for_engine
from nightshift.engine.router import effective_model
from nightshift.quota.ledger import QuotaLedger
from nightshift.store import Store

ROLES: tuple[tuple[str, str], ...] = (
    ("planner", "Plan"),
    ("coder", "Code"),
    ("triage", "Triage"),
    ("fixer", "Fix"),
    ("reviewer", "Review"),
)


def login_blocks(state: str) -> bool:
    """The saved login states routing refuses (``Router.check_availability``); anything else may run."""
    return state in ("Logged out", "Not installed") or state.startswith("Limit reached")


def _budget(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def build_engine_inventory(
    store: Store,
    quota: QuotaLedger,
    *,
    latest_logins: dict[str, Any],
    is_installed: Callable[[str], bool],
    has_api_key: Callable[[dict[str, Any]], bool],
    hard_budget: Callable[..., BudgetCheckResult],
) -> list[dict[str, Any]]:
    """``has_api_key`` and ``hard_budget`` are the router's own checks (``Router.has_api_key`` and
    ``PipelineEconomics.check_hard_budgets``), so this table never disagrees with routing."""
    """One row per engine: provider, model, the five readiness checks and the five roles."""
    engines = store.list_engines()
    rows: list[dict[str, Any]] = []
    for eng in engines:
        eng_id = str(eng.get("id") or "")
        runner = str(eng.get("runner") or "")
        model = str(eng.get("model") or "")
        tier = tier_for_engine(eng_id, explicit_tier=str(eng.get("cost_tier") or "") or None)
        provider = provider_for_engine(eng_id if runner == "claude-compatible" else runner)
        enabled = bool(int(eng.get("enabled", 1)))

        installed = is_installed(runner)
        if runner == "claude-compatible":
            # Routing checks the Claude login first for these engines, then the API key.
            claude_login = latest_logins.get("claude")
            claude_state = str(claude_login.get("state") or "") if claude_login else ""
            if login_blocks(claude_state):
                signed_in_ok, signed_in = False, f"Claude login: {claude_state}"
            else:
                signed_in_ok = has_api_key(eng)
                signed_in = "API key saved" if signed_in_ok else "No API key"
        else:
            login = latest_logins.get(eng_id) or latest_logins.get(runner)
            state = str(login.get("state") or "") if login else ""
            # Same rule as routing: only a known-bad state blocks. A tool with no login probe (Qwen) or one
            # not checked yet may still run, so it is not shown as blocked.
            signed_in_ok = not login_blocks(state)
            signed_in = "Signed in" if state == "Ready" else (state or "Not checked yet")

        reset_at = quota.get_reset_at(runner, model)
        allowance = quota.daily_run_allowance(runner, eng.get("budget_json") or "{}")
        for other in engines:
            if other.get("runner") == runner and not other.get("model") and other.get("id") != eng_id:
                cap = quota.daily_run_allowance(runner, other.get("budget_json") or "{}")["allowed"]
                if cap is not None and (allowance["allowed"] is None or cap < allowance["allowed"]):
                    allowance = {**allowance, "allowed": cap}
        within_budget = quota.check_budget_cap(runner, eng.get("budget_json") or "{}") and all(
            quota.check_budget_cap(runner, o.get("budget_json") or "{}")
            for o in engines
            if o.get("runner") == runner and not o.get("model")
        )
        if reset_at is not None:
            limit_ok, limit = False, f"Resting until {reset_at.strftime('%H:%M')}"
        elif not within_budget:
            limit_ok = False
            calls_used_up = allowance["allowed"] is not None and int(allowance["used"] or 0) >= int(allowance["allowed"])
            # Name the call limit only when it is the one used up; otherwise a token budget blocked it.
            limit = (
                f"Daily limit used ({allowance['used']} of {allowance['allowed']})"
                if calls_used_up
                else "Token budget used for today"
            )
        elif allowance["allowed"] is not None:
            limit_ok, limit = True, f"{allowance['used']} of {allowance['allowed']} calls used"
        else:
            limit_ok, limit = True, "No daily limit"

        if not enabled:
            blocker = "Turned off by you"
        elif not installed:
            blocker = "Not installed"
        elif not signed_in_ok:
            blocker = signed_in
        elif not limit_ok:
            blocker = limit
        else:
            blocker = ""

        roles: dict[str, dict[str, Any]] = {}
        for role, _label in ROLES:
            if blocker:
                roles[role] = {"ok": False, "reason": blocker}
                continue
            # Task-independent hard budgets: free-only mode, the nightly cap and the monthly paid cap.
            budget = hard_budget(role=role, engine_id=eng_id, runner=runner, cost_tier=tier)
            if not budget.allowed:
                if (budget.details or {}).get("free_only_mode"):
                    reason = "Paid engine; free-only mode is on"
                else:
                    reason = f"Over the {budget.scope} budget: {budget.reason}"
                roles[role] = {"ok": False, "reason": reason}
                continue
            if tier == "economy":
                # Graduation is per kind of work (risk class). The role is usable if any kind has graduated.
                scores = [store.get_model_score(eng_id, model, role, risk) for risk in RISK_CLASS_POLICIES]
                scores = [sc for sc in scores if sc]
                if not any(int(sc.get("benchmark_graduated") or 0) == 1 for sc in scores):
                    samples = max((int(sc.get("sample_tasks") or 0) for sc in scores), default=0)
                    roles[role] = {"ok": False, "reason": f"Still on trial ({samples} of 10 practice tasks)"}
                    continue
            note = f"Only work {provider} did not write" if role == "reviewer" else ""
            roles[role] = {"ok": True, "reason": note}

        ready = not blocker and any(r["ok"] for r in roles.values())
        rows.append(
            {
                "engineId": eng_id,
                "runner": runner,
                "provider": provider,
                "tier": tier,
                # The model that really runs; empty when the command lets the CLI choose its own.
                "model": effective_model(eng),
                "enabled": enabled,
                "installed": installed,
                "signedIn": signed_in,
                "signedInOk": signed_in_ok,
                "limit": limit,
                "limitOk": limit_ok,
                "ready": ready,
                "blocker": blocker or ("" if ready else "No role allowed"),
                "roles": roles,
            }
        )
    return rows
