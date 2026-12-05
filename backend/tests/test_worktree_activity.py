"""Mission Control's "files changed so far" signal for the running step."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path

from nightshift.engine import worktree_activity as wa


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    wt = tmp_path / "wt"
    _git(tmp_path, "clone", str(origin), str(wt))
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "t")
    (wt / "README.md").write_text("base", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "base")
    _git(wt, "push", "origin", "main")
    _git(wt, "checkout", "-b", "feat/x")
    return wt


def test_counts_committed_and_uncommitted_files_and_reports_the_newest_change(tmp_path: Path) -> None:
    wt = _repo(tmp_path)
    assert wa.scan_worktree(wt) == {"filesChanged": 0, "lastChangeAt": None}

    (wt / "src").mkdir()
    (wt / "src" / "a.kt").write_text("a", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "a")
    (wt / "src" / "b.kt").write_text("b", encoding="utf-8")  # untracked
    (wt / "README.md").write_text("edited", encoding="utf-8")  # modified, uncommitted
    os.utime(wt / "src" / "b.kt", (1_900_000_000, 1_900_000_000))

    result = wa.scan_worktree(wt)
    assert result is not None
    assert result["filesChanged"] == 3
    assert datetime.fromisoformat(result["lastChangeAt"]).timestamp() == 1_900_000_000


def test_non_ascii_spaced_and_renamed_paths_resolve_to_real_files(tmp_path: Path) -> None:
    wt = _repo(tmp_path)
    (wt / "café.txt").write_text("1", encoding="utf-8")
    (wt / "old name.txt").write_text("x", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "files")
    (wt / "café.txt").write_text("2", encoding="utf-8")  # committed, then modified
    _git(wt, "mv", "old name.txt", "new name.txt")  # staged rename
    os.utime(wt / "café.txt", (1_900_000_100, 1_900_000_100))

    result = wa.scan_worktree(wt)
    assert result is not None
    assert result["filesChanged"] == 2  # café.txt and new name.txt, each once
    assert datetime.fromisoformat(result["lastChangeAt"]).timestamp() == 1_900_000_100


def test_build_output_and_dependencies_are_not_progress(tmp_path: Path) -> None:
    wt = _repo(tmp_path)
    for rel in ("app/build/out.class", ".gradle/cache.bin", "node_modules/x/index.js"):
        path = wt / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    assert wa.scan_worktree(wt) == {"filesChanged": 0, "lastChangeAt": None}


def test_missing_worktree_gives_no_signal_and_results_are_cached(tmp_path: Path, monkeypatch) -> None:
    assert wa.worktree_activity("p-missing", root=tmp_path) is None

    calls: list[Path] = []
    monkeypatch.setattr(wa, "scan_worktree", lambda wt: calls.append(wt) or {"filesChanged": 1, "lastChangeAt": None})
    first = wa.worktree_activity("p/18", root=tmp_path)
    second = wa.worktree_activity("p/18", root=tmp_path)
    assert first == second == {"filesChanged": 1, "lastChangeAt": None}
    assert calls == [tmp_path / "p_18"]


def test_only_the_running_task_carries_the_activity_signal(tmp_path: Path, monkeypatch) -> None:
    from nightshift.modules import pipeline_ledger
    from nightshift.modules.pipeline_ledger import PipelineLedgerService
    from nightshift.runners.base import DEFAULT_IDLE_LIMIT_SECONDS
    from nightshift.store import Store

    monkeypatch.setattr(
        pipeline_ledger, "worktree_activity",
        lambda phase_id: {"filesChanged": 6, "lastChangeAt": "2026-12-05T12:11:00+00:00"},
    )
    with Store(tmp_path / "p.db") as store:
        store.migrate()
        with store.connection:
            store.connection.execute(
                "INSERT INTO projects (id,name,repo,local_path,created_at,updated_at) VALUES ('p','P','r','x','2026-01-01','2026-01-01')"
            )
            store.connection.execute(
                "INSERT INTO plans (id,project_id,title,created_at,updated_at) VALUES ('plan','p','Plan','2026-01-01','2026-01-01')"
            )
            store.connection.execute("INSERT INTO phases (id,plan_id,title,branch) VALUES ('phase','plan','Phase','branch')")
        store.create_task_with_contract(task_id="task", phase_id="phase", plan_id="plan", title="Task", branch="branch")

        def task() -> dict:
            overview = PipelineLedgerService(store).get_overview(project_id="p")
            return next(t for t in overview["activeTasks"] if t["id"] == "task")

        store.connection.execute("UPDATE tasks SET status='RUNNING' WHERE id='task'")
        store.connection.commit()
        running = task()
        assert running["worktreeFilesChanged"] == 6
        assert running["worktreeLastChangeAt"] == "2026-12-05T12:11:00+00:00"
        assert running["idleLimitSeconds"] == DEFAULT_IDLE_LIMIT_SECONDS

        store.connection.execute("UPDATE tasks SET status='REVIEWING' WHERE id='task'")
        store.connection.commit()
        assert "worktreeFilesChanged" not in task()
