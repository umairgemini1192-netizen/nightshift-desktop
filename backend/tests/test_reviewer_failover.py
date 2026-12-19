"""Tests for automatic reviewer and review-fixer failover (s7-reviewer-failover)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.ci_recovery import FailureClass
from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.ui_evidence import SCREEN_APPROVAL_SETTING
from nightshift.engine.vcs import FakeGitGh
from nightshift.engine.verify import RiskAssessment
from nightshift.events import Event, EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store

WF = "27e0acb6-961f-43bf-94a5-e068902a9ec2"
UI_JOB = "5690695e-1225-42cc-84ff-80dcedf86055"
UI_LINK = f"https://app.circleci.com/workflow/{WF}/job/{UI_JOB}"
PNG = b"\x89PNG\r\n\x1a\nfake"

APPROVE_LOOK = json.dumps({
    "verdict": "APPROVE",
    "interactions": "Tiles update live without a tap",
    "accessibility": "Large font and compact fit, 48dp targets",
    "exceptions": "None",
    "problems": [],
})


@pytest.fixture(autouse=True)
def _private_evidence_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import nightshift.engine.ui_evidence as ui_evidence

    monkeypatch.setattr(ui_evidence, "EVIDENCE_ROOT", tmp_path / "evidence")


def _row(name: str, bucket: str, link: str = "") -> dict[str, str]:
    state = {"fail": "FAILURE", "pass": "SUCCESS", "pending": "PENDING"}[bucket]
    return {"name": name, "bucket": bucket, "state": state, "link": link}


def _shots(screen: str) -> list[CiArtifact]:
    return [
        CiArtifact(path=f"screenshots/{screen}-{s}.png", url=f"https://art.example/{screen}-{s}.png")
        for s in ("standard", "large_font", "compact")
    ]


class _FakeEvidenceOps:
    def __init__(self, checks: list[list[dict[str, str]]], body: str = "") -> None:
        self.checks = list(checks)
        self.body = body
        self.published: list[tuple[str, list[str]]] = []
        self.reruns: list[list[str]] = []

    def list_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, str]]:
        return self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]

    def get_pr_body(self, repo: str, pr_number: int) -> str:
        return self.body

    def update_pr_body(self, repo: str, pr_number: int, body: str) -> tuple[bool, str]:
        self.body = body
        return True, ""

    def download(self, url: str) -> bytes:
        return PNG

    def publish(self, local_repo: Path, folder: str, files: dict[str, bytes]) -> tuple[bool, str]:
        self.published.append((folder, sorted(files)))
        return True, "published"

    def rerun_jobs(self, links: list[str]) -> tuple[bool, str]:
        self.reruns.append(list(links))
        return True, "rerun"


class _RaisingRunner(FakeRunner):
    """FakeRunner that raises an exception when invoked."""

    def __init__(self, name: str, exc: Exception) -> None:
        super().__init__(name, [])
        self._exc = exc

    async def run(self, prompt: str, workdir: Path, **kwargs: Any) -> RunnerResult:
        self.calls.append((prompt, str(workdir)))
        raise self._exc


def _setup_look(
    tmp_path: Path,
    store: Store,
    runners: dict[str, Any],
    *,
    head: str = "b" * 40,
) -> tuple[FakeGitGh, CiPipelineManager, Path, list[Event]]:
    store.migrate()
    store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
    ops = _FakeEvidenceOps([
        [_row("android-build", "pass"), _row("android-ui-contract", "fail", UI_LINK)],
        [_row("android-build", "pass"), _row("android-ui-contract", "pending", "new")],
    ])
    vcs = FakeGitGh()
    vcs.add_pr("feat/w", number=130, head_sha=head)
    vcs.changed_files["feat/w"] = ["app/src/main/java/com/drivelift/app/feature/cockpit/ui/CockpitMasterWidget.kt"]
    vcs.commit_ci_checks[head] = [
        CiJobCheck(
            name="android-build",
            status="success",
            commit_sha=head,
            build_id="316",
            duration_seconds=700.0,
            artifacts=_shots("cockpit-master-widget"),
        )
    ]
    wt = tmp_path / "wt"
    wt.mkdir()
    vcs.prepare_worktree(tmp_path, wt, "feat/w")
    events = EventBus(store)
    captured: list[Event] = []
    events.subscribe("*", captured.append)
    sched = Scheduler(store, QuotaLedger(store))
    mgr = CiPipelineManager(vcs, store, sched, runners, event_bus=events, evidence_ops=ops)
    return vcs, mgr, wt, captured


async def _run_recover(
    mgr: CiPipelineManager,
    tmp_path: Path,
    wt: Path,
    *,
    active_engine: str = "agy",
    contributing_providers: set[str] | None = None,
    head: str = "b" * 40,
):
    return await mgr.recover_evidence(
        repo="o/drivelift",
        local_repo=tmp_path,
        worktree_dir=wt,
        pr_number=130,
        phase_id="p18",
        phase_title="Widget KPIs",
        branch="feat/w",
        head=head,
        task_id=None,
        failure=FailureClass(kind="evidence_only", evidence=[]),
        active_engine=active_engine,
        contributing_providers=contributing_providers or set(),
        risk_class="low",
    )


def _setup_review_env(
    tmp_path: Path,
    store: Store,
    runners: dict[str, Any],
    *,
    head: str = "a" * 40,
    free_only: bool = True,
) -> tuple[FakeGitGh, CiPipelineManager, Path, list[Event], dict[str, Any]]:
    store.migrate()
    store.set_setting("pipeline.freeOnlyMode", "true" if free_only else "false")
    store.create_project("proj1", "Test", "o/r", str(tmp_path))
    store.create_plan("plan1", "proj1", "Test")
    store.upsert_phase("p1", "plan1", "Phase 1", "feat/p1")
    _, contract = store.create_task_with_contract(
        task_id="t-failover",
        phase_id="p1",
        plan_id="plan1",
        title="Test failover",
        branch="feat/p1",
        risk_class="business_logic",
        allowed_globs=["src/**"],
        acceptance_criteria=[{"id": "ac-1", "description": "Works"}],
    )

    vcs = FakeGitGh()
    vcs.add_pr("feat/p1", number=42, head_sha=head)
    wt = tmp_path / "wt_rev"
    wt.mkdir()
    (wt / "src").mkdir()
    (wt / "src" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    vcs.prepare_worktree(tmp_path, wt, "feat/p1")
    vcs.changed_files["feat/p1"] = ["src/app.py"]

    events = EventBus(store)
    captured: list[Event] = []
    events.subscribe("*", captured.append)
    sched = Scheduler(store, QuotaLedger(store))
    mgr = CiPipelineManager(vcs, store, sched, runners, event_bus=events)
    return vcs, mgr, wt, captured, contract


# ---------------------------------------------------------------------------
# Look-reviewer failover tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_look_reviewer_first_no_verdict_second_approves_and_emits_switch_event(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("agy")
        codex_bad = FakeRunner("codex", [RunnerResult(rc=0, stdout="I could not open the image", stderr="")])
        claude_ok = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_LOOK, stderr="")])
        _vcs, mgr, wt, captured = _setup_look(
            tmp_path, store, {"agy": coder, "codex": codex_bad, "claude": claude_ok}
        )

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="agy")

        assert outcome.kind == "retry"
        assert len(codex_bad.calls) == 1
        assert len(claude_ok.calls) == 1
        assert coder.calls == []
        switches = [e for e in captured if e.kind == "ci.evidence" and "switching to" in e.plain_text.lower()]
        assert len(switches) == 1
        assert "codex" in switches[0].plain_text and "claude" in switches[0].plain_text


@pytest.mark.asyncio
async def test_look_reviewer_all_engines_no_verdict_returns_existing_error(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("agy")
        codex_bad = FakeRunner("codex", [RunnerResult(rc=0, stdout="no json here", stderr="")])
        claude_bad = FakeRunner("claude", [RunnerResult(rc=0, stdout="still no json", stderr="")])
        _vcs, mgr, wt, _captured = _setup_look(
            tmp_path, store, {"agy": coder, "codex": codex_bad, "claude": claude_bad}
        )

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="agy")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        assert "The reviewer did not return a verdict." in outcome.detail
        assert coder.calls == []  # implementer provider never chosen


@pytest.mark.asyncio
async def test_look_reviewer_failed_provider_never_retried_across_same_provider_engines(tmp_path: Path) -> None:
    """When gemini fails, agy (same google provider) must not be tried."""
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("codex")
        gemini_bad = FakeRunner("gemini", [RunnerResult(rc=0, stdout="unusable", stderr="")])
        agy_unused = FakeRunner("agy", [RunnerResult(rc=0, stdout=APPROVE_LOOK, stderr="")])
        _vcs, mgr, wt, _captured = _setup_look(
            tmp_path, store, {"codex": coder, "gemini": gemini_bad, "agy": agy_unused}
        )
        # Only codex (coder), gemini (google), agy (google) exist; disable claude so google is the only other provider.
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", enabled=0)

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        assert len(gemini_bad.calls) == 1
        assert agy_unused.calls == []  # same google provider never retried
        assert coder.calls == []  # implementer provider never chosen


@pytest.mark.asyncio
async def test_look_reviewer_gemini_via_agy_used_as_independent_fallback_for_codex_coder(tmp_path: Path) -> None:
    """When coder is codex and claude fails, Gemini via agy is independent and approves."""
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("codex")
        # Give claude a higher priority (0) and standard tier so it is tried first, then fails over to agy.
        claude_bad = FakeRunner("claude", [RunnerResult(rc=1, stdout="", stderr="rate limited")])
        agy_ok = FakeRunner("agy", [RunnerResult(rc=0, stdout=APPROVE_LOOK, stderr="")])
        _vcs, mgr, wt, captured = _setup_look(
            tmp_path, store, {"codex": coder, "claude": claude_bad, "agy": agy_ok}
        )
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", cost_tier="standard", enabled=1)
        store.set_priority_list([{"engine": "claude"}, {"engine": "agy"}, {"engine": "codex"}])

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "retry"
        assert len(claude_bad.calls) == 1
        assert len(agy_ok.calls) == 1
        assert coder.calls == []
        switches = [e for e in captured if e.kind == "ci.evidence" and "switching to agy" in e.plain_text.lower()]
        assert len(switches) == 1


@pytest.mark.asyncio
async def test_look_reviewer_runner_exception_triggers_switch(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("agy")
        codex_crash = _RaisingRunner("codex", RuntimeError("subprocess crashed"))
        claude_ok = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_LOOK, stderr="")])
        _vcs, mgr, wt, captured = _setup_look(
            tmp_path, store, {"agy": coder, "codex": codex_crash, "claude": claude_ok}
        )

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="agy")

        assert outcome.kind == "retry"
        assert len(codex_crash.calls) == 1
        assert len(claude_ok.calls) == 1
        assert any("codex" in e.plain_text and "claude" in e.plain_text for e in captured if e.kind == "ci.evidence")


@pytest.mark.asyncio
async def test_look_reviewer_supports_more_than_three_providers_and_enforces_budget(tmp_path: Path) -> None:
    """Owner decision: no cap of 3 engines; tries 4th provider if available, while respecting run budget."""
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("agy")
        qwen_bad = FakeRunner("qwen", [RunnerResult(rc=0, stdout="bad", stderr="")])
        glm_bad = FakeRunner("zai-glm-flash", [RunnerResult(rc=0, stdout="bad", stderr="")])
        codex_bad = FakeRunner("codex", [RunnerResult(rc=0, stdout="bad", stderr="")])
        claude_ok = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_LOOK, stderr="")])
        _vcs, mgr, wt, _captured = _setup_look(
            tmp_path,
            store,
            {"agy": coder, "qwen": qwen_bad, "zai-glm-flash": glm_bad, "codex": codex_bad, "claude": claude_ok},
        )
        # Mark qwen and zai-glm-flash graduated for reviewer/low so router allows all 4 independent providers.
        store.upsert_engine(
            engine_id="zai-glm-flash", runner="zai-glm-flash", model="glm-4-flash", cost_tier="economy", enabled=1
        )
        for eng_id in ("qwen", "zai-glm-flash"):
            eng_model = str((store.get_engine(eng_id) or {}).get("model") or "")
            store.upsert_model_score(
                engine_id=eng_id, model=eng_model, role="reviewer", risk_class="low",
                sample_tasks=10, accepted_tasks=10, total_attempts=10, regression_count=0,
                avg_retries=0.0, avg_turnaround_min=1.0, total_cost_usd_est=0.0,
                cost_per_accepted_usd_est=0.0, benchmark_graduated=True,
            )

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="agy")

        assert outcome.kind == "retry"
        assert len(qwen_bad.calls) == 1
        assert len(glm_bad.calls) == 1
        assert len(codex_bad.calls) == 1
        assert len(claude_ok.calls) == 1
        assert mgr.scheduler.total_invocations_count == 4  # all 4 independent providers tried


@pytest.mark.asyncio
async def test_look_reviewer_stops_when_run_budget_exhausted_mid_failover(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("agy")
        codex_bad = FakeRunner("codex", [RunnerResult(rc=0, stdout="bad", stderr="")])
        claude_ok = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_LOOK, stderr="")])
        _vcs, mgr, wt, _captured = _setup_look(
            tmp_path, store, {"agy": coder, "codex": codex_bad, "claude": claude_ok}
        )
        mgr.scheduler.max_run_invocations = 1

        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="agy")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        assert "maximum AI calls" in outcome.detail
        assert len(codex_bad.calls) == 1
        assert claude_ok.calls == []


# ---------------------------------------------------------------------------
# Main code review & review-fix failover tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_main_review_fails_over_across_multiple_providers(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        approve_review = json.dumps({"verdict": "APPROVE", "findings": []})
        coder = FakeRunner.success("codex")
        claude_crash = _RaisingRunner("claude", RuntimeError("claude down"))
        agy_ok = FakeRunner("agy", [RunnerResult(rc=0, stdout=approve_review, stderr="")])
        vcs, mgr, wt, captured, contract = _setup_review_env(
            tmp_path, store, {"codex": coder, "claude": claude_crash, "agy": agy_ok}
        )
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", cost_tier="standard", enabled=1)
        store.set_priority_list([{"engine": "claude"}, {"engine": "agy"}, {"engine": "codex"}])
        vcs.ci_results[42] = [True]

        res = await mgr.watch_and_heal(
            repo="o/r", local_repo=tmp_path, worktree_dir=wt, phase_id="p1",
            phase_title="Phase 1", branch="feat/p1", pr_number=42, initial_engine="codex",
            risk=RiskAssessment(level="low"), task_contract=contract,
            require_independent_reviewer=True,
        )

        assert res.passed is True
        assert res.reviewer_engine == "agy"
        assert len(claude_crash.calls) == 2
        assert len(agy_ok.calls) == 1
        assert any(e.kind == "ci.review" and "switching to agy" in e.plain_text.lower() for e in captured)


@pytest.mark.asyncio
async def test_review_fix_fails_over_to_next_engine_on_failure(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        p1_review = json.dumps({
            "verdict": "CHANGES",
            "findings": [{
                "priority": "P1",
                "file": "src/app.py",
                "line": 1,
                "kind": "defect",
                "message": "Fix hello()",
            }],
        })
        approve_review = json.dumps({"verdict": "APPROVE", "findings": []})
        # Initial coder is codex; claude reviews; first fixer (qwen, lowest cost) fails rc=1; fallback fixer (agy) succeeds!
        codex_runner = FakeRunner("codex", [RunnerResult(rc=1, stdout="", stderr="codex fixer failed")])
        qwen_runner = FakeRunner("qwen", [RunnerResult(rc=1, stdout="", stderr="qwen fixer failed")])
        agy_runner = FakeRunner("agy", [RunnerResult(rc=0, stdout="fixed", stderr="")])
        claude_reviewer = FakeRunner("claude", [
            RunnerResult(rc=0, stdout=p1_review, stderr=""),
            RunnerResult(rc=0, stdout=approve_review, stderr=""),
        ])
        vcs, mgr, wt, captured, contract = _setup_review_env(
            tmp_path,
            store,
            {"codex": codex_runner, "agy": agy_runner, "qwen": qwen_runner, "claude": claude_reviewer},
        )
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", cost_tier="standard", enabled=1)
        store.set_priority_list([{"engine": "claude"}, {"engine": "agy"}, {"engine": "qwen"}, {"engine": "codex"}])
        qwen_model = str((store.get_engine("qwen") or {}).get("model") or "")
        store.upsert_model_score(
            engine_id="qwen", model=qwen_model, role="review_fixer", risk_class="business_logic",
            sample_tasks=10, accepted_tasks=10, total_attempts=10, regression_count=0,
            avg_retries=0.0, avg_turnaround_min=1.0, total_cost_usd_est=0.0,
            cost_per_accepted_usd_est=0.0, benchmark_graduated=True,
        )
        vcs.ci_results[42] = [True, True]

        res = await mgr.watch_and_heal(
            repo="o/r", local_repo=tmp_path, worktree_dir=wt, phase_id="p1",
            phase_title="Phase 1", branch="feat/p1", pr_number=42, initial_engine="codex",
            risk=RiskAssessment(level="low"), task_contract=contract,
            require_independent_reviewer=True, max_retries=3,
        )

        assert res.passed is True
        assert len(qwen_runner.calls) == 1
        assert len(agy_runner.calls) == 1
        assert any(e.kind == "ci.review_fix" and "switching to agy" in e.plain_text.lower() for e in captured)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1, 2])
async def test_main_review_records_initial_and_retry_invocations_against_budget(
    tmp_path: Path, limit: int
) -> None:
    """Every review dispatch (initial, retry, failover) must check and record against the run budget."""
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("codex")
        claude_bad = FakeRunner(
            "claude",
            [
                RunnerResult(rc=0, stdout="not json", stderr=""),
                RunnerResult(rc=0, stdout="still not json", stderr=""),
            ],
        )
        agy_ok = FakeRunner("agy", [RunnerResult(rc=0, stdout=json.dumps({"verdict": "APPROVE", "findings": []}), stderr="")])
        vcs, mgr, wt, _captured, contract = _setup_review_env(
            tmp_path, store, {"codex": coder, "claude": claude_bad, "agy": agy_ok}
        )
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", cost_tier="standard", enabled=1)
        store.set_priority_list([{"engine": "claude"}, {"engine": "agy"}, {"engine": "codex"}])
        vcs.ci_results[42] = [True]
        mgr.scheduler.max_run_invocations = limit

        res = await mgr.watch_and_heal(
            repo="o/r", local_repo=tmp_path, worktree_dir=wt, phase_id="p1",
            phase_title="Phase 1", branch="feat/p1", pr_number=42, initial_engine="codex",
            risk=RiskAssessment(level="low"), task_contract=contract,
            require_independent_reviewer=True,
        )

        assert res.passed is False
        assert mgr.scheduler.total_invocations_count == limit
        assert len(claude_bad.calls) == limit
        assert agy_ok.calls == []
        if limit == 0:
            assert res.block_reason == "budget_exhausted"
        else:
            assert res.block_reason == "invalid_review_output"


@pytest.mark.asyncio
async def test_legacy_review_fails_over_on_missing_verdict(tmp_path: Path) -> None:
    """Legacy non-contract review must fail over when a reviewer exits 0 without a verdict."""
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("codex")
        claude_no_verdict = FakeRunner("claude", [RunnerResult(rc=0, stdout="I could not open the diff", stderr="")])
        agy_ok = FakeRunner("agy", [RunnerResult(rc=0, stdout="- [P2] Minor nit", stderr="")])
        vcs, mgr, wt, captured, _contract = _setup_review_env(
            tmp_path, store, {"codex": coder, "claude": claude_no_verdict, "agy": agy_ok}
        )
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", cost_tier="standard", enabled=1)
        store.set_priority_list([{"engine": "claude"}, {"engine": "agy"}, {"engine": "codex"}])
        vcs.ci_results[42] = [True]

        res = await mgr.watch_and_heal(
            repo="o/r", local_repo=tmp_path, worktree_dir=wt, phase_id="p1",
            phase_title="Phase 1", branch="feat/p1", pr_number=42, initial_engine="codex",
            risk=RiskAssessment(level="low"), task_contract=None,
        )

        assert res.passed is True
        assert res.reviewer_engine == "agy"
        assert len(claude_no_verdict.calls) == 1
        assert len(agy_ok.calls) == 1
        assert any(e.kind == "ci.review" and "switching to agy" in e.plain_text.lower() for e in captured)


@pytest.mark.asyncio
async def test_legacy_review_fails_over_on_exception_and_fails_closed_when_all_missing(tmp_path: Path) -> None:
    """Legacy non-contract review must catch exceptions to fail over and fail closed if all lack a verdict."""
    with Store(tmp_path / "db.sqlite") as store:
        coder = FakeRunner.success("codex")
        claude_crash = _RaisingRunner("claude", RuntimeError("claude crashed"))
        agy_no_verdict = FakeRunner("agy", [RunnerResult(rc=0, stdout="", stderr="")])
        vcs, mgr, wt, captured, _contract = _setup_review_env(
            tmp_path, store, {"codex": coder, "claude": claude_crash, "agy": agy_no_verdict}
        )
        store.upsert_engine(engine_id="claude", runner="claude", model="sonnet", cost_tier="standard", enabled=1)
        store.set_priority_list([{"engine": "claude"}, {"engine": "agy"}, {"engine": "codex"}])
        vcs.ci_results[42] = [True]

        res = await mgr.watch_and_heal(
            repo="o/r", local_repo=tmp_path, worktree_dir=wt, phase_id="p1",
            phase_title="Phase 1", branch="feat/p1", pr_number=42, initial_engine="codex",
            risk=RiskAssessment(level="low"), task_contract=None,
        )

        assert res.passed is False
        assert res.block_reason == "invalid_review_output"
        assert len(claude_crash.calls) == 1
        assert len(agy_no_verdict.calls) == 1
        assert any(e.kind == "ci.review" and "switching to agy" in e.plain_text.lower() for e in captured)
