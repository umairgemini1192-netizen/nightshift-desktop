"""Night-Shift's own CI job names must never be required of another project's CI."""

from __future__ import annotations

from nightshift.engine.pipeline_evidence import (
    DEFAULT_NIGHTSHIFT_REQUIRED_JOBS,
    resolve_required_ci_jobs,
    validate_ci_evidence,
)
from nightshift.engine.state_machine import NO_REQUIRED_JOBS_REASON, ProjectConfig


def test_nightshift_repo_keeps_its_built_in_jobs():
    jobs, source = resolve_required_ci_jobs(None, "umairgemini1192-netizen/nightshift-desktop")
    assert jobs == list(DEFAULT_NIGHTSHIFT_REQUIRED_JOBS) and source == "default"
    assert resolve_required_ci_jobs(None)[0] == list(DEFAULT_NIGHTSHIFT_REQUIRED_JOBS)


def test_other_repo_without_jobs_is_unset_not_nightshift_jobs():
    for raw in (None, "", "not json", "{}"):
        assert resolve_required_ci_jobs(raw, "umairgemini1192-netizen/drivelift-android") == ([], "empty")


def test_other_repo_with_its_own_jobs_uses_them():
    jobs, source = resolve_required_ci_jobs('["android-build", "android-ui-contract"]', "owner/drivelift-android")
    assert jobs == ["android-build", "android-ui-contract"] and source == "project"


def test_project_config_reads_repo():
    cfg = ProjectConfig.from_dict({"id": "d", "repo": "owner/drivelift-android", "local_path": "x"})
    assert cfg.required_ci_jobs == []
    cfg = ProjectConfig.from_dict({"id": "n", "repo": "owner/nightshift-desktop", "local_path": "x"})
    assert cfg.required_ci_jobs == list(DEFAULT_NIGHTSHIFT_REQUIRED_JOBS)


def test_gate_says_what_to_set():
    result = validate_ci_evidence(
        expected_commit_sha="a" * 40, required_jobs=[], observed_jobs=[],
    )
    assert not result.verified and result.rejection_reason == "no_required_jobs_configured"
    assert "required CI jobs" in result.details[0]
    assert NO_REQUIRED_JOBS_REASON.startswith("Setup needed")


def test_phase_parks_before_any_ai_work_when_no_jobs_are_set(tmp_path):
    import asyncio
    from unittest.mock import patch

    from nightshift.engine.logins import LoginHealthChecker
    from nightshift.engine.planner import PhaseDefinition
    from nightshift.engine.state_machine import EngineStateMachine
    from nightshift.engine.vcs import FakeGitGh
    from nightshift.events import EventBus
    from nightshift.quota.ledger import QuotaLedger
    from nightshift.runners.fake import FakeRunner
    from nightshift.store import Store

    with Store(tmp_path / "nojobs.db") as store, patch(
        "nightshift.engine.logins.resolve_bin", return_value="tool.exe"
    ), patch("nightshift.engine.state_machine.shutil.disk_usage", return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3)):
        store.migrate()
        quota = QuotaLedger(store)
        logins = LoginHealthChecker(store=store, quota_ledger=quota, command_runner=lambda c, t: (0, "Logged in", "", False))
        runner = FakeRunner(name="agy")
        engine = EngineStateMachine(store, EventBus(store), quota, vcs=FakeGitGh(), runners={"agy": runner}, login_checker=logins)
        project = ProjectConfig(
            id="p-nojobs", name="P", repo="o/drivelift-android", local_path=tmp_path,
            output_dir=tmp_path / "out", required_ci_jobs=[],
        )
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            asyncio.run(engine.execute_plan(project, [PhaseDefinition(id="pnj", title="No jobs", branch="feat/nojobs")]))

        assert (store.get_parked("pnj") or {}).get("reason") == NO_REQUIRED_JOBS_REASON
        assert not runner.calls, "no AI call is spent on a phase that could never merge"
        kinds = [e["kind"] for e in store.list_events(limit=-1)]
        assert "park.retry_scheduled" not in kinds


def test_setup_park_is_never_retried_even_with_a_stale_transient_task_block(tmp_path):
    from nightshift.engine.planner import PhaseDefinition
    from nightshift.engine.state_machine import EngineStateMachine
    from nightshift.engine.vcs import FakeGitGh
    from nightshift.events import EventBus
    from nightshift.quota.ledger import QuotaLedger
    from nightshift.store import Store

    with Store(tmp_path / "stale.db") as store:
        store.migrate()
        engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=FakeGitGh(), runners={})
        phase = PhaseDefinition(id="pst", title="Stale", branch="feat/stale")
        store.connection.execute(
            "INSERT INTO projects (id,name,repo,local_path,created_at,updated_at) VALUES ('p','P','o/r','x','now','now')"
        )
        store.connection.execute("INSERT INTO plans (id,project_id,title,created_at,updated_at) VALUES ('plan','p','Plan','now','now')")
        store.connection.execute("INSERT INTO phases (id,plan_id,title,branch) VALUES ('pst','plan','Stale','feat/stale')")
        store.connection.commit()
        store.create_task_with_contract(task_id="task-pst", phase_id="pst", plan_id="plan", title="T", branch="feat/stale")
        store.connection.execute(
            "UPDATE tasks SET status='BLOCKED', block_reason='no_independent_reviewer' WHERE id='task-pst'"
        )
        store.connection.commit()
        engine._park_phase("p", phase, reason=NO_REQUIRED_JOBS_REASON, next_step="Set the project's required CI jobs")
        assert not engine._is_transient_park(phase)
