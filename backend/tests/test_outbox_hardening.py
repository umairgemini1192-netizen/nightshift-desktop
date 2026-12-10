"""Regression tests for outbox hardening (G1-G10, issue #115)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import MergeGate
from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.pipeline_orchestrator import (
    InvalidTransitionError,
    LeaseConflictError,
    TaskOrchestrator,
)
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh, SubprocessGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.base import RunnerResult
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store


def _ok_login_runner(cmd: list[str], timeout: int) -> tuple[int, str, str, bool]:
    return (0, '{"loggedIn": true}\nLogged in to github.com\nOK', "", False)


def _setup_project_plan_phase_task(
    store: Store,
    tmp_path: Path,
    *,
    phase_id: str = "p1",
    task_id: str = "task-p1",
    branch: str = "feat/p1",
    phase_status: str = "pending",
    release_after_merge: int = 0,
    pr_number: int | None = None,
    plan_id: str = "plan-1",
    project_id: str = "proj-1",
    repo: str = "owner/repo",
) -> tuple[ProjectConfig, PhaseDefinition, dict[str, Any]]:
    if store.get_project(project_id) is None:
        store.create_project(project_id, "Test Project", repo, str(tmp_path), output_dir=str(tmp_path / "out"))
    if store.get_plan(plan_id) is None:
        store.create_plan(plan_id, project_id, "Plan 1")
    store.upsert_phase(
        phase_id=phase_id,
        plan_id=plan_id,
        title=f"Phase {phase_id}",
        branch=branch,
        status=phase_status,
        pr_number=pr_number,
        release_after_merge=release_after_merge,
    )
    task, _ = store.create_task_with_contract(
        task_id=task_id,
        phase_id=phase_id,
        plan_id=plan_id,
        title=f"Task {phase_id}",
        branch=branch,
    )
    project = ProjectConfig(
        id=project_id,
        name="Test Project",
        repo=repo,
        local_path=tmp_path,
        output_dir=tmp_path / "out",
        required_ci_jobs=["desktop-gates", "desktop-backend"],
        artifact_glob="*.zip",
        smoke_command="nightshift-desktop-selftest",
    )
    phase = PhaseDefinition(
        id=phase_id,
        title=f"Phase {phase_id}",
        branch=branch,
        auto_merge=True,
        release_after_merge=bool(release_after_merge),
    )
    return project, phase, task


def _valid_jobs(sha: str, *, branch: str = "main", with_artifact: bool = False) -> list[CiJobCheck]:
    arts = [CiArtifact(path="out/NightShift-v1.zip", size_bytes=512, build_id="b-2")] if with_artifact else []
    return [
        CiJobCheck(
            name="desktop-gates",
            status="success",
            commit_sha=sha,
            build_id="b-1",
            duration_seconds=8.0,
            is_gate_job=True,
            branch=branch,
        ),
        CiJobCheck(
            name="desktop-backend",
            status="success",
            commit_sha=sha,
            build_id="b-2",
            duration_seconds=25.0,
            artifacts=arts,
            branch=branch,
        ),
    ]


# ---------------------------------------------------------------------------
# Stage 1: Reconcile before retry (G1, G3, G10, G4, G6, G5, G7)
# ---------------------------------------------------------------------------


def test_g1_merge_intent_reads_op_kind_and_stamps_started_at(tmp_path: Path) -> None:
    """G1: _finish_merged_delivery must check op_kind (not op_type) and update_phase stamps started_at."""
    with Store(tmp_path / "g1.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, release_after_merge=0)
        orch = TaskOrchestrator(store)
        tok = orch.acquire_lease(task["id"])
        orch.begin_remote_operation(
            task_id=task["id"],
            op_kind="pr_merge",
            idempotency_key=f"pr_merge:{task['id']}:10:sha10",
            lease_token=tok,
            target_ref="10",
        )
        orch.release_lease(task["id"], tok)

        vcs = FakeGitGh()
        vcs.commit_ci_checks["merge_g1"] = _valid_jobs("merge_g1", branch="main")
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=vcs)

        # Phase was pending with started_at=None, but remote_operations has pr_merge -> NOT historic!
        res = engine._finish_merged_delivery(
            project,
            phase,
            {"number": 10, "mergeCommit": {"oid": "merge_g1"}},
            "none",
        )
        assert res["status"] == "COMPLETED", res

        # update_phase transitioning out of pending must stamp started_at
        store.upsert_phase("p2", "plan-1", "P2", "feat/p2", status="pending")
        updated = store.update_phase("p2", status="preparing_worktree")
        assert updated.get("started_at"), "started_at must be stamped when phase leaves pending"


@pytest.mark.asyncio
async def test_g3_ambiguous_remote_op_stays_blocked_without_retry_or_main_refresh(tmp_path: Path) -> None:
    """G3: ambiguous_remote_operation must not auto-retry or trigger _refresh_branch_from_main."""
    with Store(tmp_path / "g3.db") as store:
        store.migrate()
        project, phase1, task1 = _setup_project_plan_phase_task(
            store, tmp_path, phase_id="p1", task_id="task-p1", branch="feat/p1"
        )
        _, phase2, task2 = _setup_project_plan_phase_task(
            store, tmp_path, phase_id="p2", task_id="task-p2", branch="feat/p2"
        )
        orch = TaskOrchestrator(store)
        tok1 = orch.acquire_lease(task1["id"])
        orch.transition(
            task1["id"],
            "BLOCKED",
            idempotency_key="g3-blk-1",
            reason="ambiguous merge",
            updates={"block_reason": "ambiguous_remote_operation"},
            lease_token=tok1,
        )
        orch.release_lease(task1["id"], tok1)
        store.park_phase("p1", "Merge failed: timeout", "Reconcile manually")

        # Second phase has an ambiguous remote_operations row even if block_reason is merge_failed
        tok2 = orch.acquire_lease(task2["id"])
        orch.begin_remote_operation(
            task_id=task2["id"],
            op_kind="pr_merge",
            idempotency_key="pr_merge:task-p2:22:sha22",
            lease_token=tok2,
            target_ref="22",
        )
        orch.complete_remote_operation(
            "pr_merge:task-p2:22:sha22",
            status="ambiguous",
            result={"error": "502"},
            lease_token=tok2,
        )
        orch.transition(
            task2["id"],
            "BLOCKED",
            idempotency_key="g3-blk-2",
            reason="merge_failed",
            updates={"block_reason": "merge_failed"},
            lease_token=tok2,
        )
        orch.release_lease(task2["id"], tok2)
        store.park_phase("p2", "Merge failed: 502", "Reconcile manually")

        vcs = FakeGitGh()
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=vcs)
        engine._park_retry_delays = (0.01,)

        assert engine._is_transient_park(phase1) is False
        assert engine._needs_main_refresh(phase1) is False
        assert engine._is_transient_park(phase2) is False
        assert engine._needs_main_refresh(phase2) is False

        executed: list[str] = []

        async def _forbid_exec(*args: Any, **kwargs: Any) -> dict[str, Any]:
            executed.append("called")
            return {"status": "PARKED"}

        with patch.object(engine, "_execute_phase", side_effect=_forbid_exec):
            stopped = await engine._retry_transient_parks(
                project,
                [phase1, phase2],
                {"p1": phase1, "p2": phase2},
                "plan-1",
                {"p1", "p2"},
                set(),
                [],
            )
        assert stopped is False
        assert executed == []
        assert vcs.main_merges == []


@pytest.mark.asyncio
async def test_g10_post_merge_uses_get_pr_state_and_blocks_ambiguous_on_missing_sha(tmp_path: Path) -> None:
    """G10: post-merge lookup must use get_pr_state(pr_number), not find_merged_pr, and mark ambiguous if unverifiable."""

    class _BranchDeletingFakeVcs(FakeGitGh):
        def __init__(self, *, pr_state_mode: str = "ok") -> None:
            super().__init__()
            self.pr_state_mode = pr_state_mode

        def find_merged_pr(self, repo: str, branch: str) -> dict[str, Any] | None:
            # Simulate deleted remote branch after merge where head lookup returns None
            return None

        def get_pr_state(self, repo: str, pr_number: int) -> dict[str, Any] | None:
            current = super().get_pr_state(repo, pr_number)
            if current and str(current.get("state", "")).upper() == "OPEN":
                return current
            if self.pr_state_mode == "error":
                raise RuntimeError("502 Bad Gateway")
            if self.pr_state_mode == "missing_sha":
                return {"number": pr_number, "state": "MERGED", "mergeCommit": {}}
            return {
                "number": pr_number,
                "url": f"https://github.com/{repo}/pull/{pr_number}",
                "state": "MERGED",
                "mergeCommit": {"oid": "sha_verified_g10"},
            }

    # Case A: deleted branch still resolves merge_sha via get_pr_state
    with Store(tmp_path / "g10a.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g10a")
        vcs = _BranchDeletingFakeVcs(pr_state_mode="ok")
        vcs.add_pr("feat/g10a", number=101, head_sha="head_101")
        vcs.commit_ci_checks["head_101"] = _valid_jobs("head_101", branch="feat/g10a")
        vcs.commit_ci_checks["sha_verified_g10"] = _valid_jobs("sha_verified_g10", branch="main")
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, '{"verdict":"APPROVE","summary":"OK","findings":[]}', "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                rows = await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert rows[0]["status"] == "COMPLETED", rows[0]
        assert store.get_task(task["id"])["merge_sha"] == "sha_verified_g10"
        op = store.get_remote_operation(f"pr_merge:{task['id']}:101:head_101")
        assert op is not None and op["status"] == "succeeded"

    # Case B: get_pr_state error or missing mergeCommit.oid must fail closed to ambiguous
    with Store(tmp_path / "g10b.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g10b")
        vcs = _BranchDeletingFakeVcs(pr_state_mode="missing_sha")
        vcs.add_pr("feat/g10b", number=102, head_sha="head_102")
        vcs.commit_ci_checks["head_102"] = _valid_jobs("head_102", branch="feat/g10b")
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, '{"verdict":"APPROVE","summary":"OK","findings":[]}', "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                rows = await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert rows[0]["status"] == "PARKED", rows[0]
        op = store.get_remote_operation(f"pr_merge:{task['id']}:102:head_102")
        assert op is not None and op["status"] == "ambiguous"
        t_after = store.get_task(task["id"])
        assert t_after["status"] == "BLOCKED" and t_after["block_reason"] == "ambiguous_remote_operation"


@pytest.mark.parametrize("initial_op_status", ["pending", "ambiguous"])
def test_g4_crash_after_merge_reconciles_pr_merge_and_advances_approved_to_merged(
    tmp_path: Path, initial_op_status: str
) -> None:
    """G4: crash between merge_pr success and DB update must converge pr_merge and APPROVED -> MERGED -> RELEASED."""
    with Store(tmp_path / f"g4_{initial_op_status}.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(
            store, tmp_path, phase_status="merging", pr_number=44, release_after_merge=1
        )
        orch = TaskOrchestrator(store)
        tok = orch.acquire_lease(task["id"])
        orch.transition(task["id"], "RUNNING", idempotency_key="g4-1", reason="run", lease_token=tok)
        orch.transition(
            task["id"],
            "VERIFYING",
            idempotency_key="g4-2",
            reason="pr",
            updates={"pr_number": 44, "head_sha": "head_44"},
            lease_token=tok,
        )
        orch.transition(task["id"], "REVIEWING", idempotency_key="g4-3", reason="rev", lease_token=tok)
        orch.transition(
            task["id"],
            "APPROVED",
            idempotency_key="g4-4",
            reason="ok",
            updates={"approved_sha": "head_44"},
            lease_token=tok,
        )
        op_key = f"pr_merge:{task['id']}:44:head_44"
        orch.begin_remote_operation(
            task_id=task["id"],
            op_kind="pr_merge",
            idempotency_key=op_key,
            lease_token=tok,
            target_ref="44",
        )
        if initial_op_status == "ambiguous":
            orch.complete_remote_operation(op_key, status="ambiguous", result={"error": "crash"}, lease_token=tok)
        orch.release_lease(task["id"], tok)

        vcs = FakeGitGh()
        vcs.artifacts_to_create = ["NightShift-v1.zip"]
        vcs.commit_ci_checks["merge_44"] = _valid_jobs("merge_44", branch="main", with_artifact=True)
        # Seed an already-complete release for merge_44 so adopted_release path runs
        import hashlib

        art_bytes = b"PK\x03\x04mock_zip_content"
        art_sha = hashlib.sha256(art_bytes).hexdigest()
        vcs.releases.append(
            {
                "repo": "owner/repo",
                "tag": "v1.0.0-preview.9",
                "body": f"Notes\n<!-- nightshift-merge-sha: merge_44 -->\n{art_sha}  NightShift-v1.zip\n",
                "notes": f"Notes\n<!-- nightshift-merge-sha: merge_44 -->\n{art_sha}  NightShift-v1.zip\n",
                "assets": [{"name": "NightShift-v1.zip"}, {"name": "SHA256SUMS.txt"}],
            }
        )
        from nightshift.engine.release import SmokeTestResult

        engine = EngineStateMachine(
            store,
            EventBus(store),
            QuotaLedger(store),
            vcs=vcs,
            smoke_runner=lambda cmd, art, tag, to: SmokeTestResult(
                passed=True, status="passed", detail="OK", command=cmd, verified_at="2026-12-09T01:00:00Z"
            ),
        )
        res = engine._finish_merged_delivery(
            project,
            phase,
            {"number": 44, "state": "MERGED", "mergeCommit": {"oid": "merge_44"}},
            "none",
        )
        assert res["status"] == "COMPLETED", res
        op_after = store.get_remote_operation(op_key)
        assert op_after is not None and op_after["status"] == "succeeded"
        t_after = store.get_task(task["id"])
        assert t_after is not None and t_after["status"] == "RELEASED"
        assert t_after["merge_sha"] == "merge_44"


def test_g6_cross_task_rejection_preserved_success_and_reconcile_before_takeover(tmp_path: Path) -> None:
    """G6: reject key hijack across tasks/kinds, preserve terminal succeeded, and reconcile before takeover."""
    with Store(tmp_path / "g6.db") as store:
        store.migrate()
        _, _, task_a = _setup_project_plan_phase_task(store, tmp_path, phase_id="pa", task_id="task-a", branch="feat/a")
        _, _, task_b = _setup_project_plan_phase_task(store, tmp_path, phase_id="pb", task_id="task-b", branch="feat/b")
        orch = TaskOrchestrator(store)
        tok_a = orch.acquire_lease("task-a", worker_pid=101, lease_seconds=600)
        tok_b = orch.acquire_lease("task-b", worker_pid=102, lease_seconds=600)

        key_a = "pr_merge:shared:77:sha77"
        orch.begin_remote_operation(
            task_id="task-a",
            op_kind="pr_merge",
            idempotency_key=key_a,
            lease_token=tok_a,
            target_ref="77",
        )

        # Cross-task hijack must fail
        with pytest.raises(InvalidTransitionError):
            orch.begin_remote_operation(
                task_id="task-b",
                op_kind="pr_merge",
                idempotency_key=key_a,
                lease_token=tok_b,
                target_ref="77",
            )
        # Cross-op_kind mismatch must fail
        with pytest.raises(InvalidTransitionError):
            orch.begin_remote_operation(
                task_id="task-a",
                op_kind="pr_create",
                idempotency_key=key_a,
                lease_token=tok_a,
                target_ref="feat/a",
            )

        # A replacement worker cannot steal a pending row via begin_remote_operation without reconciliation
        past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        with store.connection:
            store.connection.execute("UPDATE tasks SET lease_expires_at = ? WHERE id = ?", (past, "task-a"))
        tok_a2 = orch.acquire_lease("task-a", worker_pid=201, lease_seconds=600)

        with pytest.raises(LeaseConflictError):
            orch.begin_remote_operation(
                task_id="task-a",
                op_kind="pr_merge",
                idempotency_key=key_a,
                lease_token=tok_a2,
                target_ref="77",
            )

        # Reconcile pending row with remote lookup -> if OPEN, takes over and returns proceed
        res_open = orch.reconcile_merge_outcome(
            task_id="task-a",
            pr_number=77,
            approved_sha="sha77",
            lease_token=tok_a2,
            pr_state_lookup=lambda: {"number": 77, "state": "OPEN", "headRefOid": "sha77"},
        )
        # Note: reconcile_merge_outcome uses key f"pr_merge:{task_id}:{pr_number}:{approved_sha}"
        # Now test the exact key used by reconcile_merge_outcome with takeover + succeeded preservation:
        rec_key = "pr_merge:task-a:77:sha77"
        assert res_open.action == "proceed"

        # Expire tok_a2 while rec_key is pending -> tok_a3 reconciles and discovers MERGED
        with store.connection:
            store.connection.execute("UPDATE tasks SET lease_expires_at = ? WHERE id = ?", (past, "task-a"))
        tok_a3 = orch.acquire_lease("task-a", worker_pid=202, lease_seconds=600)

        with pytest.raises(LeaseConflictError):
            orch.begin_remote_operation(
                task_id="task-a",
                op_kind="pr_merge",
                idempotency_key=rec_key,
                lease_token=tok_a3,
                target_ref="77",
            )

        res_merged = orch.reconcile_merge_outcome(
            task_id="task-a",
            pr_number=77,
            approved_sha="sha77",
            lease_token=tok_a3,
            pr_state_lookup=lambda: {"number": 77, "state": "MERGED", "mergeCommit": {"oid": "merge_77"}},
        )
        assert res_merged.action == "adopted_merged_pr"
        assert store.get_remote_operation(rec_key)["status"] == "succeeded"

        # Terminal succeeded row must NEVER be downgraded on a later remote API failure
        res_after_err = orch.reconcile_merge_outcome(
            task_id="task-a",
            pr_number=77,
            approved_sha="sha77",
            lease_token=tok_a3,
            pr_state_lookup=lambda: (_ for _ in ()).throw(RuntimeError("503 Service Unavailable")),
        )
        assert res_after_err.action == "adopted_merged_pr"
        assert res_after_err.data["merge_sha"] == "merge_77"
        assert store.get_remote_operation(rec_key)["status"] == "succeeded"


def test_g5_list_releases_paginates_next_preview_tag_fails_loud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """G5a: list_releases must paginate (>40) and next_preview_tag must fail loudly on error."""
    sub = SubprocessGitGh()
    page1 = [{"tag_name": f"v1.0.0-preview.{i}", "name": f"r{i}", "body": "", "assets": []} for i in range(1, 41)]
    page2 = [{"tag_name": f"v1.0.0-preview.{i}", "name": f"r{i}", "body": "", "assets": []} for i in range(41, 46)]
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        seen_cmds.append(list(cmd))
        return 0, json.dumps(page1) + json.dumps(page2), "", False

    monkeypatch.setattr("nightshift.engine.vcs.run_subprocess_with_timeout", fake_run)
    releases = sub.list_releases("owner/repo")
    assert len(releases) == 45
    assert "--paginate" in seen_cmds[0]
    assert "per_page=100" in " ".join(seen_cmds[0])
    assert sub.next_preview_tag("owner/repo") == "v1.0.0-preview.46"

    monkeypatch.setattr(
        "nightshift.engine.vcs.run_subprocess_with_timeout",
        lambda *_a, **_k: (1, "", "502 Bad Gateway", False),
    )
    with pytest.raises(RuntimeError):
        sub.next_preview_tag("owner/repo")


def test_g5_publish_exception_marks_release_ambiguous_and_refuses_when_task_is_none(tmp_path: Path) -> None:
    """G5b/c: publish_verified_release exception marks release rows ambiguous & blocks task; task is None refuses publish."""
    # Exception during publish -> rows ambiguous + task BLOCKED
    with Store(tmp_path / "g5_err.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(
            store, tmp_path, phase_status="merging", pr_number=55, release_after_merge=1
        )
        orch = TaskOrchestrator(store)
        tok = orch.acquire_lease(task["id"])
        orch.transition(task["id"], "RUNNING", idempotency_key="g5-1", reason="r", lease_token=tok)
        orch.transition(task["id"], "VERIFYING", idempotency_key="g5-2", reason="v", updates={"pr_number": 55, "head_sha": "h55"}, lease_token=tok)
        orch.transition(task["id"], "REVIEWING", idempotency_key="g5-3", reason="rv", lease_token=tok)
        orch.transition(task["id"], "APPROVED", idempotency_key="g5-4", reason="a", updates={"approved_sha": "h55"}, lease_token=tok)
        orch.transition(task["id"], "MERGED", idempotency_key="g5-5", reason="m", updates={"merge_sha": "merge_55"}, lease_token=tok)
        orch.release_lease(task["id"], tok)

        vcs = FakeGitGh()
        vcs.artifacts_to_create = ["NightShift-v1.zip"]
        vcs.commit_ci_checks["merge_55"] = _valid_jobs("merge_55", branch="main", with_artifact=True)
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=vcs)

        with patch.object(engine.release_mgr, "publish_verified_release", side_effect=RuntimeError("timeout after tag")):
            res = engine._finish_merged_delivery(
                project, phase, {"number": 55, "mergeCommit": {"oid": "merge_55"}}, "none"
            )
        assert res["status"] == "PARKED"
        rel_op = store.get_remote_operation(f"release_create:{task['id']}:merge_55")
        asset_op = store.get_remote_operation(f"release_asset_upload:{task['id']}:merge_55")
        assert rel_op is not None and rel_op["status"] == "ambiguous"
        assert asset_op is not None and asset_op["status"] == "ambiguous"
        t_after = store.get_task(task["id"])
        assert t_after is not None and t_after["status"] == "BLOCKED"
        assert t_after["block_reason"] == "ambiguous_remote_operation"

    # task is None -> refuse to publish
    with Store(tmp_path / "g5_notask.db") as store:
        store.migrate()
        store.create_project("proj-1", "Test", "owner/repo", str(tmp_path), output_dir=str(tmp_path / "out"))
        store.create_plan("plan-1", "proj-1", "Plan")
        store.upsert_phase("p-notask", "plan-1", "No Task", "feat/notask", status="merging", release_after_merge=1)
        vcs = FakeGitGh()
        vcs.artifacts_to_create = ["NightShift-v1.zip"]
        vcs.commit_ci_checks["merge_nt"] = _valid_jobs("merge_nt", branch="main", with_artifact=True)
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=vcs)
        project = ProjectConfig(
            id="proj-1",
            name="Test",
            repo="owner/repo",
            local_path=tmp_path,
            output_dir=tmp_path / "out",
            required_ci_jobs=["desktop-gates", "desktop-backend"],
            artifact_glob="*.zip",
        )
        phase = PhaseDefinition(id="p-notask", title="No Task", branch="feat/notask", release_after_merge=True)
        res = engine._finish_merged_delivery(project, phase, {"number": 56, "mergeCommit": {"oid": "merge_nt"}}, "none")
        assert res["status"] == "PARKED"
        assert len(vcs.releases) == 0


@pytest.mark.asyncio
async def test_g7_pr_create_completed_revert_recorded_lease_before_worktree_and_strict_pr_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G7: mark pr_create succeeded, record revert_pr_create, acquire lease before prepare_worktree, raise on PR lookup API error."""
    # (a) & (c): lease held during prepare_worktree, and pr_create marked succeeded after open PR verified
    with Store(tmp_path / "g7a.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g7a")
        vcs = FakeGitGh()
        seen_lease_in_prepare: list[str | None] = []
        orig_prepare = vcs.prepare_worktree

        def wrapped_prepare(*args: Any, **kwargs: Any) -> Path:
            row = store.get_task(task["id"])
            seen_lease_in_prepare.append(row.get("lease_token") if row else None)
            return orig_prepare(*args, **kwargs)

        vcs.prepare_worktree = wrapped_prepare  # type: ignore[method-assign]

        def on_call(*_a: Any, **_k: Any) -> None:
            vcs.local_commits["feat/g7a"] = "head_g7a"
            vcs.commit_ci_checks["head_g7a"] = _valid_jobs("head_g7a", branch="feat/g7a")

        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, '{"verdict":"APPROVE","summary":"OK","findings":[]}', "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner(name="agy", on_call=on_call), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        vcs.commit_ci_checks["sha_merge_123"] = _valid_jobs("sha_merge_123", branch="main")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                rows = await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert rows[0]["status"] == "COMPLETED", rows[0]
        assert seen_lease_in_prepare and seen_lease_in_prepare[0], "lease must be acquired before prepare_worktree"
        pr_op = store.get_remote_operation(f"pr_create:{task['id']}:feat/g7a")
        assert pr_op is not None and pr_op["status"] == "succeeded"

    # (b): revert_pr_create recorded in remote_operations on post-merge failure
    with Store(tmp_path / "g7b.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(
            store, tmp_path, branch="feat/g7b", phase_status="merging", pr_number=70
        )
        vcs = FakeGitGh()
        vcs.watch_workflow_run = lambda *_a, **_k: (False, "Main failed", 70)  # type: ignore[method-assign]
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=vcs)
        res = engine._finish_merged_delivery(project, phase, {"number": 70, "mergeCommit": {"oid": "merge_70"}}, "none")
        assert res["status"] == "PARKED"
        rev_ops = [op for op in store.list_remote_operations(task_id=task["id"]) if op["op_kind"] == "revert_pr_create"]
        assert rev_ops and rev_ops[0]["status"] == "succeeded"

    # (d): deliver_local_work and open_revert_pr must not swallow PR lookup errors and create duplicates
    sub = SubprocessGitGh()
    calls: list[list[str]] = []

    def fail_gh_list(cmd: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        calls.append(list(cmd))
        if cmd[:2] == ["git", "branch"]:
            return 0, "feat/g7d", "", False
        if cmd[:2] == ["git", "status"]:
            return 0, "", "", False
        if cmd[:2] == ["git", "rev-list"]:
            return 0, "1", "", False
        if cmd[:2] == ["git", "push"]:
            return 0, "ok", "", False
        if cmd[:3] == ["gh", "pr", "list"]:
            return 1, "", "502 Bad Gateway", False
        if cmd[:3] == ["gh", "pr", "create"]:
            raise AssertionError("gh pr create must NOT run when PR lookup fails")
        return 0, "", "", False

    monkeypatch.setattr("nightshift.engine.vcs.run_subprocess_with_timeout", fail_gh_list)
    ok_deliv, msg_deliv = sub.deliver_local_work("owner/repo", tmp_path, "feat/g7d", "T", "B")
    assert ok_deliv is False and "502" in msg_deliv

    monkeypatch.setattr(sub, "prepare_worktree", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not prepare worktree before PR lookup")))
    ok_rev, msg_rev = sub.open_revert_pr("owner/repo", tmp_path, "deadbeef")
    assert ok_rev is False and "502" in msg_rev


# ---------------------------------------------------------------------------
# Stage 2: Fence autonomous mutations (G2)
# ---------------------------------------------------------------------------


def test_g2_complete_remote_operation_fences_lease_and_rejects_succeeded_updates(tmp_path: Path) -> None:
    """G2a: complete_remote_operation requires active matching lease_token and rejects updates to succeeded rows."""
    with Store(tmp_path / "g2_complete.db") as store:
        store.migrate()
        _, _, task = _setup_project_plan_phase_task(store, tmp_path)
        orch = TaskOrchestrator(store)
        tok1 = orch.acquire_lease(task["id"], worker_pid=101, lease_seconds=600)
        op_key = "pr_merge:task-p1:1:sha1"
        orch.begin_remote_operation(
            task_id=task["id"],
            op_kind="pr_merge",
            idempotency_key=op_key,
            lease_token=tok1,
            target_ref="1",
        )

        # Missing or empty lease_token must fail
        with pytest.raises((TypeError, LeaseConflictError)):
            orch.complete_remote_operation(op_key, status="succeeded")  # type: ignore[call-arg]
        with pytest.raises(LeaseConflictError):
            orch.complete_remote_operation(op_key, status="succeeded", lease_token="")

        # Complete cleanly with tok1
        done = orch.complete_remote_operation(
            op_key, status="succeeded", result={"merge_sha": "m1"}, lease_token=tok1
        )
        assert done["status"] == "succeeded"

        # Terminal succeeded row cannot be overwritten even with valid tok1
        with pytest.raises(InvalidTransitionError):
            orch.complete_remote_operation(
                op_key, status="ambiguous", result={"error": "late"}, lease_token=tok1
            )

        # After lease takeover, tok1 is fenced even if complete_remote_operation is called on a pending row
        op_key2 = "pr_create:task-p1:feat/p1"
        orch.begin_remote_operation(
            task_id=task["id"],
            op_kind="pr_create",
            idempotency_key=op_key2,
            lease_token=tok1,
            target_ref="feat/p1",
        )
        past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        with store.connection:
            store.connection.execute("UPDATE tasks SET lease_expires_at = ? WHERE id = ?", (past, task["id"]))
        tok2 = orch.acquire_lease(task["id"], worker_pid=202, lease_seconds=600)
        assert tok2 != tok1
        with pytest.raises(LeaseConflictError):
            orch.complete_remote_operation(op_key2, status="succeeded", lease_token=tok1)


def test_g2_worker_transition_requires_lease_while_owner_allowed(tmp_path: Path) -> None:
    """G2b: worker-side transition() requires active lease_token; owner actions keep explicit override."""
    with Store(tmp_path / "g2_tx.db") as store:
        store.migrate()
        _, _, task = _setup_project_plan_phase_task(store, tmp_path)
        orch = TaskOrchestrator(store)

        with pytest.raises(LeaseConflictError):
            orch.transition(task["id"], "RUNNING", idempotency_key="w-nolease", reason="worker", actor="engine")

        # Owner action without lease_token stays allowed
        blocked = orch.transition(
            task["id"], "BLOCKED", idempotency_key="owner-blk", reason="owner pause", actor="owner"
        )
        assert blocked["status"] == "BLOCKED"

        # Worker-side resume_from_blocked requires lease_token
        with pytest.raises(LeaseConflictError):
            orch.resume_from_blocked(task["id"], restart_to_queued=True, actor="engine")

        tok = orch.acquire_lease(task["id"], worker_pid=101, lease_seconds=600)
        resumed = orch.resume_from_blocked(task["id"], restart_to_queued=True, actor="engine", lease_token=tok)
        assert resumed["status"] == "QUEUED"


@pytest.mark.asyncio
async def test_g2_two_workers_stale_worker_blocked_before_merge_release_and_push(tmp_path: Path) -> None:
    """G2c: displaced worker is blocked by verify_lease before merge_pr, publish_verified_release, deliver_local_work, and push."""
    # 1. Before merge_pr
    with Store(tmp_path / "g2_merge.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g2m")
        vcs = FakeGitGh()
        vcs.add_pr("feat/g2m", number=201, head_sha="head_201")
        vcs.commit_ci_checks["head_201"] = _valid_jobs("head_201", branch="feat/g2m")
        merge_calls: list[int] = []
        orig_merge = vcs.merge_pr

        def tracked_merge(repo: str, pr_num: int, *a: Any, **k: Any) -> tuple[bool, str]:
            merge_calls.append(pr_num)
            return orig_merge(repo, pr_num, *a, **k)

        vcs.merge_pr = tracked_merge  # type: ignore[method-assign]
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, '{"verdict":"APPROVE","summary":"OK","findings":[]}', "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        orig_reconcile_merge = engine.task_orchestrator.reconcile_merge_outcome

        def hijack_after_reconcile(*args: Any, **kwargs: Any) -> Any:
            res = orig_reconcile_merge(*args, **kwargs)
            # Worker 2 takes over lease right before merge_pr
            with store.connection:
                store.connection.execute(
                    "UPDATE tasks SET lease_token = ?, worker_pid = ? WHERE id = ?",
                    ("tok-worker-2", 9992, task["id"]),
                )
            return res

        engine.task_orchestrator.reconcile_merge_outcome = hijack_after_reconcile  # type: ignore[method-assign]
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                with pytest.raises(LeaseConflictError):
                    await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert merge_calls == []

    # 2. Before publish_verified_release
    with Store(tmp_path / "g2_rel.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(
            store, tmp_path, branch="feat/g2r", phase_status="merging", pr_number=202, release_after_merge=1
        )
        vcs = FakeGitGh()
        vcs.artifacts_to_create = ["NightShift-v1.zip"]
        vcs.commit_ci_checks["merge_202"] = _valid_jobs("merge_202", branch="main", with_artifact=True)
        publish_calls: list[str] = []
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=vcs)
        orig_reconcile = engine.task_orchestrator.reconcile_release_for_merge_sha

        def hijack_before_publish(*args: Any, **kwargs: Any) -> Any:
            res = orig_reconcile(*args, **kwargs)
            with store.connection:
                store.connection.execute(
                    "UPDATE tasks SET lease_token = ? WHERE id = ?", ("tok-worker-2", task["id"])
                )
            return res

        engine.task_orchestrator.reconcile_release_for_merge_sha = hijack_before_publish  # type: ignore[method-assign]
        engine.release_mgr.publish_verified_release = lambda **_k: publish_calls.append("called") or ("v1", [])  # type: ignore[method-assign]
        res = engine._finish_merged_delivery(project, phase, {"number": 202, "mergeCommit": {"oid": "merge_202"}}, "none")
        assert res["status"] == "PARKED"
        assert publish_calls == []

    # 3. Before deliver_local_work and before fixer push
    with Store(tmp_path / "g2_push.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g2p")
        vcs = FakeGitGh()
        delivery_attempts: list[str] = []
        vcs.deliver_local_work = lambda *_a, **_k: delivery_attempts.append("pushed") or (True, "ok")  # type: ignore[method-assign]

        def steal_during_runner(*_a: Any, **_k: Any) -> None:
            with store.connection:
                store.connection.execute(
                    "UPDATE tasks SET lease_token = ? WHERE id = ?", ("tok-worker-2", task["id"])
                )

        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner(name="agy", on_call=steal_during_runner)},
            login_checker=logins,
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                with pytest.raises(LeaseConflictError):
                    await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert delivery_attempts == []

        # Fixer push callback must also block stale push
        from nightshift.engine.ci import CiPipelineManager

        push_calls: list[str] = []
        vcs.create_checkpoint_commit_and_push = lambda *_a, **_k: push_calls.append("pushed") or "sha"  # type: ignore[method-assign]
        mgr = CiPipelineManager(vcs=vcs, store=store, scheduler=engine.scheduler, runners={})
        past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        with store.connection:
            store.connection.execute("UPDATE tasks SET lease_expires_at = ? WHERE id = ?", (past, task["id"]))
        tok = TaskOrchestrator(store).acquire_lease(task["id"], lease_seconds=600)
        with store.connection:
            store.connection.execute("UPDATE tasks SET lease_token = ? WHERE id = ?", ("other-tok", task["id"]))
        with pytest.raises(LeaseConflictError):
            mgr.push_fixer_work(
                tmp_path,
                "feat/g2p",
                "fix round 1",
                before_push=lambda: engine.task_orchestrator.verify_lease(task["id"], tok),
            )
        assert push_calls == []


