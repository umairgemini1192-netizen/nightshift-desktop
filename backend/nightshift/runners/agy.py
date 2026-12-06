"""Antigravity CLI runner adapter (BLUEPRINT 5, 5c)."""

from __future__ import annotations

from pathlib import Path

from nightshift.quota.ledger import QuotaLedger
from nightshift.quota.usage import record_cli_usage
from nightshift.runners.base import IDLE_HANG_MARKER, LAUNCH_FAILED_MARKER, RunnerResult, command_line_safe, run_subprocess_with_timeout


class AgyRunner:
    """Invokes the Antigravity CLI with proven unattended flags."""

    name = "agy"

    def __init__(self, quota_ledger: QuotaLedger | None = None) -> None:
        self._quota_ledger = quota_ledger

    def build_command(
        self,
        prompt: str,
        *,
        model: str | None = None,
        effort: str = "medium",
        extra_args: list[str] | None = None,
    ) -> list[str]:
        # Headless print mode auto-denies shell tools (git/gh) yet still exits 0,
        # so permissions must be pre-approved like claude/gemini.
        cmd = ["agy", "-p", prompt, "--dangerously-skip-permissions"]
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if extra_args:
            cmd.extend(extra_args)
        return cmd

    async def run(
        self,
        prompt: str,
        workdir: Path,
        *,
        model: str | None = None,
        effort: str = "medium",
        timeout_seconds: int = 3600,
        env: dict[str, str] | None = None,
        extra_args: list[str] | None = None,
    ) -> RunnerResult:
        with command_line_safe(prompt, workdir, lambda text: self.build_command(text, model=model, effort=effort, extra_args=extra_args)) as cmd:
            rc, out, err, timed_out = run_subprocess_with_timeout(
                cmd, cwd=workdir, timeout_seconds=timeout_seconds, env=env, scrub_env=True
            )

        idle_hang = err.startswith(IDLE_HANG_MARKER)
        is_quota = False
        reset_at = None
        if self._quota_ledger is not None:
            quota_text = "" if idle_hang else self._quota_ledger.quota_error_text(rc, out, err)
            is_quota = not idle_hang and (rc == 127 or bool(quota_text))
            if rc == 0 and not timed_out and not is_quota:
                record_cli_usage(self._quota_ledger, self.name, model or "default", out)
            if err.startswith(LAUNCH_FAILED_MARKER):
                is_quota = False
                self._quota_ledger.record_usage(self.name, model or "default", event="launch_failed")
            elif idle_hang:
                self._quota_ledger.record_usage(self.name, model or "default", event="idle_hang")
            elif is_quota:
                reset_at = self._quota_ledger.record_quota_error(self.name, model or "default", quota_text)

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
