"""A reviewer that gives no usable review (quota error, junk output) hands over to another independent engine."""

from __future__ import annotations

from pathlib import Path

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.vcs import FakeGitGh
from nightshift.engine.verify import RiskAssessment
from nightshift.incidents import IncidentLog
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners.base import RunnerResult
from nightshift.runners.fake import FakeRunner
from nightshift.store import Store
from test_p8e_risk_review_release import _approve_json, _seed_task


async def _review(tmp_path: Path, runners: dict[str, FakeRunner], branch: str, number: int):
    store = Store(tmp_path / f"{branch.replace('/', '_')}.db")
    store.migrate()
    _, contract = _seed_task(store, task_id=f"t-{number}", branch=branch)
    vcs = FakeGitGh()
    vcs.add_pr(branch, number=number, head_sha=f"sha_{number}")
    wt = tmp_path / f"wt{number}"
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "main.ts").write_text("export const x = 1;\n", encoding="utf-8")
    vcs.worktrees[branch] = wt
    vcs.changed_files[branch] = ["src/main.ts"]
    ci_mgr = CiPipelineManager(vcs, store, Scheduler(store, QuotaLedger(store)), {"agy": FakeRunner.success("agy"), **runners})
    res = await ci_mgr.watch_and_heal(
        repo="owner/repo", local_repo=tmp_path, worktree_dir=wt, phase_id="p1", phase_title="P1", branch=branch,
        pr_number=number, initial_engine="agy", risk=RiskAssessment(level="low"), task_contract=contract,
        contributing_providers={"google"},
    )
    return store, res


@pytest.mark.asyncio
async def test_an_engine_out_of_quota_is_not_asked_twice_and_the_next_engine_reviews(tmp_path: Path) -> None:
    out_of_quota = FakeRunner(
        name="codex",
        responses=[RunnerResult(rc=1, stdout="", stderr="usage limit reached", quota_error=True)],
    )
    claude_ok = FakeRunner(name="claude", responses=[RunnerResult(rc=0, stdout=_approve_json(), stderr="")])
    store, res = await _review(tmp_path, {"codex": out_of_quota, "claude": claude_ok}, "feat/quota", 301)
    with store:
        assert len(out_of_quota.calls) == 1, "no wasted second call on an engine that is out of quota"
        assert len(claude_ok.calls) == 1
        assert res.passed is True and res.reviewer_engine == "claude"


@pytest.mark.asyncio
async def test_junk_from_every_independent_engine_still_parks_with_the_raw_text_kept(tmp_path: Path) -> None:
    codex_bad = FakeRunner(
        name="codex",
        responses=[RunnerResult(rc=0, stdout="not json", stderr=""), RunnerResult(rc=0, stdout="still not json", stderr="")],
    )
    claude_bad = FakeRunner(
        name="claude",
        responses=[RunnerResult(rc=0, stdout="Sorry, here is some prose instead", stderr="")],
    )
    store, res = await _review(tmp_path, {"codex": codex_bad, "claude": claude_bad}, "feat/junk", 302)
    with store:
        assert res.passed is False and res.block_reason == "invalid_review_output"
        assert len(codex_bad.calls) == 2 and len(claude_bad.calls) == 1, "nobody is asked again after failing"
        excerpts = " ".join(str(i.get("untrusted_excerpt") or "") for i in IncidentLog(store).list_incidents())
        assert "still not json" in excerpts or "not json" in excerpts, excerpts  # the first reviewer's junk
        assert "Sorry, here is some prose" in excerpts, excerpts  # and the last reviewer's


def test_the_kept_text_hides_secrets_and_keeps_stderr() -> None:
    from nightshift.engine.ci import review_output_excerpt

    leaked = (
        "token ghp_abcdefghijklmnop1234 mail me at umair@example.com "
        "see C:\\Users\\Someone\\secret.txt and sk-abcdefghijklmnopqrstuv"
    )
    text = review_output_excerpt(RunnerResult(rc=0, stdout="   ", stderr=leaked))
    for secret in ("ghp_abcdefghijklmnop1234", "umair@example.com", "Someone", "sk-abcdefghijklmnopqrstuv"):
        assert secret not in text, text
    assert "[hidden]" in text
    both = review_output_excerpt(RunnerResult(rc=0, stdout="partial reply", stderr="usage limit reached"))
    assert "partial reply" in both and "usage limit reached" in both


@pytest.mark.asyncio
async def test_an_engine_that_already_failed_is_never_asked_again(tmp_path: Path) -> None:
    codex_bad = FakeRunner(
        name="codex",
        responses=[RunnerResult(rc=0, stdout="junk one", stderr=""), RunnerResult(rc=0, stdout="junk two", stderr="")],
    )
    claude_bad = FakeRunner(name="claude", responses=[RunnerResult(rc=0, stdout="junk three", stderr="")])
    store, res = await _review(tmp_path, {"codex": codex_bad, "claude": claude_bad}, "feat/once", 303)
    with store:
        assert res.passed is False
        assert len(codex_bad.calls) == 2 and len(claude_bad.calls) == 1