def test_g2_replacement_worker_reconciles_inflight_op_before_takeover(tmp_path: Path) -> None:
    """G2d: replacement worker cannot hijack a pending op via begin_remote_operation without authoritative reconcile."""
    with Store(tmp_path / "g2_takeover.db") as store:
        store.migrate()
        _, _, task = _setup_project_plan_phase_task(store, tmp_path)
        orch = TaskOrchestrator(store)
        tok1 = orch.acquire_lease(task["id"], worker_pid=111, lease_seconds=600)
        op_key = f"pr_merge:{task['id']}:88:sha88"
        orch.begin_remote_operation(
            task_id=task["id"],
            op_kind="pr_merge",
            idempotency_key=op_key,
            lease_token=tok1,
            target_ref="88",
        )
        past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        with store.connection:
            store.connection.execute("UPDATE tasks SET lease_expires_at = ? WHERE id = ?", (past, task["id"]))
        tok2 = orch.acquire_lease(task["id"], worker_pid=222, lease_seconds=600)

        with pytest.raises(LeaseConflictError):
            orch.begin_remote_operation(
                task_id=task["id"],
                op_kind="pr_merge",
                idempotency_key=op_key,
                lease_token=tok2,
                target_ref="88",
            )
        rec = orch.reconcile_merge_outcome(
            task_id=task["id"],
            pr_number=88,
            approved_sha="sha88",
            lease_token=tok2,
            pr_state_lookup=lambda: {"number": 88, "state": "MERGED", "mergeCommit": {"oid": "merge_88"}},
        )
        assert rec.action == "adopted_merged_pr"
        assert store.get_remote_operation(op_key)["status"] == "succeeded"


