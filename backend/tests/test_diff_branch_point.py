"""The diff guards must see only what the branch changed, not what main gained later."""

from __future__ import annotations

import subprocess
from pathlib import Path

from nightshift.engine.vcs import SubprocessGitGh


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app.txt").write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "feature.txt").write_text("feature work\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feature")
    _git(repo, "checkout", "-q", "main")
    (repo / ".circleci").mkdir()
    (repo / ".circleci" / "config.yml").write_text("version: 2.1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "main moves on")
    _git(repo, "checkout", "-q", "feature")
    return repo


def test_files_main_gained_after_the_branch_was_cut_are_not_blamed_on_it(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    vcs = SubprocessGitGh()
    assert vcs.list_changed_files(repo, base="main") == ["feature.txt"]
    assert [e.path for e in vcs.list_changed_entries(repo, base="main")] == ["feature.txt"]
    diff = vcs.get_diff(repo, base="main")
    assert "feature.txt" in diff
    assert ".circleci" not in diff


def test_a_forbidden_file_the_branch_itself_changes_is_still_reported(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".circleci").mkdir(exist_ok=True)
    (repo / ".circleci" / "config.yml").write_text("version: 2.1\n# edited by the branch\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "branch edits the workflow")
    vcs = SubprocessGitGh()
    changed = vcs.list_changed_files(repo, base="main")
    assert ".circleci/config.yml" in changed
    assert "feature.txt" in changed
