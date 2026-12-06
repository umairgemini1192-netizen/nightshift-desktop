"""Quota ledger: parses rate-limit errors, tracks cooldowns, and estimates per-run usage.

Implements BLUEPRINT sections 5a, 5c, 5h and 6.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from nightshift.store import Store

QUOTA_PATTERNS = [
    "rate limit",
    "rate_limit",
    "quota exceeded",
    "resource_exhausted",
    "too many requests",
    "429",
    "overloaded",
    "capacity",
    "cooling down",
    "try again later",
    "exhausted your",
    "limit reached",
    "usage limit",
    "resets at",
    "reset at",
    "back at",
    "credit balance",
    "insufficient_quota",
    "quota error",
]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_reset_time(text: str, base_time: datetime | None = None) -> str | None:
    """Extract a reset timestamp from quota error message text if present."""
    now = base_time or _utc_now()
    blob = text.strip()

    # Match ISO timestamp e.g. 2026-11-25T05:30:00 or 2026-11-25 05:30:00
    iso_match = re.search(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", blob)
    if iso_match:
        try:
            val = iso_match.group(1).replace(" ", "T")
            if not val.endswith("Z") and "+" not in val and "-" not in val[10:]:
                val += "Z"
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            pass

    # Match "resets in X min/minutes/s/seconds" or "try again in Xm/s/h"
    delta_match = re.search(r"(?:resets? in|try again in|retry after|wait)\s+(\d+)\s*(s|sec|seconds?|m|min|minutes?|h|hours?)?", blob, re.IGNORECASE)
    if delta_match:
        qty = int(delta_match.group(1))
        unit = (delta_match.group(2) or "s").lower()
        if unit.startswith("h"):
            target = now + timedelta(hours=qty)
        elif unit.startswith("m"):
            target = now + timedelta(minutes=qty)
        else:
            target = now + timedelta(seconds=qty)
        return target.isoformat()

    # Match "reset at HH:MM" or "back at HH:MM" or "back HH:MM"
    time_match = re.search(r"(?:resets? at|reset at|back at|back)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?", blob, re.IGNORECASE)
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2))
        sec = int(time_match.group(3) or 0)
        target = now.replace(hour=hour, minute=minute, second=sec, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target.isoformat()

    return None


_ECHO_END = {"codex", "exec", "assistant", "thinking", "tool", "mcp"}


def _drop_prompt_echo(text: str) -> str:
    """Remove the echoed prompt (the block after a lone ``user`` line) from CLI transcript output.

    Codex prints the whole phase prompt to stderr; words in it such as "capacity" or "limit reached"
    are not errors from the service.
    """
    kept: list[str] = []
    in_echo = False
    for line in text.splitlines():
        word = line.strip().lower()
        if in_echo:
            # A real CLI error line is always kept, even right after the echo, so a genuine quota
            # error is never thrown away with the prompt text.
            if word in _ECHO_END or word.startswith("mcp") or QuotaLedger._is_error_line(line):
                in_echo = False
                kept.append(line)
            continue
        if word == "user":
            in_echo = True
            continue
        kept.append(line)
    return "\n".join(kept)


def _pattern_in(pattern: str, line: str) -> bool:
    """Match a quota phrase; numeric codes such as 429 must stand alone (not inside ids or times)."""
    if pattern.isdigit():
        return re.search(rf"(?<![\w.:-]){re.escape(pattern)}(?![\w.:-])", line) is not None
    return pattern in line


# Ledger rows that are not real AI calls, so they never count toward a daily call limit.
UNCOUNTED_LEDGER_EVENTS = frozenset({"launch_failed"})


class QuotaLedger:
    """Manages AI engine cooldowns, rate-limit error detection, and budget tracking."""

    def __init__(self, store: Store, default_cooldown_seconds: int = 3600) -> None:
        self._store = store
        self._default_cooldown_seconds = default_cooldown_seconds

    @property
    def store(self) -> Store:
        return self._store

    @staticmethod
    def _is_error_line(line: str) -> bool:
        text = line.strip()
        if re.match(r"^(?:\[error\]|(?:api|stream) error\b|(?:error|fatal)\s*[:\[])", text, re.IGNORECASE):
            return True
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                if not isinstance(obj, dict):
                    return False
                status = obj.get("status")
                status_text = str(status).strip().lower()
                return (
                    obj.get("type") == "error"
                    or obj.get("is_error") is True
                    or obj.get("level") == "error"
                    or bool(obj.get("error"))
                    or status_text in {"error", "failed", "failure"}
                    or (status_text.isdecimal() and int(status_text) >= 400)
                )
            except (ValueError, TypeError):
                pass
        return False

    def quota_error_text(
        self,
        rc: int,
        stdout: str,
        stderr: str,
        custom_patterns: list[str] | None = None,
    ) -> str:
        """Return matching CLI error lines, excluding successful output and transcript prose.

        A non-error stdout line is the available indication of a deliverable at this
        layer; the engine separately verifies actual commits and PRs.
        """
        stdout_lines = stdout.splitlines()
        patterns = [p.lower() for p in QUOTA_PATTERNS + (custom_patterns or []) if p]
        has_deliverable = any(line.strip() and not self._is_error_line(line) for line in stdout_lines)
        candidates = [line for line in stdout_lines if self._is_error_line(line) and (rc != 0 or not has_deliverable)]
        candidates += [line for line in _drop_prompt_echo(stderr).splitlines() if rc != 0 or self._is_error_line(line)]
        return "\n".join(line for line in candidates if any(_pattern_in(p, line.lower()) for p in patterns))

    def is_quota_or_transient_error(
        self,
        rc: int,
        stdout: str,
        stderr: str,
        custom_patterns: list[str] | None = None,
    ) -> bool:
        """Return whether eligible CLI error output indicates quota exhaustion."""
        if stderr.startswith("Runner idle hang:"):
            return False
        return rc == 127 or bool(self.quota_error_text(rc, stdout, stderr, custom_patterns))

    def record_quota_error(
        self,
        runner: str,
        model: str,
        error_text: str,
        cooldown_seconds: int | None = None,
    ) -> str:
        """Parse reset time or apply cooldown, persist in runner_ledger, and return reset_at."""
        now = _utc_now()
        parsed_reset = parse_reset_time(error_text, base_time=now)
        if parsed_reset:
            reset_at = parsed_reset
        else:
            sec = cooldown_seconds if cooldown_seconds is not None else self._default_cooldown_seconds
            reset_at = (now + timedelta(seconds=sec)).isoformat()

        self._store.record_ledger_entry(
            runner=runner,
            model=model,
            event="quota_error",
            reset_at=reset_at,
        )
        return reset_at

    def clear_cooldown(self, runner: str) -> int:
        """Forget any active cooldown for a runner (after a successful login check). Returns rows cleared."""
        return self._store.clear_cooldown(runner)

    def record_usage(
        self,
        runner: str,
        model: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
        event: str = "run",
    ) -> None:
        """Record token usage for an engine invocation."""
        self._store.record_ledger_entry(
            runner=runner,
            model=model,
            event=event,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

    def is_cooling_down(self, runner: str, model: str = "") -> bool:
        """Check if the given runner (and optional model) is currently cooling down."""
        reset_str = self._store.get_active_cooldown(runner, model)
        if not reset_str:
            return False
        try:
            reset_dt = datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
            return reset_dt > _utc_now()
        except Exception:
            return False

    def get_cooldown_remaining(self, runner: str, model: str = "") -> float:
        """Return remaining cooldown in seconds, or 0.0 if not cooling down."""
        reset_str = self._store.get_active_cooldown(runner, model)
        if not reset_str:
            return 0.0
        try:
            reset_dt = datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
            remaining = (reset_dt - _utc_now()).total_seconds()
            return max(0.0, remaining)
        except Exception:
            return 0.0

    def get_reset_at(self, runner: str, model: str = "") -> datetime | None:
        """Return the datetime when cooldown expires, or None."""
        reset_str = self._store.get_active_cooldown(runner, model)
        if not reset_str:
            return None
        try:
            return datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
        except Exception:
            return None

    def earliest_cooldown_expiry(self) -> datetime | None:
        """Return the earliest expiration time among all currently active cooldowns."""
        now = _utc_now()
        entries = self._store.get_ledger_entries(limit=100)
        active_resets: list[datetime] = []
        for e in entries:
            reset_str = e.get("reset_at")
            if reset_str:
                try:
                    dt = datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
                    if dt > now:
                        active_resets.append(dt)
                except Exception:
                    continue
        if not active_resets:
            return None
        return min(active_resets)

    def daily_run_allowance(self, runner: str, budget: str | dict[str, Any]) -> dict[str, int | None]:
        """The calls ``check_budget_cap`` allows today and the calls already used, for showing in the app.

        ``allowed`` is ``None`` when no daily run cap is set. The cap is ``max_runs_today`` scaled by
        ``weekly_percent`` (5 runs at 20% allows 1), exactly as ``check_budget_cap`` applies it.
        """
        if isinstance(budget, str):
            try:
                b_data = json.loads(budget) if budget.strip() else {}
            except Exception:
                b_data = {}
        else:
            b_data = budget or {}
        today_start = _utc_now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        used = sum(
            1 for e in self._store.get_ledger_entries(runner=runner, limit=500)
            if str(e.get("created_at", "")) >= today_start and e.get("event") not in UNCOUNTED_LEDGER_EVENTS
        )
        percent = max(0.0, min(100.0, float(b_data.get("weekly_percent", 100)))) / 100.0
        if percent == 0:
            return {"allowed": 0, "used": used}  # check_budget_cap rejects every call at 0%
        max_runs = b_data.get("max_runs_today")
        if max_runs is None:
            return {"allowed": None, "used": used}
        return {"allowed": int(math.ceil(float(max_runs) * percent - 1e-9)), "used": used}

    def check_budget_cap(self, runner: str, budget: str | dict[str, Any]) -> bool:
        """Return True if engine is within budget cap; False if budget cap is exceeded."""
        if isinstance(budget, str):
            try:
                b_data = json.loads(budget) if budget.strip() else {}
            except Exception:
                b_data = {}
        else:
            b_data = budget or {}

        max_runs_today = b_data.get("max_runs_today")
        max_tokens_today = b_data.get("max_tokens_today")

        percent = max(0.0, min(100.0, float(b_data.get("weekly_percent", 100)))) / 100.0
        if percent == 0:
            return False
        if max_runs_today is None and max_tokens_today is None:
            return True

        today_start = _utc_now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        entries = self._store.get_ledger_entries(runner=runner, limit=500)
        today_entries = [
            e for e in entries
            if str(e.get("created_at", "")) >= today_start and e.get("event") not in UNCOUNTED_LEDGER_EVENTS
        ]

        if max_runs_today is not None and len(today_entries) >= float(max_runs_today) * percent:
            return False

        if max_tokens_today is not None:
            total_tokens = sum(int(e.get("tokens_in", 0)) + int(e.get("tokens_out", 0)) for e in today_entries)
            if total_tokens >= float(max_tokens_today) * percent:
                return False

        return True