@pytest.mark.asyncio
async def test_g2_heartbeat_lease_loss_stops_active_phase_without_push(tmp_path: Path) -> None:
    """G2e: losing the lease in LeaseHeartbeat cancels the active phase task and avoids pushing."""
    import asyncio

    with Store(tmp_path / "g2_hb.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g2hb")
        vcs = FakeGitGh()
        checkpoints: list[Any] = []
        vcs.create_checkpoint_commit_and_push = lambda *a, **k: checkpoints.append(a) or "sha"  # type: ignore[method-assign]
        deliveries: list[Any] = []
        vcs.deliver_local_work = lambda *a, **k: deliveries.append(a) or (True, "ok")  # type: ignore[method-assign]

        class _SlowRunner(FakeRunner):
            async def run(self, *_a: Any, **_k: Any) -> RunnerResult:
                with store.connection:
                    store.connection.execute(
                        "UPDATE tasks SET lease_token = ? WHERE id = ?", ("stolen-tok", task["id"])
                    )
                await asyncio.sleep(2.0)
                return RunnerResult(rc=0, stdout="done", stderr="")

        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": _SlowRunner(name="agy")},
            login_checker=logins,
            lease_seconds=60,
            lease_heartbeat_interval=0.05,
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                with patch(
                    "nightshift.engine.state_machine.shutil.disk_usage",
                    return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3),
                ):
                    with pytest.raises(LeaseConflictError):
                        await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert checkpoints == []
        assert deliveries == []


