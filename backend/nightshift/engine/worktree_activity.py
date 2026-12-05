"""What the coding agent has changed so far in a phase's worktree, for Mission Control.

Mission Control shows the number of changed files and the time of the last change under the running
step, so a stalled run is visible even while its process keeps using a little CPU. Build output and
dependency folders are left out (see ``WORKTREE_SCAN_SKIP_DIRS``): a build writing there is not progress.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nightshift.runners.base import NO_WINDOW, WORKTREE_SCAN_SKIP_DIRS

WORKTREE_ROOT = Path(os.environ.get("TEMP", os.environ.get("TMP", "/tmp"))) / "nightshift-worktrees"
_CACHE_SECONDS = 15.0
_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_lock = threading.Lock()


def worktree_dir_for_phase(phase_id: str, root: Path | None = None) -> Path:
    return (root or WORKTREE_ROOT) / phase_id.replace("/", "_").replace("\\", "_")


def _git_z(wt: Path, *args: str, nul: bool = True) -> list[str] | None:
    """Run git with NUL-separated output, so non-ASCII or spaced paths come back unquoted."""
    try:
        out = subprocess.run(
            ["git", *args, *(["-z"] if nul else [])], cwd=wt, capture_output=True, timeout=15,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    text = out.stdout.decode("utf-8", errors="surrogateescape")
    parts = text.split(chr(0)) if nul else text.splitlines()
    return [part for part in parts if part.strip()]


def _counts(path: str) -> bool:
    return not any(part in WORKTREE_SCAN_SKIP_DIRS for part in Path(path).parts)


def scan_worktree(wt: Path, base: str = "origin/main") -> dict[str, Any] | None:
    """Changed files (committed since ``base`` plus uncommitted) and the newest change time, or None."""
    if not (wt / ".git").exists():
        return None
    merge_base = _git_z(wt, "merge-base", base, "HEAD", nul=False)
    if not merge_base:
        return None
    # Net change against where the branch left main: committed, staged and unstaged edits together, so a
    # file added and then renamed counts once, under its current name. Untracked files are listed apart.
    tracked = _git_z(wt, "diff", "--name-only", "--no-renames", merge_base[0].strip())
    untracked = _git_z(wt, "ls-files", "--others", "--exclude-standard")
    if tracked is None or untracked is None:
        return None
    paths = {p for p in set(tracked) | set(untracked) if _counts(p)}
    newest = 0.0
    for rel in paths:
        try:
            newest = max(newest, (wt / rel).stat().st_mtime)
        except OSError:
            continue  # deleted files count as changed but have no time
    return {
        "filesChanged": len(paths),
        "lastChangeAt": datetime.fromtimestamp(newest, timezone.utc).isoformat() if newest else None,
    }


def worktree_activity(phase_id: str, root: Path | None = None) -> dict[str, Any] | None:
    """``scan_worktree`` for a phase, cached briefly because Mission Control polls often."""
    wt = worktree_dir_for_phase(phase_id, root)
    key = str(wt)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_SECONDS:
            return hit[1]
    result = scan_worktree(wt)
    with _lock:
        _cache[key] = (now, result)
    return result
