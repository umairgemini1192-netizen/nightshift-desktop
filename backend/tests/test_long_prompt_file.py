"""Prompts too long for one command line reach the CLI through a file (WinError 206 fix)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from nightshift.runners import agy, base, claude, codex, gemini, template
from nightshift.runners.base import COMMAND_LINE_SAFE_CHARS, LONG_PROMPT_DIR, command_line_safe

LONG_PROMPT = "Review this diff and reply with JSON.\n" + ("+ added line of code\n" * 4000)  # ~84k chars


def _capture(module, monkeypatch):
    seen: dict = {}

    def fake_run(cmd, cwd=None, **_kwargs):
        seen["cmd"] = list(cmd)
        files = sorted((Path(cwd) / LONG_PROMPT_DIR).glob("*.md")) if cwd else []
        seen["files"] = {f.name: f.read_text(encoding="utf-8") for f in files}
        return 0, '{"ok": true}', "", False

    monkeypatch.setattr(module, "run_subprocess_with_timeout", fake_run)
    return seen


RUNNERS = [
    (claude, lambda: claude.ClaudeRunner()),
    (codex, lambda: codex.CodexRunner()),
    (gemini, lambda: gemini.GeminiRunner()),
    (agy, lambda: agy.AgyRunner()),
    (template, lambda: template.TemplateRunner("claude-t", ["claude", "-p", "{instruction}", "--model", "{model}"])),
]


@pytest.mark.parametrize("module,make", RUNNERS, ids=[m.__name__.rsplit(".", 1)[-1] for m, _ in RUNNERS])
def test_long_prompt_goes_through_a_file(module, make, tmp_path, monkeypatch):
    seen = _capture(module, monkeypatch)
    result = asyncio.run(make().run(LONG_PROMPT, tmp_path))

    assert len(subprocess.list2cmdline(seen["cmd"])) < COMMAND_LINE_SAFE_CHARS
    assert LONG_PROMPT not in seen["cmd"]
    assert list(seen["files"].values()) == [LONG_PROMPT]
    name = next(iter(seen["files"]))
    assert any(f"{LONG_PROMPT_DIR.as_posix()}/{name}" in token for token in seen["cmd"])
    assert result.command == seen["cmd"]
    # The file holds the whole diff, so it is gone once the CLI finishes.
    assert not list((tmp_path / LONG_PROMPT_DIR).glob("*.md"))


@pytest.mark.parametrize("module,make", RUNNERS, ids=[m.__name__.rsplit(".", 1)[-1] for m, _ in RUNNERS])
def test_short_prompt_stays_on_the_command_line(module, make, tmp_path, monkeypatch):
    seen = _capture(module, monkeypatch)
    asyncio.run(make().run("Fix the bug", tmp_path))
    assert "Fix the bug" in seen["cmd"]
    assert seen["files"] == {}
    assert not (tmp_path / LONG_PROMPT_DIR).exists()


def test_file_is_removed_even_when_the_cli_crashes(tmp_path):
    with pytest.raises(RuntimeError):
        with command_line_safe(LONG_PROMPT, tmp_path, lambda text: ["claude", "-p", text]):
            assert len(list((tmp_path / LONG_PROMPT_DIR).glob("*.md"))) == 1
            raise RuntimeError("boom")
    assert not list((tmp_path / LONG_PROMPT_DIR).glob("*.md"))


def test_cmd_shims_use_the_shorter_cmd_exe_limit(tmp_path, monkeypatch):
    prompt = "x" * 10_000  # fits a real .exe, too long for cmd.exe
    monkeypatch.setattr(base, "resolve_bin", lambda name: f"C:/tools/{name}.cmd")
    with command_line_safe(prompt, tmp_path, lambda text: ["gemini", "-p", text]) as cmd:
        assert prompt not in cmd
    monkeypatch.setattr(base, "resolve_bin", lambda name: f"C:/tools/{name}.exe")
    with command_line_safe(prompt, tmp_path, lambda text: ["gemini", "-p", text]) as cmd:
        assert prompt in cmd
