"""Live CI observations: fake watcher -> observation store -> ledger payload, apart from gate evidence."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nightshift.engine.ci import CiObservation, CiPipelineManager
from nightshift.engine.pipeline_evidence import (
    DEFAULT_NIGHTSHIFT_REQUIRED_JOBS,
    CiJobCheck,
    resolve_required_ci_jobs,
    validate_ci_evidence,
)
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.state_machine import ProjectConfig
from nightshift.engine.verify import RiskAssessment
from nightshift.engine.vcs import FakeGitGh
from nightshift.modules.pipeline_ledger import PipelineLedgerService, _ci_requirements
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner
from nightshift.store import Store

HEAD = "a" * 40
OTHER = "b" * 40
JOB_URL = "https://app.circleci.com/pipelines/github/o/r/1/workflows/w/jobs/7"


def _job(name: str, status: str, sha: str = HEAD, **over: Any) -> CiJobCheck:
    return CiJobCheck(
        name=name, status=status, commit_sha=sha, build_id="7", duration_seconds=30.0,
        provider="circleci", details_url=JOB_URL, **over,
    )


def _store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "obs.db")
    store.migrate()
    with store.connection:
        store.connection.execute(
            "INSERT INTO projects (id,name,repo,local_path,created_at,updated_at) VALUES ('p','P','o/r','x','2026-01-01','2026-01-01')"
        )
        store.connection.execute(
            "INSERT INTO plans (id,project_id,title,created_at,updated_at) VALUES ('plan','p','Plan','2026-01-01','2026-01-01')"
        )
        store.connection.execute("INSERT INTO phases (id,plan_id,title,branch) VALUES ('phase','plan','Phase','feat/p1')")
    store.create_task_with_contract(task_id="task", phase_id="phase", plan_id="plan", title="Task", branch="feat/p1")
    store.connection.commit()
    return store


def _recorder(store: Store):
    def record(observations: list[CiObservation]) -> None:
        for o in observations:
            store.record_ci_observation(
                task_id="task", repo="o/r", head_sha=o.head_sha, job=o.job, status=o.status,
                observed_sha=o.observed_sha, provider=o.provider, details_url=o.details_url,
                build_id=o.build_id, note=o.note,
            )

    return record


async def _watch(store: Store, vcs: FakeGitGh, tmp_path: Path, record: Any) -> Any:
    mgr = CiPipelineManager(vcs, store, Scheduler(store, QuotaLedger(store)), {"agy": FakeRunner(name="agy")})
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    return await mgr.watch_and_heal(
        repo="o/r", local_repo=tmp_path, worktree_dir=wt, phase_id="phase", phase_title="P", branch="feat/p1",
        pr_number=11, initial_engine="agy", risk=RiskAssessment(level="low"), max_retries=0,
        on_ci_observation=record,
    )


def _payload_task(store: Store) -> dict[str, Any]:
    overview = PipelineLedgerService(store).get_overview(project_id="p")
    return next(t for t in overview["activeTasks"] if t["id"] == "task")


@pytest.mark.asyncio
async def test_failed_ci_still_reaches_the_ledger_with_provider_and_exact_head(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)
        vcs.ci_results[11] = [False, False]
        vcs.commit_ci_checks[HEAD] = [
            _job("desktop-gates", "success"),
            _job("desktop-backend", "failed"),
            _job("desktop-frontend", "running"),
            # A result that belongs to another commit is kept as such, never merged into this head.
            _job("desktop-package", "success", sha=OTHER),
        ]
        res = await _watch(store, vcs, tmp_path, _recorder(store))
        assert res.passed is False  # the watcher's result and the gates are unchanged

        obs = {o["job"]: o for o in _payload_task(store)["ciObservations"]}
        assert obs["desktop-backend"]["status"] == "failed"
        assert obs["desktop-frontend"]["status"] == "running"
        assert obs["desktop-gates"]["status"] == "success"
        for o in obs.values():
            assert o["repo"] == "o/r" and o["headSha"] == HEAD and o["provider"] == "circleci"
            assert o["detailsUrl"] == JOB_URL
        assert obs["desktop-package"]["observedSha"] == OTHER  # wrong commit, flagged for the card
        # Display-only: nothing was written as gate evidence, so no merge gate can read it.
        assert store.list_evidence_for_task("task") == []


@pytest.mark.asyncio
async def test_statuses_step_queued_running_failed_while_the_watcher_is_live(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)
        vcs.ci_results[11] = [False, False]
        seen_in_ledger: list[str] = []
        record = _recorder(store)

        def recording(observations: list[CiObservation]) -> None:
            record(observations)
            # What the app would read at this very moment, while the watch is still running.
            rows = _payload_task(store)["ciObservations"]
            seen_in_ledger.append(next((r["status"] for r in rows if r["job"] == "desktop-backend"), "none"))

        def at(status: str) -> Any:
            return lambda: vcs.commit_ci_checks.__setitem__(HEAD, [_job("desktop-backend", status)])

        # One watch, three readings: no second polling loop, no change to the watch's own result.
        vcs.ci_poll_steps[11] = [at("queued"), at("running"), at("failed")]
        res = await _watch(store, vcs, tmp_path, recording)
        assert res.passed is False
        assert seen_in_ledger[:3] == ["queued", "running", "failed"]
        assert seen_in_ledger[-1] == "failed"
        assert store.list_evidence_for_task("task") == []
        # Every poll used the cheap status lookup; the authoritative read (artifacts and all) never ran.
        assert vcs.ci_status_calls >= 3 and vcs.ci_checks_calls == 0


@pytest.mark.asyncio
async def test_head_moving_during_the_watch_ends_it_and_is_reported(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)
        ran: list[str] = []

        def first() -> None:
            ran.append("first")
            vcs.commit_ci_checks[HEAD] = [_job("desktop-backend", "running")]

        def push() -> None:
            ran.append("push")
            vcs.prs["feat/p1"]["headRefOid"] = OTHER  # a new commit lands mid-watch

        vcs.ci_poll_steps[11] = [first, push, lambda: ran.append("never")]  # type: ignore[list-item]
        res = await _watch(store, vcs, tmp_path, _recorder(store))
        assert res.passed is False and "head changed" in res.detail
        assert ran == ["first", "push"]  # the wait stopped at the moved head
        rows = {r["job"]: r for r in _payload_task(store)["ciObservations"]}
        assert rows[""]["status"] == "head_changed"
        assert (rows[""]["headSha"], rows[""]["observedSha"]) == (HEAD, OTHER)
        # The earlier running reading stays scoped to the head it belongs to.
        assert rows["desktop-backend"]["headSha"] == HEAD


@pytest.mark.asyncio
async def test_provider_outage_then_recovery_replaces_the_unavailable_marker(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)
        vcs.ci_results[11] = [False, False]
        vcs.ci_status_error = RuntimeError("provider down")
        statuses: list[list[str]] = []
        record = _recorder(store)

        def recording(observations: list[CiObservation]) -> None:
            record(observations)
            statuses.append([r["status"] for r in _payload_task(store)["ciObservations"]])

        def recover() -> None:
            vcs.ci_status_error = None
            vcs.commit_ci_checks[HEAD] = [_job("desktop-backend", "failed")]

        vcs.ci_poll_steps[11] = [lambda: None, recover]
        res = await _watch(store, vcs, tmp_path, recording)
        assert res.passed is False
        assert statuses[0] == ["unavailable"]
        # After recovery only the real reading remains for this head; the old marker is gone.
        assert statuses[-1] == ["failed"]


@pytest.mark.asyncio
async def test_unreadable_results_after_green_fail_closed_instead_of_crashing(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)  # the watch itself reports green

        def broken(repo: str, sha: str, branch: str = "") -> list[CiJobCheck]:
            raise RuntimeError("provider down")

        vcs.get_commit_ci_checks = broken  # type: ignore[method-assign]
        res = await _watch(store, vcs, tmp_path, _recorder(store))
        # Gates are not weakened: a result NightShift cannot read back is never treated as verified.
        assert res.passed is False
        assert res.block_reason == "ci_results_unreadable"
        assert "could not read the check results" in res.detail
        assert res.ci_jobs == [] and res.checked_sha == HEAD
        rows = {r["job"]: r for r in _payload_task(store)["ciObservations"]}
        # The polls read fine; only the final authoritative read failed, and that is shown as unavailable.
        assert (rows[""]["status"], rows[""]["headSha"]) == ("unavailable", HEAD)
        assert vcs.ci_status_calls >= 1 and vcs.ci_checks_calls == 0  # broken() replaced the counted method
        assert store.list_evidence_for_task("task") == []


@pytest.mark.asyncio
async def test_green_run_reads_the_authoritative_checks_exactly_once_after_the_polls(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)
        vcs.ci_poll_steps[11] = [lambda: None, lambda: None, lambda: None]
        res = await _watch(store, vcs, tmp_path, _recorder(store))
        assert res.passed is True
        assert vcs.ci_status_calls >= 3  # cheap readings on each poll
        assert vcs.ci_checks_calls == 1  # the authoritative read, once, after green
        assert len(res.ci_jobs) > 0


def _gh_script(monkeypatch: pytest.MonkeyPatch, replies: list[tuple[int, str, str, bool]]) -> list[list[str]]:
    from nightshift.engine import vcs as vcs_mod

    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        calls.append(args)
        return replies[min(len(calls), len(replies)) - 1]

    monkeypatch.setattr(vcs_mod, "run_subprocess_with_timeout", fake_run)
    return calls


def _checks(*pairs: tuple[str, str]) -> tuple[int, str, str, bool]:
    # gh exits non-zero while checks are failing or pending; the structured output decides.
    return 8, json.dumps([{"name": n, "bucket": b} for n, b in pairs]), "", False


def test_real_watch_reads_structured_checks_each_poll_and_ends_when_none_pending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [
        _checks(("a", "pending"), ("b", "pending")),
        _checks(("a", "pass"), ("b", "pending")),
        _checks(("a", "pass"), ("b", "pass"), ("c", "skipping")),
    ])
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 0
    polls: list[int] = []
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=30, on_poll=lambda: polls.append(1))
    assert ok is True and "3 checks" in msg
    assert len(polls) == 3 and len(calls) == 3
    assert "--json" in calls[0] and "--watch" not in calls[0]


def test_real_watch_waits_for_pending_before_reporting_a_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [
        _checks(("a", "fail"), ("b", "pending")),
        _checks(("a", "fail"), ("b", "pass")),
    ])
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 0
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=30, on_poll=lambda: None)
    assert ok is False and msg == "Checks failed: a"
    assert len(calls) == 2  # it did not stop while b was still running


def test_real_watch_stops_when_the_poll_says_the_head_moved_and_honours_its_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [_checks(("a", "pending"))])
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 0
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=30, on_poll=lambda: False)
    assert ok is False and "head changed" in msg and len(calls) == 1
    # Never finishing ends at the deadline with a failure, not a hang.
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=0, on_poll=lambda: None)
    assert ok is False and "Timed out" in msg


def test_real_watch_gives_up_on_unreadable_or_empty_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [(1, "", "no checks reported", False)])
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 0
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=30, on_poll=lambda: None)
    assert ok is False and msg == "no checks reported" and len(calls) == 3


def test_real_watch_without_a_poll_is_still_gh_watch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [(0, "all good", "", False)])
    ok, msg = SubprocessGitGh().watch_pr_checks("o/r", 5, tmp_path)
    assert (ok, msg) == (True, "all good") and "--watch" in calls[0]


def test_real_watch_ends_at_once_on_runner_stopped_without_polling_or_sleeping(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine import vcs as vcs_mod
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [(1, "", "Runner stopped", False)])
    slept: list[float] = []
    monkeypatch.setattr(vcs_mod.time, "sleep", lambda s: slept.append(s))
    polls: list[int] = []
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 30
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=3600, on_poll=lambda: polls.append(1))
    assert (ok, msg) == (False, "Runner stopped")
    assert len(calls) == 1 and polls == [] and slept == []  # no reading published, no second poll, no sleep


def test_real_watch_does_not_start_a_poll_when_already_stopped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine import vcs as vcs_mod
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [_checks(("a", "pending"))])
    monkeypatch.setattr(vcs_mod, "runner_stopped", lambda *a: True)
    ok, msg = SubprocessGitGh().watch_pr_checks("o/r", 5, tmp_path, on_poll=lambda: None)
    assert (ok, msg) == (False, "Runner stopped") and calls == []


def test_real_watch_honours_a_stop_during_the_sleep_within_a_second(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine import vcs as vcs_mod
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [_checks(("a", "pending"))])
    now = {"t": 0.0}
    slept: list[float] = []

    class Clock:
        def elapsed(self) -> float:
            return now["t"]

    def sleep(s: float) -> None:
        slept.append(s)
        now["t"] += s

    monkeypatch.setattr(vcs_mod, "SleepClock", Clock)
    monkeypatch.setattr(vcs_mod.time, "sleep", sleep)
    # Not stopped before the first check or the first slice of sleep; stopped after that.
    state = {"n": 0}

    def stopped(*a: object) -> bool:
        state["n"] += 1
        return state["n"] > 2

    monkeypatch.setattr(vcs_mod, "runner_stopped", stopped)
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 30
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=3600, on_poll=lambda: None)
    assert (ok, msg) == (False, "Runner stopped")
    assert len(calls) == 1 and slept == [1.0]  # one short slice, then out: not the whole 30 seconds


def test_real_watch_deadline_uses_the_sleep_aware_clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nightshift.engine import vcs as vcs_mod
    from nightshift.engine.vcs import SubprocessGitGh

    calls = _gh_script(monkeypatch, [_checks(("a", "pending"))])
    now = {"t": 0.0}

    class Clock:
        def elapsed(self) -> float:
            return now["t"]

    def sleep(s: float) -> None:
        now["t"] += 100.0  # the machine was suspended: active time says far more passed

    monkeypatch.setattr(vcs_mod, "SleepClock", Clock)
    monkeypatch.setattr(vcs_mod.time, "sleep", sleep)
    gh = SubprocessGitGh()
    gh.poll_interval_seconds = 5
    ok, msg = gh.watch_pr_checks("o/r", 5, tmp_path, timeout_seconds=30, on_poll=lambda: None)
    # The clock (not wall time) decides: after one sleep the 30 second watch has run out.
    assert ok is False and "Timed out" in msg and len(calls) == 1


def test_poll_status_lookup_is_two_cheap_reads_with_no_artifact_or_circleci_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from nightshift.engine import vcs as vcs_mod
    from nightshift.engine.vcs import SubprocessGitGh

    runs = {"check_runs": [
        {"name": "ci/circleci: desktop-gates", "status": "completed", "conclusion": "success", "head_sha": HEAD, "id": 7,
         "details_url": "https://circleci.com/gh/o/r/7"},
        {"name": "lint", "status": "in_progress", "head_sha": HEAD, "id": 8,
         "details_url": "https://github.com/o/r/actions/runs/55/job/8"},
    ]}
    status = {"sha": HEAD, "statuses": [{"context": "ci/circleci: desktop-gates", "state": "success"},
                                         {"context": "extra", "state": "pending", "target_url": "https://example.com/x"}]}
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        calls.append(args)
        return 0, json.dumps(runs if "check-runs" in args[2] else status), "", False

    monkeypatch.setattr(vcs_mod, "run_subprocess_with_timeout", fake_run)
    jobs = SubprocessGitGh().get_commit_ci_status("o/r", HEAD, branch="b")
    assert len(calls) == 2 and all(a[:2] == ["gh", "api"] for a in calls)
    assert not any("artifacts" in a[2] or "actions/jobs" in a[2] for a in calls)
    by = {j.name: j for j in jobs}
    assert by["desktop-gates"].provider == "circleci" and by["desktop-gates"].status == "success"
    assert by["lint"].provider == "github_actions" and by["lint"].status == "in_progress"
    assert by["extra"].status == "running" and by["extra"].provider == "" and by["extra"].details_url == ""
    assert all(j.artifacts == [] and j.commit_sha == HEAD for j in jobs)
    assert len(jobs) == 3  # the circleci status was already covered by its check run


def test_poll_status_lookup_raises_only_when_nothing_could_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from nightshift.engine import vcs as vcs_mod
    from nightshift.engine.vcs import SubprocessGitGh

    monkeypatch.setattr(vcs_mod, "run_subprocess_with_timeout", lambda *a, **k: (1, "", "boom", False))
    with pytest.raises(RuntimeError):
        SubprocessGitGh().get_commit_ci_status("o/r", HEAD)
    assert SubprocessGitGh().get_commit_ci_status("o/r", "") == []


@pytest.mark.asyncio
async def test_a_moved_head_is_reported_for_the_head_that_was_watched(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)
        vcs.branches["feat/p1"] = OTHER  # the local checkout no longer matches the pull request head
        vcs.worktrees["feat/p1"] = tmp_path / "wt"
        res = await _watch(store, vcs, tmp_path, _recorder(store))
        assert res.passed is False
        rows = _payload_task(store)["ciObservations"]
        assert [(r["status"], r["headSha"], r["observedSha"]) for r in rows] == [("head_changed", HEAD, OTHER)]


@pytest.mark.asyncio
async def test_a_failing_observer_never_changes_the_ci_result(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        vcs = FakeGitGh()
        vcs.add_pr("feat/p1", number=11, head_sha=HEAD)

        def boom(observations: list[CiObservation]) -> None:
            raise RuntimeError("store unavailable")

        res = await _watch(store, vcs, tmp_path, boom)
        assert res.passed is True


def test_observations_keep_the_latest_reading_per_head_and_job(tmp_path: Path) -> None:
    with _store(tmp_path) as store:
        rec = _recorder(store)
        rec([CiObservation(head_sha=HEAD, status="unavailable", note="not yet")])
        rec([CiObservation(head_sha=HEAD, job="j", status="running", observed_sha=HEAD)])
        rec([CiObservation(head_sha=HEAD, job="j", status="failed", observed_sha=HEAD)])
        rows = store.list_ci_observations("task")
        # The job reading replaced the earlier note, and the latest status wins.
        assert [(r["job"], r["status"]) for r in rows] == [("j", "failed")]
        rec([CiObservation(head_sha=OTHER, job="j", status="running", observed_sha=OTHER)])
        assert {(r["head_sha"], r["status"]) for r in store.list_ci_observations("task")} == {(HEAD, "failed"), (OTHER, "running")}


def test_requirements_keep_absent_empty_and_configured_apart() -> None:
    defaults = list(DEFAULT_NIGHTSHIFT_REQUIRED_JOBS)
    for absent in (None, "", "not json", "{}", "42"):
        assert _ci_requirements({"required_ci_jobs_json": absent}) == {"jobs": defaults, "source": "default"}
    # Explicitly empty is NOT folded into the defaults: the gate fails closed on it.
    assert _ci_requirements({"required_ci_jobs_json": "[]"}) == {"jobs": [], "source": "empty"}
    assert _ci_requirements({"required_ci_jobs_json": json.dumps(["a"])}) == {"jobs": ["a"], "source": "project"}


@pytest.mark.parametrize("raw", [None, "", "[]", json.dumps(["a", "b"]), "not json", ["x"], []])
def test_ledger_and_gate_resolve_requirements_identically(raw: Any) -> None:
    jobs, source = resolve_required_ci_jobs(raw, "o/r")
    project = {"id": "p", "repo": "o/r", "local_path": "x", "required_ci_jobs_json": raw}
    assert ProjectConfig.from_dict(project).required_ci_jobs == jobs
    if source == "empty":
        # The real gate fails closed on this exact configuration.
        result = validate_ci_evidence(
            expected_commit_sha=HEAD, required_jobs=jobs, observed_jobs=[_job("desktop-gates", "success")]
        )
        assert result.verified is False
        assert result.rejection_reason == "no_required_jobs_configured"
