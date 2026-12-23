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


@pytest.mark.parametrize(
    "leak, secret",
    [
        ('{"api_key": "sk_live_ABCDEF123456"}', "sk_live_ABCDEF123456"),
        ("GITHUB_TOKEN=abc123XYZ789", "abc123XYZ789"),
        ("OPENAI_API_KEY=zzTOPSECRETzz", "zzTOPSECRETzz"),
        ("DB_PASSWORD: hunter2hunter2", "hunter2hunter2"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
        ("key AIzaSyA1234567890abcdefghij", "AIzaSyA1234567890abcdefghij"),
        ("opened C:/Users/Umair/project/file.py", "Umair"),
        ("opened C:\\\\Users\\\\Umair\\\\file.py", "Umair"),
        ("opened /home/umair/repo/file.py", "umair"),
        ('{"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"}', "eyJhbGciOiJIUzI1NiJ9"),
        ('{"Authorization": "Basic dXNlcjpwYXNzd29yZA=="}', "dXNlcjpwYXNzd29yZA"),
        ("sent header bearer eyJhbGciOiJIUzI1NiJ9abc", "eyJhbGciOiJIUzI1NiJ9abc"),
    ],
)
def test_more_secret_shapes_are_masked(leak: str, secret: str) -> None:
    from nightshift.engine.ci import review_output_excerpt

    assert secret not in review_output_excerpt(RunnerResult(rc=0, stdout=leak, stderr=""))


def test_a_secret_cannot_survive_by_straddling_the_cut() -> None:
    from nightshift.engine.ci import review_output_excerpt

    padding = "x" * 1990
    text = review_output_excerpt(RunnerResult(rc=0, stdout=padding + " GITHUB_TOKEN=ghp_abcdefghijklmnop1234 tail", stderr=""))
    assert "ghp_abcdefghijklmnop" not in text and len(text) <= 2000


def test_a_long_output_cannot_crowd_out_the_error_text() -> None:
    from nightshift.engine.ci import review_output_excerpt

    text = review_output_excerpt(RunnerResult(rc=1, stdout="y" * 5000, stderr="usage limit reached"))
    assert "usage limit reached" in text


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


@pytest.mark.parametrize(
    "plain",
    ["token limit exceeded", "the run is out of tokens", "invalid credentials", "usage limit reached, try again later", "Reviewer output is not valid JSON"],
)
def test_ordinary_diagnostics_are_not_blanked(plain: str) -> None:
    from nightshift.engine.ci import review_output_excerpt

    assert review_output_excerpt(RunnerResult(rc=1, stdout="", stderr=plain)) == plain


def test_a_secret_cannot_straddle_the_error_text_cut() -> None:
    from nightshift.engine.ci import review_output_excerpt

    stderr = "e" * 495 + " GITHUB_TOKEN=ghp_abcdefghijklmnop1234"
    assert "ghp_abcdefghijklmnop" not in review_output_excerpt(RunnerResult(rc=1, stdout="", stderr=stderr))


def test_masking_a_huge_output_is_fast() -> None:
    import time

    from nightshift.engine.ci import review_output_excerpt

    start = time.time()
    review_output_excerpt(RunnerResult(rc=0, stdout="token " * 200_000 + "a" * 100_000, stderr=""))
    assert time.time() - start < 3.0
