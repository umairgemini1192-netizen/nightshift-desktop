"""Unit tests for look-reviewer and review-fix failover across independent engines."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.ci_recovery import FailingCheck, FailureClass
from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.ui_evidence import SCREEN_APPROVAL_SETTING
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import Event, EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store

PNG = b"\x89PNG\r\n\x1a\nfake"
HEAD = "a" * 40
UI_LINK = "https://app.circleci.com/workflow/27e0acb6-961f-43bf-94a5-e068902a9ec2/job/5690695e-1225-42cc-84ff-80dcedf86055"
APPROVE_JSON = json.dumps(
    {
        "verdict": "APPROVE",
        "interactions": "User can tap Save and Cancel.",
        "accessibility": "Large font and compact width fit cleanly with 48dp targets.",
        "exceptions": "None",
        "problems": [],
    }
)


@pytest.fixture(autouse=True)
def private_evidence_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import nightshift.engine.ui_evidence as ui_evidence

    monkeypatch.setattr(ui_evidence, "EVIDENCE_ROOT", tmp_path / "evidence")


class _FakeEvidenceOps:
    def __init__(self) -> None:
        self.updated_body: str | None = None
        self.reruns: list[list[str]] = []

    def download(self, url: str) -> bytes:
        return PNG

    def publish(self, local_repo: Path, folder: str, files: dict[str, bytes]) -> tuple[bool, str]:
        return True, "published"

    def get_pr_body(self, repo: str, pr_number: int) -> str:
        return "Initial PR body"

    def update_pr_body(self, repo: str, pr_number: int, body: str) -> tuple[bool, str]:
        self.updated_body = body
        return True, "ok"

    def rerun_jobs(self, links: list[str]) -> tuple[bool, str]:
        self.reruns.append(list(links))
        return True, "ok"

    def list_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, str]]:
        return [{"name": "android-ui-contract", "bucket": "pending", "state": "PENDING", "link": UI_LINK}]


class _RaisingRunner(FakeRunner):
    def __init__(self, name: str, exc: Exception) -> None:
        super().__init__(name=name)
        self._exc = exc

    async def run(
        self,
        prompt: str,
        workdir: Path,
        *,
        model: str | None = None,
        effort: str = "medium",
        timeout_seconds: int = 3600,
    ) -> RunnerResult:
        self.calls.append({"prompt": prompt, "workdir": str(workdir), "model": model, "effort": effort})
        raise self._exc


def _make_manager(
    tmp_path: Path,
    store: Store,
    runners: dict[str, FakeRunner],
    *,
    max_run_invocations: int = 60,
    events: EventBus | None = None,
) -> tuple[CiPipelineManager, FakeGitGh, Path]:
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    vcs = FakeGitGh()
    vcs.add_pr("feat/p1", number=101, head_sha=HEAD)
    vcs.prepare_worktree(tmp_path, wt, "feat/p1")
    vcs.changed_files["feat/p1"] = ["app/src/main/java/a/ui/CockpitMasterWidget.kt"]
    vcs.commit_ci_checks[HEAD] = [
        CiJobCheck(
            name="android-build",
            status="success",
            commit_sha=HEAD,
            build_id="100",
            duration_seconds=30.0,
            artifacts=[
                CiArtifact(path=f"screenshots/cockpit-master-widget-{s}.png", url=f"https://art/{s}.png")
                for s in ("standard", "large_font", "compact")
            ],
        ),
        CiJobCheck(
            name="android-ui-contract",
            status="failure",
            commit_sha=HEAD,
            build_id="101",
            duration_seconds=10.0,
            details_url=UI_LINK,
        ),
    ]
    scheduler = Scheduler(store, QuotaLedger(store), max_run_invocations=max_run_invocations, runners=runners)
    if scheduler.router is not None:
        scheduler.router.is_engine_installed = lambda _runner: True  # type: ignore[method-assign]
    mgr = CiPipelineManager(
        vcs=vcs,
        store=store,
        scheduler=scheduler,
        runners=runners,
        event_bus=events or EventBus(store),
        evidence_ops=_FakeEvidenceOps(),
    )
    return mgr, vcs, wt


async def _run_recover(
    mgr: CiPipelineManager,
    tmp_path: Path,
    wt: Path,
    *,
    active_engine: str = "codex",
    contributing_providers: set[str] | None = None,
) -> Any:
    return await mgr.recover_evidence(
        repo="o/r",
        local_repo=tmp_path,
        worktree_dir=wt,
        pr_number=101,
        phase_id="p1",
        phase_title="Cockpit widget",
        branch="feat/p1",
        head=HEAD,
        task_id=None,
        failure=FailureClass("evidence_only", evidence=[FailingCheck("android-ui-contract", "FAILURE", link=UI_LINK)]),
        active_engine=active_engine,
        contributing_providers=set(contributing_providers or set()),
        risk_class="business_logic",
    )


@pytest.mark.asyncio
async def test_look_reviewer_switches_when_first_gives_no_verdict_and_logs_event(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
        bus = EventBus(store)
        seen_events: list[Event] = []
        bus.subscribe("*", seen_events.append)

        claude_runner = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        agy_runner = FakeRunner.no_op("agy")
        runners = {
            "codex": FakeRunner.success("codex"),
            "claude": claude_runner,
            "agy": agy_runner,
        }
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners, events=bus)
        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "retry"
        assert len(agy_runner.calls) == 1
        assert len(claude_runner.calls) == 1
        assert mgr.scheduler.total_invocations_count == 2
        switch_events = [e for e in seen_events if "switching to" in e.plain_text]
        assert len(switch_events) == 1
        assert "Reviewer agy gave no verdict; switching to claude." == switch_events[0].plain_text


@pytest.mark.asyncio
async def test_look_reviewer_all_engines_no_verdict_returns_existing_error(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")

        claude_runner = FakeRunner.no_op("claude")
        agy_runner = FakeRunner.no_op("agy")
        gemini_runner = FakeRunner.no_op("gemini")
        codex_runner = FakeRunner("codex", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        runners = {
            "codex": codex_runner,
            "claude": claude_runner,
            "agy": agy_runner,
            "gemini": gemini_runner,
        }
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners)
        mgr.scheduler.router.cred_store.set_secret("api_key_deepseek", "sk-test-deepseek")
        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        assert "The reviewer did not return a verdict." in outcome.detail
        # Implementer (codex) must NEVER be chosen as a fallback reviewer.
        assert codex_runner.calls == []


@pytest.mark.asyncio
async def test_look_reviewer_never_retries_failed_provider(tmp_path: Path) -> None:
    """When one Google engine (gemini) fails, another Google engine (agy) is not tried."""
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")

        gemini_runner = FakeRunner.no_op("gemini")
        agy_runner = FakeRunner("agy", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        claude_runner = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        runners = {
            "codex": FakeRunner.success("codex"),
            "gemini": gemini_runner,
            "agy": agy_runner,
            "claude": claude_runner,
        }
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners)
        # Disable claude first? No: force gemini to run first by excluding anthropic initially,
        # OR make claude fail first, then gemini fail, and verify agy is NOT called.
        # Here we make claude fail too so we can assert both gemini and agy aren't both called.
        claude_runner.set_responses([RunnerResult(rc=0, stdout="no json", stderr="")])
        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        # At most ONE of the two Google engines (gemini or agy) may be called.
        assert len(gemini_runner.calls) + len(agy_runner.calls) == 1


@pytest.mark.asyncio
async def test_look_reviewer_never_chooses_implementer_provider(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")

        codex_runner = FakeRunner("codex", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        # Only codex (the implementer) is available.
        mgr, _vcs, wt = _make_manager(tmp_path, store, {"codex": codex_runner})
        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        assert "No independent reviewer engine is available." in outcome.detail
        assert codex_runner.calls == []


@pytest.mark.asyncio
async def test_look_reviewer_switches_on_runner_exception_and_timeout_and_nonzero_exit(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
        # Graduate qwen so 4 distinct providers are eligible in free_only_mode.
        store.upsert_model_score(
            engine_id="qwen",
            model="qwen-2.5-coder-32b",
            role="reviewer",
            risk_class="business_logic",
            sample_tasks=10,
            accepted_tasks=10,
            total_attempts=10,
            regression_count=0,
            avg_retries=1.0,
            avg_turnaround_min=1.0,
            total_cost_usd_est=0.0,
            cost_per_accepted_usd_est=0.0,
            benchmark_graduated=1,
        )

        # 4 independent providers when coder is codex (openai):
        # 1) claude (anthropic) raises
        # 2) agy (google) times out
        # 3) qwen (alibaba) exits rc=1
        # Wait: let's add a 4th independent provider (deepseek, graduated, free_only off) to prove >3 engines work!
        store.set_setting("pipeline.freeOnlyMode", "false")
        store.upsert_model_score(
            engine_id="deepseek",
            model="deepseek-chat",
            role="reviewer",
            risk_class="business_logic",
            sample_tasks=10,
            accepted_tasks=10,
            total_attempts=10,
            regression_count=0,
            avg_retries=1.0,
            avg_turnaround_min=1.0,
            total_cost_usd_est=0.01,
            cost_per_accepted_usd_est=0.001,
            benchmark_graduated=1,
        )

        agy_runner = _RaisingRunner("agy", RuntimeError("CLI crashed"))
        qwen_runner = FakeRunner.timeout("qwen", seconds=60)
        deepseek_runner = FakeRunner.crash("deepseek", rc=1, stderr="boom")
        claude_runner = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        runners = {
            "codex": FakeRunner.success("codex"),
            "claude": claude_runner,
            "agy": agy_runner,
            "qwen": qwen_runner,
            "deepseek": deepseek_runner,
        }
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners)
        mgr.scheduler.router.cred_store.set_secret("api_key_deepseek", "sk-test-deepseek")
        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "retry"
        assert len(claude_runner.calls) == 1
        assert len(agy_runner.calls) == 1
        assert len(qwen_runner.calls) == 1
        assert len(deepseek_runner.calls) == 1
        assert mgr.scheduler.total_invocations_count == 4


@pytest.mark.asyncio
async def test_look_reviewer_respects_run_budget_cap_across_failover(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")

        agy_runner = FakeRunner.no_op("agy")
        claude_runner = FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_JSON, stderr="")])
        runners = {
            "codex": FakeRunner.success("codex"),
            "claude": claude_runner,
            "agy": agy_runner,
        }
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners, max_run_invocations=1)
        outcome = await _run_recover(mgr, tmp_path, wt, active_engine="codex")

        assert outcome.kind == "park"
        assert outcome.block_reason == "look_review_failed"
        assert "maximum AI calls" in outcome.detail
        assert len(agy_runner.calls) == 1
        assert claude_runner.calls == []


@pytest.mark.asyncio
async def test_review_fix_failover_switches_to_agy_and_logs_event(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        bus = EventBus(store)
        seen_events: list[Event] = []
        bus.subscribe("*", seen_events.append)

        store.create_project("proj-1", "Test", "o/r", str(tmp_path))
        store.create_plan("plan-1", "proj-1", "Test plan", "goal")
        store.upsert_phase("p1", "plan-1", "Phase 1", "feat/p1", prompt="Fix it")
        store.upsert_phase_assignment("p1", override_engine="codex")
        codex_runner = FakeRunner.crash("codex", rc=1, stderr="codex failed")
        agy_runner = FakeRunner.success("agy", stdout="Fixed P1 issue")
        runners = {
            "codex": codex_runner,
            "agy": agy_runner,
        }
        mgr, vcs, wt = _make_manager(tmp_path, store, runners, events=bus)
        contributing_engines = ["codex"]
        contributing_providers = {"openai"}

        ok, final_engine, err, block = await mgr._run_review_fix_with_failover(
            phase_id="p1",
            branch="feat/p1",
            round_num=0,
            worktree_dir=wt,
            fix_review_prompt="Fix P1",
            active_engine="codex",
            task_id_val=None,
            risk_class="business_logic",
            allowed_runner_ids=set(runners.keys()),
            contributing_engines=contributing_engines,
            all_contributing_providers=contributing_providers,
            before_push=None,
            record_ledger=False,
        )

        assert ok is True
        assert err == ""
        assert block == ""
        assert final_engine == "agy"
        assert len(codex_runner.calls) == 1
        assert len(agy_runner.calls) == 1
        assert "google" in contributing_providers
        assert len(vcs.checkpoints) == 1
        switch_events = [e for e in seen_events if e.kind == "ci.review_fix"]
        assert len(switch_events) == 1
        assert "Review fixer codex unavailable or failed; switching to agy." == switch_events[0].plain_text


@pytest.mark.asyncio
async def test_review_fix_failover_respects_free_only_and_budget(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        # free_only_mode is ON by default; deepseek is paid API and must not be chosen even if graduated.
        store.upsert_model_score(
            engine_id="deepseek",
            model="deepseek-chat",
            role="review_fixer",
            risk_class="business_logic",
            sample_tasks=10,
            accepted_tasks=10,
            total_attempts=10,
            regression_count=0,
            avg_retries=1.0,
            avg_turnaround_min=1.0,
            total_cost_usd_est=0.01,
            cost_per_accepted_usd_est=0.001,
            benchmark_graduated=1,
        )
        codex_runner = _RaisingRunner("codex", RuntimeError("boom"))
        deepseek_runner = FakeRunner.success("deepseek")
        runners = {"codex": codex_runner, "deepseek": deepseek_runner}
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners)

        ok, _engine, err, block = await mgr._run_review_fix_with_failover(
            phase_id="p1",
            branch="feat/p1",
            round_num=0,
            worktree_dir=wt,
            fix_review_prompt="Fix P1",
            active_engine="codex",
            task_id_val=None,
            risk_class="business_logic",
            allowed_runner_ids=set(runners.keys()),
            contributing_engines=["codex"],
            all_contributing_providers={"openai"},
            before_push=None,
            record_ledger=False,
        )

        assert ok is False
        assert err == "No engine available for review fix."
        assert block == "no_fixer_available"
        assert deepseek_runner.calls == []


@pytest.mark.asyncio
async def test_review_fix_failover_respects_allowed_runner_ids(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        codex_runner = FakeRunner.crash("codex", rc=1, stderr="codex failed")
        agy_runner = FakeRunner.success("agy", stdout="Fixed P1 issue")
        runners = {
            "codex": codex_runner,
            "agy": agy_runner,
        }
        mgr, _vcs, wt = _make_manager(tmp_path, store, runners)

        ok, final_engine, err, block = await mgr._run_review_fix_with_failover(
            phase_id="p1",
            branch="feat/p1",
            round_num=0,
            worktree_dir=wt,
            fix_review_prompt="Fix P1",
            active_engine="codex",
            task_id_val=None,
            risk_class="business_logic",
            allowed_runner_ids={"codex"},
            contributing_engines=["codex"],
            all_contributing_providers={"openai"},
            before_push=None,
            record_ledger=False,
        )

        assert ok is False
        assert final_engine == "codex"
        assert err == "No engine available for review fix."
        assert block == "no_fixer_available"
        assert len(codex_runner.calls) == 1
        assert agy_runner.calls == []