def test_g2_update_task_fields_rejects_direct_status_write(tmp_path: Path) -> None:
    """G2f: store.update_task_fields must reject direct status mutation and enforce lease_token when provided."""
    with Store(tmp_path / "g2_fields.db") as store:
        store.migrate()
        _, _, task = _setup_project_plan_phase_task(store, tmp_path)
        with pytest.raises(ValueError, match="Disallowed"):
            store.update_task_fields(task["id"], status="MERGED")

        tok = TaskOrchestrator(store).acquire_lease(task["id"], lease_seconds=600)
        with pytest.raises(LeaseConflictError):
            store.update_task_fields(task["id"], release_tag="v1.0.0", lease_token="wrong-token")
        updated = store.update_task_fields(task["id"], release_tag="v1.0.0", lease_token=tok)
        assert updated["release_tag"] == "v1.0.0"


# ---------------------------------------------------------------------------
# Stage 3: Idempotent retries across restart & concurrency (G8, G9)
# ---------------------------------------------------------------------------


def test_g8_resume_and_retry_keys_deterministic_and_idempotent(tmp_path: Path) -> None:
    """G8a: resume_from_blocked and retry_failed_task use deterministic keys and replay idempotently."""
    from nightshift.bridge import BridgeAPI
    from nightshift.events import EventBus
    from nightshift.modules.registry import ModuleRegistry

    with Store(tmp_path / "g8_keys.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g8a")
        orch = TaskOrchestrator(store)
        tok = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(task["id"], "RUNNING", idempotency_key="g8-1", reason="start", lease_token=tok)
        orch.transition(
            task["id"],
            "VERIFYING",
            idempotency_key="g8-2",
            reason="pr",
            updates={"head_sha": "sha_g8", "pr_number": 80},
            lease_token=tok,
        )
        contract = store.get_task_contract(task["contract_id"])
        assert contract is not None
        store.record_evidence(
            task_id=task["id"],
            contract_sha256=contract["contract_sha256"],
            commit_sha="sha_g8",
            kind="ci_check",
            source="circleci:desktop-backend",
            duration_seconds=25.0,
            verified=True,
        )
        orch.transition(
            task["id"],
            "REVIEWING",
            idempotency_key="g8-3",
            reason="ci",
            updates={"review_sha": "sha_g8"},
            lease_token=tok,
        )
        orch.transition(
            task["id"],
            "BLOCKED",
            idempotency_key="g8-4",
            reason="awaiting_owner_approval",
            lease_token=tok,
        )
        orch.release_lease(task["id"], tok)

        # Deterministic default keys when called repeatedly on identical state
        seen_keys: list[str] = []
        orig_tx = orch.transition

        def record_key_only(*args: Any, **kwargs: Any) -> dict[str, Any]:
            seen_keys.append(str(kwargs["idempotency_key"]))
            return store.get_task(task["id"]) or {}

        with patch.object(orch, "transition", side_effect=record_key_only):
            orch.resume_from_blocked(task["id"], current_head_sha="sha_g8", owner_approved_by="owner")
            orch.resume_from_blocked(task["id"], current_head_sha="sha_g8", owner_approved_by="owner")
        assert len(seen_keys) == 2 and seen_keys[0] == seen_keys[1]

        # Replaying resume_from_blocked (e.g. duplicate bridge approveTask) after status left BLOCKED must be idempotent
        bridge = BridgeAPI(store, EventBus(store), ModuleRegistry())
        r1 = bridge.call("pipeline.approveTask", {"taskId": task["id"], "headSha": "sha_g8", "resume": True})
        r2 = bridge.call("pipeline.approveTask", {"taskId": task["id"], "headSha": "sha_g8", "resume": True})
        assert r1["ok"] is True and r1["data"]["status"] == "APPROVED"
        assert r2["ok"] is True and r2["data"]["status"] == "APPROVED"

        # Deterministic default key for retry_failed_task as well
        tok2 = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(
            task["id"],
            "BLOCKED",
            idempotency_key="g8-5",
            reason="hold",
            lease_token=tok2,
        )
        orch.transition(task["id"], "QUEUED", idempotency_key="g8-6", reason="requeue", lease_token=tok2)
        orch.transition(task["id"], "RUNNING", idempotency_key="g8-7", reason="run", lease_token=tok2)
        orch.transition(task["id"], "FAILED", idempotency_key="g8-8", reason="budget", lease_token=tok2)
        orch.release_lease(task["id"], tok2)

        retry_keys: list[str] = []
        with patch.object(
            orch,
            "transition",
            side_effect=lambda *a, **kw: retry_keys.append(str(kw["idempotency_key"])) or (store.get_task(task["id"]) or {}),
        ):
            orch.retry_failed_task(task["id"])
            orch.retry_failed_task(task["id"])
        assert len(retry_keys) == 2 and retry_keys[0] == retry_keys[1]


