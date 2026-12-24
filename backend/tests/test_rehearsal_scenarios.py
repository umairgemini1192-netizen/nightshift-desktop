"""Single rehearsal suite covering all four scripted failure scenarios end-to-end."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import MergeGate
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store

APPROVE_REVIEW_JSON = json.dumps(
    {
        "verdict": "APPROVE",
        "findings": [],
        "summary": "Looks good.",
    }
)


@pytest.fixture(autouse=True)
def isolate_host_preflight() -> Iterator[None]:
    """Use fake tool resolution and disk space checks for deterministic rehearsal runs."""
    with patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage",
        return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3),
    ):
        yield


def _build_engine(
    tmp_path: Path,
    store: Store,
    vcs: FakeGitGh,
    runners: dict[str, FakeRunner],
    *,
    max_cooldown_waits: int = 0,
) -> tuple[EngineStateMachine, ProjectConfig]:
    events = EventBus(store)
    quota = QuotaLedger(store)
    output_dir = tmp_path / "dist"
    output_dir.mkdir(parents=True, exist_ok=True)
    local_path = tmp_path / "repo"
    local_path.mkdir(parents=True, exist_ok=True)

    vcs.branch_protection["main"] = True
    logins = LoginHealthChecker(
        store=store,
        quota_ledger=quota,
        command_runner=lambda cmd, to: (0, "Logged in to github.com\nOK", "", False),
    )
    project = ProjectConfig(
        id="proj_rehearsal",
        name="Rehearsal App",
        repo="owner/rehearsal-app",
        local_path=local_path,
        output_dir=output_dir,
    )
    engine = EngineStateMachine(
        store=store,
        event_bus=events,
        quota_ledger=quota,
        vcs=vcs,
        runners=runners,
        login_checker=logins,
        merge_gate=MergeGate(autonomous_merge_enabled=True),
    )
    engine._max_cooldown_waits = max_cooldown_waits
    return engine, project


@pytest.mark.asyncio
async def test_rehearsal_ci_stuck_pending_parks_with_exact_reason_and_next_step(tmp_path: Path) -> None:
    with Store(tmp_path / "rehearsal_ci_pending.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runners = {
            "agy": FakeRunner.ci_stuck_pending("agy", vcs=vcs, branch="feat/p1", pr_number=101),
            "claude": FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_REVIEW_JSON, stderr="")]),
        }
        engine, project = _build_engine(tmp_path, store, vcs, runners)
        phases = [
            PhaseDefinition(
                id="p1",
                title="CI Stuck Pending",
                branch="feat/p1",
                prompt="Implement feature",
            )
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            results = await engine.execute_plan(project, phases, plan_id="plan_ci_pending")

        assert len(results) == 1
        assert results[0]["status"] == "PARKED"
        parked = store.list_parked(project_id="proj_rehearsal")
        assert len(parked) == 1
        assert parked[0]["reason"].startswith("CI fixes stopped making progress:")
        assert parked[0]["next_step"] == "Read the saved lesson and the failing tests; the test or the plan may need a change"


@pytest.mark.asyncio
async def test_rehearsal_branch_behind_main_parks_with_exact_reason_and_next_step(tmp_path: Path) -> None:
    with Store(tmp_path / "rehearsal_behind_main.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        runners = {
            "agy": FakeRunner.branch_behind_main(
                "agy",
                vcs=vcs,
                branch="feat/p1",
                pr_number=101,
                new_main_sha="bbbbbbb_main_moved",
            ),
            "claude": FakeRunner("claude", [RunnerResult(rc=0, stdout=APPROVE_REVIEW_JSON, stderr="")]),
        }
        engine, project = _build_engine(tmp_path, store, vcs, runners)
        phases = [
            PhaseDefinition(
                id="p1",
                title="Branch Behind Main",
                branch="feat/p1",
                prompt="Implement feature",
                auto_merge=True,
            )
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            results = await engine.execute_plan(project, phases, plan_id="plan_behind_main")

        assert len(results) == 1
        assert results[0]["status"] == "PARKED"
        parked = store.list_parked(project_id="proj_rehearsal")
        assert len(parked) == 1
        assert (
            parked[0]["reason"]
            == "CI evidence rejected (base_branch_drifted): Base branch moved from sha_mai to bbbbbbb."
        )
        assert parked[0]["next_step"] == "Re-run real CI checks on the exact head SHA with required artifacts"


@pytest.mark.asyncio
async def test_rehearsal_silent_reviewer_parks_with_exact_reason_and_next_step(tmp_path: Path) -> None:
    with Store(tmp_path / "rehearsal_silent_reviewer.db") as store:
        store.migrate()
        vcs = FakeGitGh()

        def _open_pr(_p: str, _wd: Path, _m: str | None, _eff: str) -> None:
            if vcs.find_open_pr("", "feat/p1") is None:
                vcs.add_pr("feat/p1", number=101)

        runners = {
            "codex": FakeRunner("codex", on_call=_open_pr),
            "claude": FakeRunner.no_op("claude"),
            "agy": FakeRunner.no_op("agy"),
            "gemini": FakeRunner.no_op("gemini"),
        }
        engine, project = _build_engine(tmp_path, store, vcs, runners)
        phases = [
            PhaseDefinition(
                id="p1",
                title="Silent Reviewer",
                branch="feat/p1",
                prompt="Implement feature",
                auto_merge=True,
            )
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            results = await engine.execute_plan(project, phases, plan_id="plan_silent_reviewer")

        assert len(results) == 1
        assert results[0]["status"] == "PARKED"
        parked = store.list_parked(project_id="proj_rehearsal")
        assert len(parked) == 1
        assert parked[0]["reason"] == (
            "Independent review output invalid: Reviewer output is not valid JSON matching the required review schema."
        )
        assert parked[0]["next_step"] == "Fix remaining CI or review failure"


@pytest.mark.asyncio
async def test_rehearsal_quota_exhausted_parks_with_exact_reason_and_next_step(tmp_path: Path) -> None:
    with Store(tmp_path / "rehearsal_quota.db") as store:
        store.migrate()
        vcs = FakeGitGh()
        far_dt = datetime.now(timezone.utc) + timedelta(hours=8)
        far_reset = far_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        quota_runner = FakeRunner.quota_error("agy", reset_at=far_reset)
        runners = {"agy": quota_runner}
        engine, project = _build_engine(tmp_path, store, vcs, runners, max_cooldown_waits=0)
        quota_runner._on_call = lambda _p, _wd, model, _eff: engine.quota.record_quota_error(
            "agy", model or "", "Rate limit exceeded", cooldown_seconds=8 * 3600
        )
        phases = [
            PhaseDefinition(
                id="p1",
                title="Quota Exhausted",
                branch="feat/p1",
                prompt="Implement feature",
            )
        ]

        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            results = await engine.execute_plan(project, phases, plan_id="plan_quota")

        assert len(results) == 1
        assert results[0]["status"] == "PARKED"
        parked = store.list_parked(project_id="proj_rehearsal")
        assert len(parked) == 1
        assert parked[0]["reason"] == (
            "No eligible engine available: No eligible engine for coder/business_logic "
            "(agy-gemini-4-hydrogen: excluded for this step; agy-gemini-4-neon: excluded for this step; "
            "claude: not in allowed ladder; codex: not in allowed ladder; deepseek: not in allowed ladder)"
        )
        assert parked[0]["next_step"] == "Check budget caps, free-only mode, or the engine ladder, then resume"
