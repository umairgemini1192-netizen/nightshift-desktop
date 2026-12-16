"""Night-Shift delivers an agent's local commits when the agent could not reach GitHub."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import MergeGate
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh, SubprocessGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner
from nightshift.store import Store


def _ok_login_runner(cmd: list[str], timeout: int) -> tuple[int, str, str, bool]:
    return (0, '{"loggedIn": true}\nLogged in to github.com\nOK', "", False)


@pytest.mark.asyncio
async def test_local_only_commits_are_pushed_and_get_a_pr_instead_of_a_no_op(tmp_path: Path) -> None:
    with Store(tmp_path / "deliver.db") as store:
        store.migrate()
        events = EventBus(store)
        quota = QuotaLedger(store)
        vcs = FakeGitGh()

        def on_call(prompt: str, wd: Path, model: str | None, effort: str) -> None:
            # p1's agent commits locally but cannot push; p2's agent produces nothing at all.
            if "p1" in str(wd):
                vcs.local_commits["feat/p1"] = "sha_local_p1"

        runners = {"agy": FakeRunner(name="agy", on_call=on_call)}
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(
            store, events, quota, vcs=vcs, runners=runners, login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
        )
        engine.scheduler.max_implement_attempts = 1
        project = ProjectConfig(id="p_deliver", name="Deliver", repo="o/r", local_path=tmp_path / "repo", output_dir=tmp_path / "out")
        project.local_path.mkdir()
        phases = [
            PhaseDefinition(id="p1", title="P1 Local only", branch="feat/p1", position=1),
            PhaseDefinition(id="p2", title="P2 Nothing", branch="feat/p2", position=2),
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                rows = await engine.execute_plan(project, phases, plan_id="plan_deliver")

        by_id = {r["phase_id"]: r["status"] for r in rows}
        assert by_id["p1"] == "COMPLETED"
        assert "feat/p1" in vcs.merged_prs
        assert by_id["p2"] == "PARKED"
        assert "feat/p2" not in vcs.prs and "feat/p2" not in vcs.merged_prs
        assert {c["branch"] for c in vcs.delivery_calls} >= {"feat/p1", "feat/p2"}
        assert any(e["kind"] == "runner.delivered" and e["phase_id"] == "p1" for e in store.list_events(limit=500))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_real_delivery_commits_uncommitted_work_pushes_and_skips_an_empty_branch(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    wt = tmp_path / "wt"
    _git(tmp_path, "clone", str(origin), str(wt))
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "t")
    (wt / "a.txt").write_text("a", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "base")
    _git(wt, "push", "origin", "main")
    _git(wt, "checkout", "-b", "feat/x")

    client = SubprocessGitGh()
    with patch.object(client, "list_prs_for_branch", return_value=[{"number": 7, "url": "u", "state": "OPEN"}]):
        ok, note = client.deliver_local_work("o/r", wt, "feat/x", "T", "B")
        assert ok is False and "No commits beyond main" in note

        (wt / "b.txt").write_text("b", encoding="utf-8")  # left uncommitted by the agent
        ok, note = client.deliver_local_work("o/r", wt, "feat/x", "T", "B")
    assert ok is True and "already open" in note
    assert _git(wt, "status", "--porcelain") == ""
    assert _git(origin, "rev-parse", "refs/heads/feat/x") == _git(wt, "rev-parse", "HEAD")

    ok, note = client.deliver_local_work("o/r", wt, "main", "T", "B")
    assert ok is False and "protected" in note


def test_push_fixer_work_pushes_and_never_raises(tmp_path: Path) -> None:
    from nightshift.engine.ci import CiPipelineManager

    vcs = FakeGitGh()
    mgr = CiPipelineManager.__new__(CiPipelineManager)
    mgr.vcs = vcs
    mgr.push_fixer_work(tmp_path, "feat/x", "review fix round 1")
    assert vcs.checkpoints[-1]["message"] == "nightshift: review fix round 1"
    assert vcs.branches["feat/x"] == vcs.checkpoints[-1]["sha"]

    def boom(*_a: object, **_k: object) -> str:
        raise RuntimeError("network down")

    vcs.create_checkpoint_commit_and_push = boom  # type: ignore[method-assign]
    mgr.push_fixer_work(tmp_path, "feat/x", "review fix round 2")  # logged, not raised
