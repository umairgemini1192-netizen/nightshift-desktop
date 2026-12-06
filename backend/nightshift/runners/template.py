"""Template runner adapter for dynamic engines configured in the catalogue (BLUEPRINT 5c, 5h)."""

from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath

from nightshift.quota.ledger import QuotaLedger
from nightshift.quota.usage import record_cli_usage
from nightshift.runners.base import IDLE_HANG_MARKER, LAUNCH_FAILED_MARKER, RunnerResult, command_line_safe, resolve_bin, run_subprocess_with_timeout


def _is_within(parent: PureWindowsPath, child: PureWindowsPath) -> bool:
    p = [part.lower() for part in parent.parts]
    c = [part.lower() for part in child.parts]
    return len(p) <= len(c) and c[: len(p)] == p


def drop_unsafe_codex_add_dirs(cmd: list[str], workdir: Path) -> list[str]:
    """Remove ``--add-dir`` grants that make Codex's Windows sandbox hang or weaken it.

    Codex's elevated Windows sandbox re-applies write permission to every ``--add-dir`` folder
    before each shell command. A grant on a folder that contains the phase worktrees (for
    example the shared temp folder, hundreds of thousands of files) can take longer than
    Codex waits, so every command fails with "runner handshake task was cancelled". A grant on
    the folder that holds the Codex program itself would also let the sandbox change the tool.
    The phase folder is already writable, so these two kinds of grant are never needed.
    """
    if not cmd or Path(cmd[0]).stem.lower() != "codex":
        return cmd
    work = PureWindowsPath(str(workdir))
    codex_bin = resolve_bin("codex")
    install = PureWindowsPath(codex_bin).parent if codex_bin else None
    cleaned: list[str] = []
    i = 0
    while i < len(cmd):
        token = cmd[i]
        value: str | None = None
        width = 1
        if token == "--add-dir" and i + 1 < len(cmd):
            value, width = cmd[i + 1], 2
        elif token.startswith("--add-dir="):
            value = token.split("=", 1)[1]
        if value is not None:
            target = PureWindowsPath(value.strip().strip("\"'"))
            if _is_within(target, work) or (install is not None and _is_within(target, install)):
                i += width
                continue
        cleaned.append(token)
        i += 1
    return cleaned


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
        return drop_unsafe_codex_add_dirs(cmd, workdir)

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
        with command_line_safe(prompt, workdir, lambda text: self.build_command(text, workdir, model=model, effort=effort)) as cmd:
            rc, out, err, timed_out = run_subprocess_with_timeout(
                cmd, cwd=workdir, timeout_seconds=timeout_seconds, env=self._env, scrub_env=True
            )

        idle_hang = err.startswith(IDLE_HANG_MARKER)
        is_quota = False
        reset_at = None
        if self._quota_ledger is not None:
            quota_text = "" if idle_hang else self._quota_ledger.quota_error_text(rc, out, err, custom_patterns=self._quota_patterns)
            is_quota = not idle_hang and (rc == 127 or bool(quota_text))
            if err.startswith(LAUNCH_FAILED_MARKER):
                is_quota = False
                self._quota_ledger.record_usage(self.name, model or "default", event="launch_failed")
            elif idle_hang:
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