@pytest.mark.asyncio
async def test_g8_second_failure_on_same_sha_reblocks_task(tmp_path: Path) -> None:
    """G8b: a genuine second merge failure on the same head SHA must re-block the task, not no-op."""
    with Store(tmp_path / "g8_reblock.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g8b")
        vcs = FakeGitGh()
        vcs.add_pr("feat/g8b", number=808, head_sha="head_808")
        vcs.commit_ci_checks["head_808"] = _valid_jobs("head_808", branch="feat/g8b")
        # Force merge_pr to fail every time
        vcs.merge_pr = lambda *_a, **_k: (False, "GitHub 500 merge error")  # type: ignore[method-assign]

        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=_ok_login_runner)
        reviewer = FakeRunner(name="codex", responses=[RunnerResult(0, '{"verdict":"APPROVE","summary":"OK","findings":[]}', "")])
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            runners={"agy": FakeRunner.success("agy"), "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=True),
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                rows1 = await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert rows1[0]["status"] == "PARKED"
        t1 = store.get_task(task["id"])
        assert t1 is not None and t1["status"] == "BLOCKED"

        # Simulate owner/recovery resuming back to APPROVED on the SAME head SHA, then hitting a 2nd merge failure
        orch = TaskOrchestrator(store)
        tok = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(task["id"], "VERIFYING", idempotency_key="g8b-unblock-v", reason="retry", lease_token=tok)
        orch.transition(task["id"], "REVIEWING", idempotency_key="g8b-unblock-r", reason="retry", lease_token=tok)
        orch.transition(
            task["id"],
            "APPROVED",
            idempotency_key="g8b-unblock-a",
            reason="retry",
            updates={"approved_sha": "head_808"},
            lease_token=tok,
        )
        orch.release_lease(task["id"], tok)

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"):
                rows2 = await engine.execute_plan(project, [phase], plan_id="plan-1")
        assert rows2[0]["status"] == "PARKED"
        t2 = store.get_task(task["id"])
        assert t2 is not None and t2["status"] == "BLOCKED", "second failure on same SHA must re-block task"


def test_g9_single_instance_lock_atomic_and_exact_pid_match(tmp_path: Path) -> None:
    """G9a: SingleInstanceLock uses atomic creation and exact PID matching (no substring false positives)."""
    import threading
    from types import SimpleNamespace
    from nightshift.engine.state_machine import SingleInstanceLock

    # 1. Substring PID collision (PID 12 vs 1234 in Windows tasklist output)
    lock_pid = SingleInstanceLock("proj_pid", lock_dir=tmp_path)
    lock_pid.lock_file.write_text("12\n", encoding="utf-8")
    fake_csv = '"nightshift.exe","1234","Console","1","12,000 K"\n'
    with patch("nightshift.engine.state_machine.sys.platform", "win32"):
        with patch(
            "nightshift.engine.state_machine.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=fake_csv, stderr=""),
        ):
            assert lock_pid.acquire() is True, "PID 12 must not match substring 1234"
    lock_pid.release()

    # 2. Concurrent acquire race -> strictly 1 winner
    race_dir = tmp_path / "race"
    race_dir.mkdir()
    barrier = threading.Barrier(8)
    winners: list[bool] = []
    locks: list[SingleInstanceLock] = []
    res_lock = threading.Lock()

    def _try_acquire() -> None:
        lk = SingleInstanceLock("proj_race", lock_dir=race_dir)
        barrier.wait(timeout=5)
        ok = lk.acquire()
        with res_lock:
            winners.append(ok)
            if ok:
                locks.append(lk)

    threads = [threading.Thread(target=_try_acquire) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    try:
        assert winners.count(True) == 1, f"Expected strictly 1 lock winner, got {winners}"
    finally:
        for lk in locks:
            lk.release()


def test_g9_store_busy_timeout_and_concurrent_thread_transactions(tmp_path: Path) -> None:
    """G9b: Store sets PRAGMA busy_timeout >= 5000 and serializes concurrent thread transactions."""
    import threading

    with Store(tmp_path / "g9_threads.db") as store:
        store.migrate()
        busy_ms = store.connection.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert int(busy_ms) >= 5000

        store.create_project("proj-1", "P", "owner/repo", str(tmp_path))
        store.create_plan("plan-1", "proj-1", "Plan")
        for i in range(6):
            store.upsert_phase(f"p{i}", "plan-1", f"P{i}", f"feat/p{i}")
            store.create_task_with_contract(
                task_id=f"task-p{i}", phase_id=f"p{i}", plan_id="plan-1", title=f"P{i}", branch=f"feat/p{i}"
            )

        orch = TaskOrchestrator(store)
        barrier = threading.Barrier(6)
        errors: list[BaseException] = []

        def _worker(idx: int) -> None:
            t_id = f"task-p{idx}"
            try:
                barrier.wait(timeout=5)
                for round_i in range(5):
                    tok = orch.acquire_lease(t_id, lease_seconds=600)
                    store.update_task_fields(t_id, lease_token=tok, attempt_count=round_i + 1)
                    orch.begin_remote_operation(
                        task_id=t_id,
                        op_kind="pr_create",
                        idempotency_key=f"pr_create:{t_id}:{round_i}",
                        lease_token=tok,
                        target_ref=f"feat/p{idx}",
                    )
                    orch.complete_remote_operation(
                        f"pr_create:{t_id}:{round_i}",
                        status="succeeded",
                        result={"number": idx * 10 + round_i},
                        lease_token=tok,
                    )
                    orch.release_lease(t_id, tok)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        assert errors == [], f"Concurrent store transactions raised errors: {errors}"


def test_g9_single_instance_lock_replaces_stale_empty_or_unparsable_file(tmp_path: Path) -> None:
    """PR #116 finding 1: stale empty/unparsable lock files are cleaned up, fresh ones are not."""
    import os
    import time
    from nightshift.engine.state_machine import SingleInstanceLock

    # 1. Stale empty lock file (e.g., crash right after O_EXCL before os.write)
    lk_empty = SingleInstanceLock("proj_empty", lock_dir=tmp_path)
    lk_empty.lock_file.write_text("", encoding="utf-8")
    stale_ts = time.time() - 10.0
    os.utime(lk_empty.lock_file, (stale_ts, stale_ts))
    assert lk_empty.acquire() is True
    assert str(os.getpid()) in lk_empty.lock_file.read_text(encoding="utf-8")
    lk_empty.release()

    # 2. Stale unparsable lock file
    lk_corrupt = SingleInstanceLock("proj_corrupt", lock_dir=tmp_path)
    lk_corrupt.lock_file.write_text("not-a-pid\n", encoding="utf-8")
    os.utime(lk_corrupt.lock_file, (stale_ts, stale_ts))
    assert lk_corrupt.acquire() is True
    lk_corrupt.release()

    # 3. Fresh empty lock file must NOT be stolen before stale_empty_seconds elapses
    lk_fresh = SingleInstanceLock("proj_fresh", lock_dir=tmp_path, stale_empty_seconds=5.0)
    lk_fresh.lock_file.write_text("", encoding="utf-8")
    assert lk_fresh.acquire() is False
    assert lk_fresh.lock_file.exists() and lk_fresh.lock_file.read_text(encoding="utf-8") == ""


def test_g8_second_owner_approval_after_reblock_at_same_head_resumes_and_unparks(tmp_path: Path) -> None:
    """PR #116 finding 2: a second owner approval after re-blocking at the same head SHA must resume and unpark."""
    from nightshift.bridge import BridgeAPI
    from nightshift.modules.registry import ModuleRegistry

    with Store(tmp_path / "g8_reapprove.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g8-reapprove")
        orch = TaskOrchestrator(store)
        tok = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(task["id"], "RUNNING", idempotency_key="ra-run", reason="start", lease_token=tok)
        orch.transition(
            task["id"],
            "VERIFYING",
            idempotency_key="ra-ver",
            reason="pr",
            updates={"head_sha": "sha_same", "pr_number": 90},
            lease_token=tok,
        )
        contract = store.get_task_contract(task["contract_id"])
        assert contract is not None
        store.record_evidence(
            task_id=task["id"],
            contract_sha256=contract["contract_sha256"],
            commit_sha="sha_same",
            kind="ci_check",
            source="circleci:desktop-backend",
            duration_seconds=20.0,
            verified=True,
        )
        orch.transition(
            task["id"],
            "REVIEWING",
            idempotency_key="ra-rev",
            reason="ci",
            updates={"review_sha": "sha_same"},
            lease_token=tok,
        )
        orch.transition(
            task["id"],
            "BLOCKED",
            idempotency_key="ra-blk-1",
            reason="awaiting_owner_approval",
            updates={"blocked_from_status": "REVIEWING", "block_reason": "awaiting_owner_approval"},
            lease_token=tok,
        )
        orch.release_lease(task["id"], tok)
        store.park_phase(phase.id, "awaiting owner approval", "approve")

        bridge = BridgeAPI(store, EventBus(store), ModuleRegistry())
        res1 = bridge.call("pipeline.approveTask", {"taskId": task["id"], "headSha": "sha_same", "resume": True})
        assert res1["ok"] is True and res1["data"]["status"] == "APPROVED"
        assert store.get_parked(phase.id) is None

        # Duplicate call while APPROVED remains an idempotent no-op
        tx_count_before_dup = len(store.list_task_transitions(task["id"]))
        res_dup = bridge.call("pipeline.approveTask", {"taskId": task["id"], "headSha": "sha_same", "resume": True})
        assert res_dup["ok"] is True and res_dup["data"]["status"] == "APPROVED"
        assert len(store.list_task_transitions(task["id"])) == tx_count_before_dup

        # Re-block at the SAME head_sha -> second approval must resume and unpark
        tok2 = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(
            task["id"],
            "BLOCKED",
            idempotency_key="ra-blk-2",
            reason="second_block_same_head",
            updates={"blocked_from_status": "APPROVED", "block_reason": "awaiting_owner_approval"},
            lease_token=tok2,
        )
        orch.release_lease(task["id"], tok2)
        store.park_phase(phase.id, "re-blocked at same sha", "approve again")

        res2 = bridge.call("pipeline.approveTask", {"taskId": task["id"], "headSha": "sha_same", "resume": True})
        assert res2["ok"] is True and res2["data"]["status"] == "APPROVED"
        assert store.get_parked(phase.id) is None

        # Also verify direct resume_from_blocked with a reused fixed idempotency_key resumes across re-blocks
        tok3 = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(
            task["id"],
            "BLOCKED",
            idempotency_key="ra-blk-3",
            reason="third_block_same_head",
            updates={"blocked_from_status": "APPROVED", "block_reason": "awaiting_owner_approval"},
            lease_token=tok3,
        )
        orch.release_lease(task["id"], tok3)
        r_fixed1 = orch.resume_from_blocked(
            task["id"],
            current_head_sha="sha_same",
            owner_approved_by="owner",
            idempotency_key="fixed-resume-key",
        )
        assert r_fixed1["status"] == "APPROVED"

        tok4 = orch.acquire_lease(task["id"], lease_seconds=600)
        orch.transition(
            task["id"],
            "BLOCKED",
            idempotency_key="ra-blk-4",
            reason="fourth_block_same_head",
            updates={"blocked_from_status": "APPROVED", "block_reason": "awaiting_owner_approval"},
            lease_token=tok4,
        )
        orch.release_lease(task["id"], tok4)
        r_fixed2 = orch.resume_from_blocked(
            task["id"],
            current_head_sha="sha_same",
            owner_approved_by="owner",
            idempotency_key="fixed-resume-key",
        )
        assert r_fixed2["status"] == "APPROVED"


def test_g8_restart_replay_after_task_moved_on_is_noop(tmp_path: Path) -> None:
    """PR #116 finding 3: replaying a committed forward step after moving on (e.g. ci-verified at APPROVED) is a no-op."""
    with Store(tmp_path / "g8_replay.db") as store:
        store.migrate()
        project, phase, task = _setup_project_plan_phase_task(store, tmp_path, branch="feat/g8-replay")
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=FakeGitGh())
        orch = engine.task_orchestrator
        tok = orch.acquire_lease(task["id"], lease_seconds=600)

        engine._safe_task_transition(
            task["id"],
            "RUNNING",
            idempotency_key=f"start-running:{task['id']}:{engine._task_transition_epoch(task['id'])}",
            reason="start",
            lease_token=tok,
        )
        engine._safe_task_transition(
            task["id"],
            "VERIFYING",
            idempotency_key=f"delivered-pr:{task['id']}:91:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="pr opened",
            updates={"head_sha": "sha_r1", "pr_number": 91},
            lease_token=tok,
        )
        engine._safe_task_transition(
            task["id"],
            "REVIEWING",
            idempotency_key=f"ci-verified:{task['id']}:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="ci passed",
            lease_token=tok,
        )
        engine._safe_task_transition(
            task["id"],
            "APPROVED",
            idempotency_key=f"merge-approved:{task['id']}:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="approved",
            updates={"approved_sha": "sha_r1"},
            lease_token=tok,
        )

        tx_count_before = len(store.list_task_transitions(task["id"]))
        # Simulate restart replay after task already reached APPROVED: must NOT raise InvalidTransitionError
        replayed_ci = engine._safe_task_transition(
            task["id"],
            "REVIEWING",
            idempotency_key=f"ci-verified:{task['id']}:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="ci passed",
            lease_token=tok,
        )
        replayed_start = engine._safe_task_transition(
            task["id"],
            "RUNNING",
            idempotency_key=f"start-running:{task['id']}:{engine._task_transition_epoch(task['id'])}",
            reason="start",
            lease_token=tok,
        )
        replayed_pr = engine._safe_task_transition(
            task["id"],
            "VERIFYING",
            idempotency_key=f"delivered-pr:{task['id']}:91:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="pr opened",
            lease_token=tok,
        )
        assert replayed_ci is not None and replayed_ci["status"] == "APPROVED"
        assert replayed_start is not None and replayed_start["status"] == "APPROVED"
        assert replayed_pr is not None and replayed_pr["status"] == "APPROVED"
        assert len(store.list_task_transitions(task["id"])) == tx_count_before

        # After a genuine cycle boundary (APPROVED -> BLOCKED -> VERIFYING), ci-verified gets a new epoch and advances
        engine._safe_task_transition(
            task["id"],
            "BLOCKED",
            idempotency_key=f"merge-failed:{task['id']}:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="merge failed",
            lease_token=tok,
        )
        engine._safe_task_transition(
            task["id"],
            "VERIFYING",
            idempotency_key=f"adopt-open-pr-unblock:{task['id']}:91:{engine._task_transition_epoch(task['id'])}",
            reason="retry",
            lease_token=tok,
        )
        after_retry_ci = engine._safe_task_transition(
            task["id"],
            "REVIEWING",
            idempotency_key=f"ci-verified:{task['id']}:sha_r1:{engine._task_transition_epoch(task['id'])}",
            reason="ci re-verified",
            lease_token=tok,
        )
        assert after_retry_ci is not None and after_retry_ci["status"] == "REVIEWING"
        orch.release_lease(task["id"], tok)


def _expire_and_retake(store: Store, orch: TaskOrchestrator, task_id: str, pid: int) -> str:
    past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    with store.connection:
        store.connection.execute("UPDATE tasks SET lease_expires_at = ? WHERE id = ?", (past, task_id))
    return orch.acquire_lease(task_id, worker_pid=pid, lease_seconds=600)


@pytest.mark.parametrize("prior_status", ["pending", "ambiguous"])
def test_release_prior_intent_invisible_blocks_second_publish_then_adopts(
    tmp_path: Path, prior_status: str
) -> None:
    """A prior create intent with no visible release must not authorize a second publish across a
    lease takeover; once the delayed release becomes visible it is adopted, never re-published."""
    with Store(tmp_path / f"rel_delay_{prior_status}.db") as store:
        store.migrate()
        _, _, task = _setup_project_plan_phase_task(store, tmp_path)
        orch = TaskOrchestrator(store)
        tid = task["id"]
        sha = "merge_delay"
        create_key = f"release_create:{tid}:{sha}"
        asset_key = f"release_asset_upload:{tid}:{sha}"
        common: dict[str, Any] = {
            "task_id": tid,
            "merge_sha": sha,
            "expected_asset_names": ["App.zip"],
            "expected_checksums": {"App.zip": "abc"},
        }

        tok1 = orch.acquire_lease(tid, worker_pid=111, lease_seconds=600)
        first = orch.reconcile_release_for_merge_sha(**common, lease_token=tok1, existing_releases=[])
        assert first.action == "proceed"  # first worker may publish; the request is then in flight
        if prior_status == "ambiguous":
            for key in (create_key, asset_key):
                orch.complete_remote_operation(key, status="ambiguous", result={}, lease_token=tok1)

        tok2 = _expire_and_retake(store, orch, tid, 222)
        second = orch.reconcile_release_for_merge_sha(**common, lease_token=tok2, existing_releases=[])
        assert second.action == "blocked"
        assert second.data["block_reason"] == "ambiguous_remote_operation"
        assert store.get_remote_operation(create_key)["status"] == "ambiguous"
        assert store.get_remote_operation(asset_key)["status"] == "ambiguous"

        # Still invisible on a later reconcile: stays blocked, never proceeds.
        again = orch.reconcile_release_for_merge_sha(**common, lease_token=tok2, existing_releases=[])
        assert again.action == "blocked"

        # Delayed visibility: the original request completes; reconcile adopts exactly that release.
        visible = [
            {
                "tag": "v1.0.0-preview.9",
                "body": f"Notes\n<!-- nightshift-merge-sha: {sha} -->",
                "assets": [{"name": "App.zip"}, {"name": "SHA256SUMS.txt"}],
                "checksums": {"App.zip": "abc"},
            }
        ]
        adopted = orch.reconcile_release_for_merge_sha(**common, lease_token=tok2, existing_releases=visible)
        assert adopted.action == "adopted_release"
        assert adopted.data["tag"] == "v1.0.0-preview.9"
        assert store.get_remote_operation(create_key)["status"] == "succeeded"
        assert store.get_remote_operation(asset_key)["status"] == "succeeded"


def test_release_prior_intent_lookup_error_then_invisible_stays_blocked(tmp_path: Path) -> None:
    """An ambiguous lookup failure followed by an empty list on a new lease still blocks."""
    with Store(tmp_path / "rel_delay_err.db") as store:
        store.migrate()
        _, _, task = _setup_project_plan_phase_task(store, tmp_path)
        orch = TaskOrchestrator(store)
        tid = task["id"]
        common: dict[str, Any] = {"task_id": tid, "merge_sha": "m_err", "expected_asset_names": ["App.zip"]}
        tok1 = orch.acquire_lease(tid, worker_pid=111, lease_seconds=600)
        orch.reconcile_release_for_merge_sha(**common, lease_token=tok1, existing_releases=[])

        def boom() -> list[dict[str, Any]]:
            raise RuntimeError("api down")

        r1 = orch.reconcile_release_for_merge_sha(**common, lease_token=tok1, release_list_lookup=boom)
        assert r1.action == "blocked"
        tok2 = _expire_and_retake(store, orch, tid, 222)
        r2 = orch.reconcile_release_for_merge_sha(**common, lease_token=tok2, release_list_lookup=lambda: [])
        assert r2.action == "blocked"
        assert r2.data["block_reason"] == "ambiguous_remote_operation"

