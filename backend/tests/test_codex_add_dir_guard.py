"""Regression: Codex --add-dir grants on the temp folder or the Codex install hang every shell command."""

from __future__ import annotations

from pathlib import Path

import pytest

from nightshift.runners import TemplateRunner
from nightshift.runners import template as template_module
from nightshift.runners.template import drop_unsafe_codex_add_dirs

WORKDIR = Path(r"D:\DevCache\temp\nightshift-worktrees\p19")
OWNER_TEMPLATE = [
    "codex", "exec", "--approve-for-me",
    "-c", 'model_reasoning_effort="high"',
    "-c", "sandbox_workspace_write.network_access=true",
    "--add-dir", r"D:\DevCache\temp",
    "--add-dir", r"C:\Users\UQAMAR5HG\node",
    "{instruction}",
]


@pytest.fixture(autouse=True)
def _codex_in_node_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(template_module, "resolve_bin", lambda name: r"C:\Users\UQAMAR5HG\node\codex.CMD")


def test_template_runner_drops_temp_and_install_grants() -> None:
    cmd = TemplateRunner("codex", OWNER_TEMPLATE).build_command("do the work", WORKDIR)
    assert "--add-dir" not in cmd
    assert cmd == [
        "codex", "exec", "--approve-for-me",
        "-c", 'model_reasoning_effort="high"',
        "-c", "sandbox_workspace_write.network_access=true",
        "do the work",
    ]


def test_sandbox_and_network_flags_are_kept() -> None:
    cmd = drop_unsafe_codex_add_dirs(list(OWNER_TEMPLATE), WORKDIR)
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd
    assert "--approve-for-me" in cmd and "sandbox_workspace_write.network_access=true" in cmd


def test_unrelated_add_dir_is_kept_and_equals_form_is_handled() -> None:
    cmd = ["codex", "exec", "--add-dir", r"D:\Shared\cache", "--add-dir=" + "D:\\DevCache\\temp\\", "x"]
    assert drop_unsafe_codex_add_dirs(cmd, WORKDIR) == ["codex", "exec", "--add-dir", r"D:\Shared\cache", "x"]


def test_path_match_is_case_insensitive_and_not_a_prefix_match() -> None:
    cmd = ["codex", "exec", "--add-dir", r"d:\devcache\TEMP", "--add-dir", r"D:\DevCache\temp2", "x"]
    assert drop_unsafe_codex_add_dirs(cmd, WORKDIR) == ["codex", "exec", "--add-dir", r"D:\DevCache\temp2", "x"]


def test_other_engines_are_untouched() -> None:
    cmd = ["claude", "-p", "x", "--add-dir", r"D:\DevCache\temp"]
    assert drop_unsafe_codex_add_dirs(cmd, WORKDIR) == cmd
