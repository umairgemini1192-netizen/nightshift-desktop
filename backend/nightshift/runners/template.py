"""Template runner adapter for dynamic engines configured in the catalogue (BLUEPRINT 5c, 5h)."""

from __future__ import annotations

import json
from pathlib import Path

from nightshift.quota.ledger import QuotaLedger
from nightshift.quota.usage import record_cli_usage
from nightshift.runners.base import IDLE_HANG_MARKER, RunnerResult, run_subprocess_with_timeout


class TemplateRunner:
    """Executes a command template safely without shell interpolation."""

    def __init__(
        self,
        name: str,
        command_template: list[str] | str,
        *,
        quota_ledger: QuotaLedger | None = None,
        quota_patterns: list[str] | None = None,
        env: dict[str, str] | None = None,
        default_model: str = "",
    ) -> None:
        self.name = name
        # Model configured for this engine; used whenever a caller does not pass one.
        self.default_model = default_model
        if isinstance(command_template, str):
            try:
                self.template = json.loads(command_template)
            except Exception:
                self.template = [command_template]
        else:
            self.template = list(command_template)
        self._quota_ledger = quota_ledger
        self._quota_patterns = quota_patterns or []
        self._env = env or {}

    def build_command(
        self,
        prompt: str,
        workdir: Path,
        *,
        model: str | None = None,
        effort: str = "medium",
    ) -> list[str]:
        cmd: list[str] = []
        for token in self.template:
            sub = token.replace("{instruction}", prompt)
            sub = sub.replace("{prompt}", prompt)
            sub = sub.replace("{model}", model or self.default_model or "")
            sub = sub.replace("{effort}", effort or "medium")
            sub = sub.replace("{workdir}", str(workdir))
            cmd.append(sub)
        return cmd

    async def run(
        self,
        prompt: str,
        workdir: Path,
        *,
        model: str | None = None,
        effort: str = "medium",
        timeout_seconds: int = 3600,
    ) -> RunnerResult:
        model = model or self.default_model or None
        cmd = self.build_command(prompt, workdir, model=model, effort=effort)
        rc, out, err, timed_out = run_subprocess_with_timeout(
            cmd, cwd=workdir, timeout_seconds=timeout_seconds, env=self._env, scrub_env=True
        )

        idle_hang = err.startswith(IDLE_HANG_MARKER)
        is_quota = False
        reset_at = None
        if self._quota_ledger is not None:
            quota_text = "" if idle_hang else self._quota_ledger.quota_error_text(rc, out, err, custom_patterns=self._quota_patterns)
            is_quota = not idle_hang and (rc == 127 or bool(quota_text))
            if idle_hang:
                self._quota_ledger.record_usage(self.name, model or "default", event="idle_hang")
            elif is_quota:
                reset_at = self._quota_ledger.record_quota_error(self.name, model or "default", quota_text)
            else:
                record_cli_usage(self._quota_ledger, self.name, model or "default", out)

        return RunnerResult(
            rc=rc,
            stdout=out,
            stderr=err,
            timed_out=timed_out,
            quota_error=is_quota,
            idle_hang=idle_hang,
            reset_at=reset_at,
            command=cmd,
        )
