"""End-to-end tests for EngineStateMachine: multi-phase runs, crash recovery, Stop-after-phase, locks, and digests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import MergeGate
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig, SingleInstanceLock
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import Event, EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner
from nightshift.store import Store


@pytest.fixture(autouse=True)
def isolate_host_preflight() -> Iterator[None]:
    """Use the fake command runner regardless of installed tools or disk space."""
    with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage",
        return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3),
    ):
        yield


@pytest.mark.asyncio
async def test_full_multi_phase_execution_and_digest(tmp_path: Path) -> None:
    db = tmp_path / "e2e.db"
    output_dir = tmp_path / "dist"
    output_dir.mkdir(parents=True, exist_ok=True)

    with Store(db) as store:
        store.migrate()
        events = EventBus(store)
        quota = QuotaLedger(store)
        vcs = FakeGitGh()

        # Phase 1 creates PR, CI passes, merges, releases
        # Phase 2 depends on Phase 1, merges
        # Phase 3 already merged -> skipped
        def on_call(p: str, wd: Path, m: str | None, eff: str) -> None:
            # Runner creates PR in fake VCS
            if "p1" in str(wd):
                vcs.add_pr("feat/p1", number=201)
            elif "p2" in str(wd):
                vcs.add_pr("feat/p2", number=202)

        runners = {
            "agy": FakeRunner(name="agy", on_call=on_call),
            "gemini": FakeRunner.success("gemini"),
            "codex": FakeRunner.success("codex"),
            "claude": FakeRunner.success("claude"),
        }

        # Mock pre-flight disk usage and branch protection
        vcs.branch_protection["main"] = True
        vcs.merged_prs["feat/p3"] = {"number": 203, "url": "https://github.com/test/repo/pull/203"}

        project = ProjectConfig(
            id="proj_test",
            name="Test Desktop App",
            repo="owner/test-app",
            local_path=tmp_path / "repo",
            output_dir=output_dir,
            release_workflow="Desktop build",
            artifact_glob="*.zip",
            smoke_command="nightshift-desktop-selftest",
        )
        project.local_path.mkdir(parents=True, exist_ok=True)

        phases = [
            PhaseDefinition(id="p1", title="Shell Scaffold", branch="feat/p1", prompt="Build shell", auto_merge=True, release_after_merge=True),
            PhaseDefinition(id="p2", title="Engine Core", branch="feat/p2", prompt="Build engine", depends_on=["p1"], auto_merge=True),
            PhaseDefinition(id="p3", title="Already Merged", branch="feat/p3", prompt="Already done"),
        ]

        mock_login_runner = lambda cmd, to: (0, "Logged in to github.com\nOK", "", False)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=mock_login_runner)

        from nightshift.engine.release import SmokeTestResult
        engine = EngineStateMachine(
            store=store,
            event_bus=events,
            quota_ledger=quota,
            vcs=vcs,
            runners=runners,
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
            smoke_runner=lambda cmd, art, tag, to: SmokeTestResult(passed=True, status="passed", detail="OK", command=cmd, verified_at="2026-11-28T00:00:00Z"),
        )

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt_root"):
            results = await engine.execute_plan(project, phases, plan_id="plan_1")

        assert len(results) == 3
        timing = [row["kind"] for row in store.connection.execute("SELECT kind FROM events ORDER BY id") if row["kind"].startswith("timing.merge.")]
        assert timing == ["timing.merge.start", "timing.merge.end"] * 2
        # p1 completed and released
        assert results[0]["phase_id"] == "p1"
        assert results[0]["status"] == "COMPLETED"
        assert "Released" in results[0]["detail"]

        # p2 completed and merged
        assert results[1]["phase_id"] == "p2"
        assert results[1]["status"] == "COMPLETED"
        assert "Merged PR #202" in results[1]["detail"]

        # p3 skipped
        assert results[2]["phase_id"] == "p3"
        assert results[2]["status"] == "SKIPPED"

        # Check morning digest file produced
        digest_file = output_dir / "MORNING_DIGEST.md"
        assert digest_file.exists()
        digest_text = digest_file.read_text(encoding="utf-8")
        assert "Test Desktop App: Continuous Delivery Digest" in digest_text
        assert "Shell Scaffold" in digest_text
        assert "Engine Core" in digest_text


@pytest.mark.asyncio
async def test_live_deck_during_run_after_skipped_phase(tmp_path: Path) -> None:
    db = tmp_path / "e2e.db"
    output_dir = tmp_path / "dist"
    output_dir.mkdir(parents=True, exist_ok=True)

    with Store(db) as store:
        store.migrate()
        events = EventBus(store)
        quota = QuotaLedger(store)
        vcs = FakeGitGh()

        # Phase 1 creates PR, CI passes, merges, releases
        # Phase 2 depends on Phase 1, merges
        # Phase 3 already merged -> skipped
        def on_call(p: str, wd: Path, m: str | None, eff: str) -> None:
            # Runner creates PR in fake VCS
            if "p1" in str(wd):
                from nightshift.engine.deck import generate_deck_data
                deck = generate_deck_data(store, "proj_test")
                assert deck["now"]["phase"] == "Shell Scaffold"
                assert deck["now"]["step"] == "Shell Scaffold: Implementing"
                assert deck["now"]["engine"].startswith("agy")
                assert "estimate" in deck["now"]["eta"]
                assert deck["progress"] == {"done": 0, "total": 2}
                assert [p["phase_id"] for p in deck["skipped"]] == ["p3"]
                assert deck["next"][0]["phase_id"] == "p2"
                vcs.add_pr("feat/p1", number=201)
            elif "p2" in str(wd):
                vcs.add_pr("feat/p2", number=202)

        runners = {
            "agy": FakeRunner(name="agy", on_call=on_call),
            "gemini": FakeRunner.success("gemini"),
            "codex": FakeRunner.success("codex"),
            "claude": FakeRunner.success("claude"),
        }

        # Mock pre-flight disk usage and branch protection
        vcs.branch_protection["main"] = True
        vcs.merged_prs["feat/p3"] = {"number": 203, "url": "https://github.com/test/repo/pull/203"}

        project = ProjectConfig(
            id="proj_test",
            name="Test Desktop App",
            repo="owner/test-app",
            local_path=tmp_path / "repo",
            output_dir=output_dir,
            release_workflow="Desktop build",
            artifact_glob="*.zip",
            smoke_command="nightshift-desktop-selftest",
        )
        project.local_path.mkdir(parents=True, exist_ok=True)

        phases = [
            PhaseDefinition(id="p3", title="Already Merged", branch="feat/p3", prompt="Already done"),
            PhaseDefinition(id="p1", title="Shell Scaffold", branch="feat/p1", prompt="Build shell", auto_merge=True, release_after_merge=True),
            PhaseDefinition(id="p2", title="Engine Core", branch="feat/p2", prompt="Build engine", depends_on=["p1"], auto_merge=True),
        ]

        mock_login_runner = lambda cmd, to: (0, "Logged in to github.com\nOK", "", False)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=mock_login_runner)

        from nightshift.engine.release import SmokeTestResult
        engine = EngineStateMachine(
            store=store,
            event_bus=events,
            quota_ledger=quota,
            vcs=vcs,
            runners=runners,
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
            smoke_runner=lambda cmd, art, tag, to: SmokeTestResult(passed=True, status="passed", detail="OK", command=cmd, verified_at="2026-11-28T00:00:00Z"),
        )

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt_root"):
            results = await engine.execute_plan(project, phases, plan_id="plan_1")

        assert len(results) == 3
        # p1 completed and released
        assert results[1]["phase_id"] == "p1"
        assert results[1]["status"] == "COMPLETED"
        assert "Released" in results[1]["detail"]

        # p2 completed and merged
        assert results[2]["phase_id"] == "p2"
        assert results[2]["status"] == "COMPLETED"
        assert "Merged PR #202" in results[2]["detail"]

        # p3 skipped
        assert results[0]["phase_id"] == "p3"
        assert results[0]["status"] == "SKIPPED"

        # Check morning digest file produced
        digest_file = output_dir / "MORNING_DIGEST.md"
        assert digest_file.exists()
        digest_text = digest_file.read_text(encoding="utf-8")
        assert "Test Desktop App: Continuous Delivery Digest" in digest_text
        assert "Shell Scaffold" in digest_text
        assert "Engine Core" in digest_text


@pytest.mark.asyncio
async def test_stop_after_current_phase(tmp_path: Path) -> None:
    db = tmp_path / "stop.db"
    with Store(db) as store:
        store.migrate()
        events = EventBus(store)
        quota = QuotaLedger(store)
        vcs = FakeGitGh()

        def on_call(p: str, wd: Path, m: str | None, eff: str) -> None:
            vcs.add_pr("feat/p1", number=301)
            # Simulate owner requesting stop while phase 1 is running
            engine.request_stop()

        runners = {"agy": FakeRunner(name="agy", on_call=on_call)}

        project = ProjectConfig(
            id="proj_stop",
            name="Stop App",
            repo="owner/stop-app",
            local_path=tmp_path / "repo",
            output_dir=tmp_path / "dist",
        )
        project.local_path.mkdir(parents=True, exist_ok=True)

        phases = [
            PhaseDefinition(id="p1", title="P1", branch="feat/p1", prompt="Work on P1"),
            PhaseDefinition(id="p2", title="P2", branch="feat/p2", prompt="Work on P2", depends_on=["p1"]),
        ]

        mock_login_runner = lambda cmd, to: (0, "Logged in to github.com\nOK", "", False)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=mock_login_runner)

        engine = EngineStateMachine(
            store=store,
            event_bus=events,
            quota_ledger=quota,
            vcs=vcs,
            runners=runners,
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
        )

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt_root"):
            results = await engine.execute_plan(project, phases, plan_id="plan_stop")

        # P1 completed cleanly, P2 was NOT started!
        assert len(results) == 1
        assert results[0]["phase_id"] == "p1"
        assert results[0]["status"] == "COMPLETED"

        p2_record = store.get_phase("p2")
        assert p2_record is not None
        assert p2_record["status"] == "pending"  # Unstarted, ready to resume on next run!


@pytest.mark.asyncio
async def test_crash_recovery_resumes_cleanly(tmp_path: Path) -> None:
    """Test that restarting the engine after a crash resumes seamlessly from store state."""
    db = tmp_path / "resume.db"
    with Store(db) as store:
        store.migrate()
        events = EventBus(store)
        quota = QuotaLedger(store)
        vcs = FakeGitGh()

        project = ProjectConfig(
            id="proj_resume",
            name="Resume App",
            repo="owner/resume-app",
            local_path=tmp_path / "repo",
            output_dir=tmp_path / "dist",
        )
        project.local_path.mkdir(parents=True, exist_ok=True)

        # Simulate prior run completed p1, and p2 had opened a PR before crashing
        store.create_project("proj_resume", "Resume App", "owner/resume-app", str(tmp_path / "repo"))
        store.create_plan("plan_r", "proj_resume", "Plan")
        store.upsert_phase("p1", "plan_r", "Phase 1", "feat/p1", status="merged")
        store.upsert_phase("p2", "plan_r", "Phase 2", "feat/p2", status="watching_ci", pr_number=402)

        vcs.merged_prs["feat/p1"] = {
            "number": 401,
            "url": "https://github.com/...",
            "mergeCommit": {"oid": "p1_merge_sha"},
        }
        vcs.add_pr("feat/p2", number=402)

        mock_login_runner = lambda cmd, to: (0, "Logged in to github.com\nOK", "", False)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=mock_login_runner)

        from nightshift.runners.base import RunnerResult
        runner = FakeRunner.success("agy")
        reviewer = FakeRunner(
            name="codex",
            responses=[RunnerResult(rc=0, stdout='{"verdict":"APPROVE","summary":"OK","findings":[]}', stderr="")],
        )
        engine = EngineStateMachine(
            store=store,
            event_bus=events,
            quota_ledger=quota,
            vcs=vcs,
            runners={"agy": runner, "codex": reviewer},
            login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True),
        )

        phases = [
            PhaseDefinition(id="p1", title="Phase 1", branch="feat/p1"),
            PhaseDefinition(id="p2", title="Phase 2", branch="feat/p2", depends_on=["p1"]),
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt_root"), patch.object(
            vcs, "watch_workflow_run", wraps=vcs.watch_workflow_run
        ) as watch_build:
            results = await engine.execute_plan(project, phases, plan_id="plan_r")

        assert len(results) == 2
        assert results[0]["status"] == "COMPLETED"
        assert "main build passed" in results[0]["detail"]
        assert results[1]["status"] == "COMPLETED"
        assert "Merged PR #402" in results[1]["detail"]
        assert [call.kwargs["commit_sha"] for call in watch_build.call_args_list] == [
            "p1_merge_sha", "sha_merge_123"
        ]

        # Runner was NOT called for implementation because it resumed at CI watch!
        assert len(runner.calls) == 0
        assert len(reviewer.calls) == 1


def test_single_instance_lock(tmp_path: Path) -> None:
    lock1 = SingleInstanceLock("proj_lock", lock_dir=tmp_path)
    assert lock1.acquire() is True

    # Second lock on same project cannot be acquired
    lock2 = SingleInstanceLock("proj_lock", lock_dir=tmp_path)
    assert lock2.acquire() is False

    lock1.release()
    # Now lock2 can acquire
    assert lock2.acquire() is True
    lock2.release()


def test_imported_project_lock_uses_safe_distinct_filename(tmp_path: Path) -> None:
    from nightshift.engine.planner import import_queue_json

    project_id = import_queue_json({'repo': 'owner/repo'})['project']['id']
    lock = SingleInstanceLock(project_id, lock_dir=tmp_path)
    same = SingleInstanceLock(project_id, lock_dir=tmp_path)
    other = SingleInstanceLock('owner_repo', lock_dir=tmp_path)
    assert lock.lock_file.parent == tmp_path
    assert lock.lock_file == same.lock_file
    assert lock.lock_file != other.lock_file
    assert lock.acquire()
    assert lock.lock_file.exists()
    lock.release()


@pytest.mark.asyncio
async def test_handoff_uses_selected_fallback_on_next_attempt(tmp_path: Path) -> None:
    with Store(tmp_path / "handoff.db") as store:
        store.migrate()
        quota = QuotaLedger(store)
        vcs = FakeGitGh()
        first = FakeRunner.no_op("agy")
        second = FakeRunner(name="gemini", on_call=lambda *args: vcs.add_pr("feat/p1", number=501))
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=lambda cmd, to: (0, "OK", "", False))
        engine = EngineStateMachine(
            store, EventBus(store), quota, vcs=vcs, runners={"agy": first, "gemini": second}, login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
        )
        project = ProjectConfig(id="handoff", name="Handoff", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, [PhaseDefinition(id="p1", title="P1", branch="feat/p1")])
        assert rows[0]["status"] == "COMPLETED"
        assert sum("Read and execute every instruction" in str(call["prompt"]) for call in first.calls) == 1
        assert sum("Read and execute every instruction" in str(call["prompt"]) for call in second.calls) == 1
        assert store.list_handoffs("p1")[0]["to_engine"] == "gemini"


@pytest.mark.asyncio
async def test_merged_phase_resumes_pending_release(tmp_path: Path) -> None:
    with Store(tmp_path / "release.db") as store:
        store.migrate()
        store.create_project("resume", "Resume", "o/r", str(tmp_path))
        store.create_plan("plan_default", "resume", "Plan")
        store.upsert_phase("p1", "plan_default", "P1", "feat/p1", status="parked", pr_number=502)
        store.create_task_with_contract(task_id="task-p1", phase_id="p1", plan_id="plan_default", title="P1", branch="feat/p1")
        store.park_phase("p1", "release failed", "resume")
        quota = QuotaLedger(store)
        vcs = FakeGitGh()
        vcs.artifacts_to_create = ["NightShift-test.apk"]
        vcs.merged_prs["feat/p1"] = {"number": 502, "mergeCommit": {"oid": "merge-sha"}}
        from nightshift.engine.release import SmokeTestResult
        engine = EngineStateMachine(
            store,
            EventBus(store),
            quota,
            vcs=vcs,
            smoke_runner=lambda cmd, art, tag, to: SmokeTestResult(passed=True, status="passed", detail="OK", command=cmd, verified_at="2026-11-28T00:00:00Z"),
        )
        out_dir = tmp_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        fake_art = out_dir / "NightShift-test.zip"
        fake_art.write_bytes(b"PK\x03\x04ok")
        project = ProjectConfig(
            id="resume",
            name="Resume",
            repo="o/r",
            local_path=tmp_path,
            output_dir=out_dir,
            smoke_command="nightshift-desktop-selftest",
        )
        with patch.object(engine.release_mgr, "publish_verified_release", return_value=("v1", [fake_art])) as publish:
            rows = await engine.execute_plan(project, [PhaseDefinition(id="p1", title="P1", branch="feat/p1", release_after_merge=True)])
        assert rows[0]["status"] == "COMPLETED"
        assert store.get_phase("p1")["status"] == "completed"
        assert publish.call_args.kwargs["merge_sha"] == "merge-sha"
        kinds = [row["kind"] for row in store.connection.execute("SELECT kind FROM events ORDER BY id")]
        for activity in ("ci_wait", "release"):
            assert kinds.count(f"timing.{activity}.start") == 1
            assert kinds.count(f"timing.{activity}.end") == 1
        assert store.get_parked("p1") is None


@pytest.mark.asyncio
async def test_reverted_merge_resumes_implementation(tmp_path: Path) -> None:
    with Store(tmp_path / "reverted.db") as store:
        store.migrate()
        store.create_project("resume", "Resume", "o/r", str(tmp_path))
        store.create_plan("plan_default", "resume", "Plan")
        store.upsert_phase("p1", "plan_default", "P1", "feat/p1", status="parked", pr_number=502)
        quota = QuotaLedger(store)
        vcs = FakeGitGh()
        vcs.merged_prs["feat/p1"] = {"number": 502, "mergeCommit": {"oid": "merge-sha"}}
        vcs.merged_prs["nightshift/revert-merge-sha"] = {"number": 503}
        runner = FakeRunner(name="agy", on_call=lambda *args: vcs.add_pr("feat/p1", number=504))
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=lambda cmd, to: (0, "OK", "", False))
        engine = EngineStateMachine(
            store, EventBus(store), quota, vcs=vcs, runners={"agy": runner}, login_checker=logins,
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
        )
        project = ProjectConfig(id="resume", name="Resume", repo="o/r", local_path=tmp_path, output_dir=tmp_path / "out")
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            rows = await engine.execute_plan(project, [PhaseDefinition(id="p1", title="P1", branch="feat/p1")])
        assert runner.calls
        assert rows[0]["status"] == "COMPLETED"


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_function", ["generate_deck_data", "write_morning_digest"])
@pytest.mark.parametrize("failure_call", [1, 3], ids=["during-run", "after-run"])
async def test_digest_failure_does_not_interrupt_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_function: str, failure_call: int,
) -> None:
    import nightshift.engine.state_machine as state_machine

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    original = getattr(state_machine, failing_function)
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise OSError("digest unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(state_machine, failing_function, fail_once)
    with Store(tmp_path / "digest.db") as store:
        store.migrate()
        events = EventBus(store)
        warnings = []
        events.subscribe("digest.failed", warnings.append)
        engine = EngineStateMachine(store, events, QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner.success("agy")})
        monkeypatch.setattr(engine, "pre_flight_checks", lambda project: (True, "OK"))

        async def execute_phase(project, phase, plan_id, base_branch, **kwargs):
            return {"phase_id": phase.id, "title": phase.title, "runner": "agy", "status": "COMPLETED", "detail": "Done"}

        monkeypatch.setattr(engine, "_execute_phase", execute_phase)
        project = ProjectConfig(id="digest-project", name="Test", repo="owner/repo", local_path=tmp_path, output_dir=tmp_path / "out")
        phases = [
            PhaseDefinition(id="p1", title="First", branch="feat/p1", prompt="First"),
            PhaseDefinition(id="p2", title="Second", branch="feat/p2", prompt="Second"),
        ]
        results = await engine.execute_plan(project, phases)

        assert [row["phase_id"] for row in results] == ["p1", "p2"]
        assert [row["status"] for row in results] == ["COMPLETED", "COMPLETED"]
        assert calls == 3
        assert len(warnings) == 1
        assert warnings[0].level == "warn"
        assert warnings[0].plain_text == "The morning digest could not be updated. The run is unaffected."
        assert warnings[0].payload["project_id"] == project.id
        assert "digest unavailable" in warnings[0].payload["error"]


@pytest.mark.asyncio
async def test_lesson_occurrence_failure_does_not_interrupt_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import nightshift.engine.state_machine as state_machine

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    def fail(*args, **kwargs):
        raise OSError("lesson storage unavailable")
    monkeypatch.setattr(state_machine, "record_run_lesson_occurrences", fail)
    with Store(tmp_path / "occurrences.db") as store:
        store.migrate()
        events = EventBus(store)
        warnings = []
        events.subscribe("lessons.occurrences_failed", warnings.append)
        engine = EngineStateMachine(store, events, QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner.success("agy")})
        monkeypatch.setattr(engine, "pre_flight_checks", lambda project: (True, "OK"))
        async def execute_phase(project, phase, plan_id, base_branch, **kwargs):
            events.emit(Event(kind="timeout", plain_text="Timeout", level="error", phase_id=phase.id))
            return {"phase_id": phase.id, "title": phase.title, "runner": "agy", "status": "COMPLETED", "detail": "Done"}
        monkeypatch.setattr(engine, "_execute_phase", execute_phase)
        project = ProjectConfig(id="lesson-project", name="Test", repo="owner/repo", local_path=tmp_path, output_dir=tmp_path / "out")
        results = await engine.execute_plan(project, [PhaseDefinition(id="p1", title="First", branch="feat/p1", prompt="First")])
        assert results[0]["status"] == "COMPLETED"
        assert len(warnings) == 1
        assert warnings[0].level == "warn"
        assert warnings[0].plain_text == "Lesson statistics could not be updated. The run is unaffected."


@pytest.mark.asyncio
async def test_run_records_lesson_occurrences(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nightshift.lessons import LessonsLibrary

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    with Store(tmp_path / "automatic.db") as store:
        store.migrate()
        library = LessonsLibrary(store)
        library.add(id="timeout", kind="lesson", text="Avoid timeout", tags={"error_type": ["timeout"]}, replay={"x": 1}, created_at="2020-01-01T00:00:00+00:00")
        events = EventBus(store)
        engine = EngineStateMachine(store, events, QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner.success("agy")})
        monkeypatch.setattr(engine, "pre_flight_checks", lambda project: (True, "OK"))
        async def execute_phase(project, phase, plan_id, base_branch, **kwargs):
            events.emit(Event(kind="timeout", plain_text="Timeout", level="error", phase_id=phase.id))
            return {"phase_id": phase.id, "title": phase.title, "runner": "agy", "status": "COMPLETED", "detail": "Done"}
        monkeypatch.setattr(engine, "_execute_phase", execute_phase)
        project = ProjectConfig(id="automatic-project", name="Test", repo="owner/repo", local_path=tmp_path, output_dir=tmp_path / "out")
        results = await engine.execute_plan(project, [PhaseDefinition(id="p1", title="First", branch="feat/p1", prompt="First")])
        assert results[0]["status"] == "COMPLETED"
        assert library.repeat_mistake_rate() == {"occurrences": 1, "repeats": 1, "rate": 1.0}
