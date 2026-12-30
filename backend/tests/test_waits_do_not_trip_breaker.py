"""Waits (approvals, dependencies, CI still running) never trip the breaker; the gate can auto-approve safe test splits."""

from __future__ import annotations

from pathlib import Path

import pytest

from nightshift.engine.pipeline_contracts import DiffPathEntry, MergeGate
from nightshift.engine.pipeline_evidence import CiJobCheck, persist_ci_evidence, validate_ci_evidence
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig, WAITING_BLOCK_REASONS
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store

from test_s1b_import_delivery_safety import _make_store, _seed_project_and_task


def _engine(tmp_path: Path) -> EngineStateMachine:
    store = Store(tmp_path / "x.db")
    store.migrate()
    engine = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner(name="agy")})
    engine._ci_pending_poll_seconds = 0.001
    return engine


def test_only_real_waits_are_exempt_from_the_breaker(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    phase = PhaseDefinition(id="p1", title="P1", branch="b")
    for reason in ("awaiting_owner_approval", "awaiting_combined_governance_approval", "dependencies_unmerged", "no_independent_reviewer"):
        assert reason in WAITING_BLOCK_REASONS
        engine._note_park_cause(phase, reason)
        assert engine._parked_waiting_for_reviewer(phase) is True
    # a real failure afterwards clears the exemption
    for reason in ("ci_job_failed", "diff_guard_failed", ""):
        engine._note_park_cause(phase, "no_independent_reviewer")
        engine._note_park_cause(phase, reason)
        assert engine._parked_waiting_for_reviewer(phase) is False


@pytest.mark.asyncio
async def test_running_ci_job_is_waited_for_then_passes(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    project = ProjectConfig(id="p", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path)
    project.required_ci_jobs = ["desktop-backend", "desktop-package"]
    phase = PhaseDefinition(id="p1", title="P1", branch="b")
    running = [CiJobCheck(name="desktop-backend", status="success", commit_sha="s", build_id="1", duration_seconds=30.0),
               CiJobCheck(name="desktop-package", status="running", commit_sha="s", build_id="2", duration_seconds=0.0)]
    done = [CiJobCheck(name="desktop-backend", status="success", commit_sha="s", build_id="1", duration_seconds=30.0),
            CiJobCheck(name="desktop-package", status="success", commit_sha="s", build_id="2", duration_seconds=90.0)]
    reads = iter([running, done])
    engine.vcs.get_commit_ci_checks = lambda repo, sha, branch=None: next(reads)  # type: ignore[method-assign]
    out = await engine._wait_for_required_ci_jobs(project, phase, "s", running)
    assert [j.status for j in out] == ["success", "success"]


@pytest.mark.asyncio
async def test_ci_wait_gives_up_after_budget_and_failed_jobs_do_not_wait(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine._ci_pending_wait_seconds = 0.005
    project = ProjectConfig(id="p", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path)
    project.required_ci_jobs = ["desktop-package"]
    phase = PhaseDefinition(id="p1", title="P1", branch="b")
    stuck = [CiJobCheck(name="desktop-package", status="running", commit_sha="s", build_id="2", duration_seconds=0.0)]
    engine.vcs.get_commit_ci_checks = lambda repo, sha, branch=None: stuck  # type: ignore[method-assign]
    assert (await engine._wait_for_required_ci_jobs(project, phase, "s", stuck))[0].status == "running"
    failed = [CiJobCheck(name="desktop-package", status="failed", commit_sha="s", build_id="2", duration_seconds=5.0)]
    calls: list[int] = []
    engine.vcs.get_commit_ci_checks = lambda repo, sha, branch=None: calls.append(1) or failed  # type: ignore[method-assign]
    assert (await engine._wait_for_required_ci_jobs(project, phase, "s", failed))[0].status == "failed"
    assert calls == []


@pytest.mark.asyncio
async def test_ci_wait_stops_at_once_when_stop_requested(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine._stop_requested = True
    project = ProjectConfig(id="p", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path)
    project.required_ci_jobs = ["desktop-package"]
    stuck = [CiJobCheck(name="desktop-package", status="running", commit_sha="s", build_id="2", duration_seconds=0.0)]
    engine.vcs.get_commit_ci_checks = lambda *a, **k: pytest.fail("must not poll after stop")  # type: ignore[method-assign]
    out = await engine._wait_for_required_ci_jobs(project, PhaseDefinition(id="p1", title="P1", branch="b"), "s", stuck)
    assert out is stuck and engine._ci_wait_interrupted is True
    assert "stopped_while_ci_running" in WAITING_BLOCK_REASONS


@pytest.mark.asyncio
async def test_ci_wait_stops_after_sleep_without_polling(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    project = ProjectConfig(id="p", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path)
    project.required_ci_jobs = ["desktop-package"]
    stuck = [CiJobCheck(name="desktop-package", status="running", commit_sha="s", build_id="2", duration_seconds=0.0)]
    engine.vcs.get_commit_ci_checks = lambda *a, **k: pytest.fail("must not poll after stop")  # type: ignore[method-assign]

    async def _stop_during_sleep(_: float) -> None:
        engine._stop_requested = True

    import nightshift.engine.state_machine as sm
    orig = sm.asyncio.sleep
    sm.asyncio.sleep = _stop_during_sleep  # type: ignore[assignment]
    try:
        await engine._wait_for_required_ci_jobs(project, PhaseDefinition(id="p1", title="P1", branch="b"), "s", stuck)
    finally:
        sm.asyncio.sleep = orig  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_ci_wait_does_not_wait_on_a_doomed_commit_and_survives_read_errors(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    project = ProjectConfig(id="p", name="P", repo="o/r", local_path=tmp_path, output_dir=tmp_path)
    project.required_ci_jobs = ["desktop-backend", "desktop-package"]
    phase = PhaseDefinition(id="p1", title="P1", branch="b")
    doomed = [CiJobCheck(name="desktop-backend", status="failed", commit_sha="s", build_id="1", duration_seconds=3.0),
              CiJobCheck(name="desktop-package", status="running", commit_sha="s", build_id="2", duration_seconds=0.0)]
    engine.vcs.get_commit_ci_checks = lambda *a, **k: pytest.fail("a failed sibling means no waiting")  # type: ignore[method-assign]
    assert await engine._wait_for_required_ci_jobs(project, phase, "s", doomed) is doomed
    running = [doomed[1]]
    done = [CiJobCheck(name="desktop-package", status="success", commit_sha="s", build_id="2", duration_seconds=90.0)]
    seq = iter(["boom", done])

    def _flaky(*a: object, **k: object) -> list[CiJobCheck]:
        v = next(seq)
        if v == "boom":
            raise RuntimeError("api down")
        return v  # type: ignore[return-value]

    engine.vcs.get_commit_ci_checks = _flaky  # type: ignore[method-assign]
    assert (await engine._wait_for_required_ci_jobs(project, phase, "s", running))[0].status == "success"


def test_engine_reads_the_two_settings_default_on_and_off_with_zero(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    store.migrate()
    e = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner(name="agy")})
    assert e.merge_gate.auto_approve_owner_gate is True and e.merge_gate.auto_approve_combined_governance is True
    store.set_setting("pipeline.autoApproveOwnerGate", "0")
    store.set_setting("pipeline.autoApproveCombinedGovernance", "0")
    e2 = EngineStateMachine(store, EventBus(store), QuotaLedger(store), vcs=FakeGitGh(), runners={"agy": FakeRunner(name="agy")})
    assert e2.merge_gate.auto_approve_owner_gate is False and e2.merge_gate.auto_approve_combined_governance is False


def _gate_result(tmp_path: Path, gate: MergeGate, before: str, after: str, review: bool = False, record_review: bool = False):
    store = _make_store(tmp_path)
    _, task, contract = _seed_project_and_task(
        store, tmp_path, risk_class="business_logic", require_codex_review=0,
        allowed_globs=["backend/nightshift/**", "backend/tests/**"],
    )
    head = "sha2222"
    jobs = [CiJobCheck(name="desktop-backend", status="success", commit_sha=head, build_id="11", duration_seconds=20.0)]
    persist_ci_evidence(
        store, task_id=task["id"], contract_sha256=contract["contract_sha256"], commit_sha=head, kind="ci_check",
        observed_jobs=jobs,
        validation=validate_ci_evidence(expected_commit_sha=head, required_jobs=["desktop-backend"], observed_jobs=jobs),
    )
    if record_review:
        store.record_evidence(
            task_id=task["id"], contract_sha256=contract["contract_sha256"], commit_sha=head, kind="review",
            source="review:codex",
            metadata={"reviewer_engine": "codex", "reviewer_provider": "openai", "reviewer_tier": "standard", "verdict": "APPROVE", "p1_count": 0},
            verified=True,
        )
    records = store.list_evidence_records(task["id"], commit_sha=head)
    return gate.authorize_merge(
        task=task, contract=contract, head_sha=head, expected_base_sha="b", current_base_sha="b",
        diff_entries=[DiffPathEntry(status="M", path="backend/nightshift/foo.py"), DiffPathEntry(status="M", path="backend/tests/test_foo.py")],
        diff_content="", test_file_snapshots={"backend/tests/test_foo.py": (before, after)},
        evidence_records=records,
        required_ci_jobs=["desktop-backend"], require_review_evidence=review,
        reviewer_provider="openai", reviewer_engine="codex", reviewer_tier="standard",
    )


STRICT = ("def test_t():\n    assert 1 == 1\n", "def test_t():\n    assert 1 == 1\n    assert 2 == 2\n")
RELAXED = ("def test_t():\n    assert 1 == 1\n    assert 2 == 2\n", "def test_t():\n    assert 1 == 1\n")


def test_stricter_split_is_auto_approved_when_enabled(tmp_path: Path) -> None:
    on = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=True)
    # the split is no longer what blocks; only the separate owner gate for governance work remains
    assert _gate_result(tmp_path / "a", on, *STRICT).block_reason == "awaiting_owner_approval"
    off = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=False)
    res = _gate_result(tmp_path / "b", off, *STRICT)
    assert res.allowed is False and res.block_reason == "awaiting_combined_governance_approval"


def test_relaxed_assertions_still_block_even_when_enabled(tmp_path: Path) -> None:
    gate = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=True, auto_approve_owner_gate=True)
    # the exact setup where the stricter change is allowed...
    assert _gate_result(tmp_path / "c0", gate, *STRICT, review=True, record_review=True).allowed is True
    # ...must still block when assertions are relaxed
    res = _gate_result(tmp_path / "c", gate, *RELAXED, review=True, record_review=True)
    assert res.allowed is False
    assert res.block_reason not in ("awaiting_owner_approval", "missing_verified_review")


def test_staged_rollout_off_still_blocks_with_both_flags_and_verified_review(tmp_path: Path) -> None:
    gate = MergeGate(autonomous_merge_enabled=False, auto_approve_combined_governance=True, auto_approve_owner_gate=True)
    res = _gate_result(tmp_path / "s", gate, *STRICT, review=True, record_review=True)
    assert res.allowed is False and res.block_reason == "awaiting_owner_approval"


def test_missing_or_failed_ci_blocks_even_with_verified_review(tmp_path: Path) -> None:
    gate = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=True, auto_approve_owner_gate=True)
    store = _make_store(tmp_path)
    _, task, contract = _seed_project_and_task(
        store, tmp_path, risk_class="business_logic", require_codex_review=0,
        allowed_globs=["backend/nightshift/**", "backend/tests/**"],
    )
    head = "sha2222"
    store.record_evidence(
        task_id=task["id"], contract_sha256=contract["contract_sha256"], commit_sha=head, kind="review", source="review:codex",
        metadata={"reviewer_engine": "codex", "reviewer_provider": "openai", "reviewer_tier": "standard", "verdict": "APPROVE", "p1_count": 0},
        verified=True,
    )
    res = gate.authorize_merge(
        task=task, contract=contract, head_sha=head, expected_base_sha="b", current_base_sha="b",
        diff_entries=[DiffPathEntry(status="M", path="backend/nightshift/foo.py")], diff_content="",
        evidence_records=store.list_evidence_records(task["id"], commit_sha=head),
        required_ci_jobs=[], require_review_evidence=True,
        reviewer_provider="openai", reviewer_engine="codex", reviewer_tier="standard",
    )
    assert res.allowed is False and res.block_reason == "missing_verified_evidence"


def test_owner_gate_needs_verified_review_evidence_to_auto_clear(tmp_path: Path) -> None:
    gate = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=True, auto_approve_owner_gate=True)
    # no review evidence required/present -> still waits for the owner
    assert _gate_result(tmp_path / "d", gate, *STRICT, review=False).block_reason == "awaiting_owner_approval"
    # review evidence required but none recorded -> blocked on the missing review, never merged
    res = _gate_result(tmp_path / "e", gate, *STRICT, review=True)
    assert res.allowed is False and res.block_reason == "missing_verified_review"
    # relaxed assertions block regardless
    assert _gate_result(tmp_path / "f", gate, *RELAXED, review=True).allowed is False


def test_verified_independent_review_clears_the_owner_gate(tmp_path: Path) -> None:
    gate = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=True, auto_approve_owner_gate=True)
    res = _gate_result(tmp_path / "g", gate, *STRICT, review=True, record_review=True)
    assert res.allowed is True, res
    off = MergeGate(autonomous_merge_enabled=True, auto_approve_combined_governance=True, auto_approve_owner_gate=False)
    assert _gate_result(tmp_path / "h", off, *STRICT, review=True, record_review=True).block_reason == "awaiting_owner_approval"
