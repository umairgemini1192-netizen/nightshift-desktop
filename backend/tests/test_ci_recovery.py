"""Self-recovering CI: failure classification, no-progress stop, CircleCI logs and the evidence step."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nightshift.engine.ci import CiPipelineManager
from nightshift.engine.ci_recovery import (
    ProgressTracker,
    circleci_failed_log,
    classify_failures,
    failure_blocks,
    failure_signature,
)
from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.scheduler import Scheduler
from nightshift.engine.ui_evidence import (
    SCREEN_APPROVAL_SETTING,
    agent_pr_body,
    build_ui_review,
    keep_ui_review_block,
    parse_look_verdict,
    pick_screenshots,
    upsert_ui_review_block,
)
from nightshift.engine.vcs import FakeGitGh
from nightshift.engine.verify import RiskAssessment
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner, RunnerResult
from nightshift.store import Store

WF = "27e0acb6-961f-43bf-94a5-e068902a9ec2"
BUILD_JOB = "bbb92a2a-f4c7-4801-a431-c638021ea43d"
UI_JOB = "5690695e-1225-42cc-84ff-80dcedf86055"
BUILD_LINK = f"https://app.circleci.com/workflow/{WF}/job/{BUILD_JOB}"
UI_LINK = f"https://app.circleci.com/workflow/{WF}/job/{UI_JOB}"
PNG = b"\x89PNG\r\n\x1a\nfake"


@pytest.fixture(autouse=True)
def private_evidence_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import nightshift.engine.ui_evidence as ui_evidence

    monkeypatch.setattr(ui_evidence, "EVIDENCE_ROOT", tmp_path / "evidence")


def row(name: str, bucket: str, link: str = "") -> dict[str, str]:
    state = {"fail": "FAILURE", "pass": "SUCCESS", "pending": "PENDING"}[bucket]
    return {"name": name, "bucket": bucket, "state": state, "link": link}


# --- classification -------------------------------------------------------------------------


def test_only_the_ui_contract_failing_is_an_evidence_failure() -> None:
    result = classify_failures([row("ci/circleci: android-build", "pass"), row("ci/circleci: android-ui-contract", "fail", UI_LINK)])
    assert result.kind == "evidence_only"
    assert [c.name for c in result.evidence] == ["ci/circleci: android-ui-contract"]


def test_a_failing_build_is_a_code_failure_even_with_the_ui_contract_failing() -> None:
    result = classify_failures([row("ci/circleci: android-build", "fail", BUILD_LINK), row("ci/circleci: android-ui-contract", "fail", UI_LINK)])
    assert result.kind == "code"
    assert [c.name for c in result.code] == ["ci/circleci: android-build"]
    assert len(result.evidence) == 1


def test_pending_checks_are_not_classified_as_failures() -> None:
    assert classify_failures([row("build", "pending"), row("ui-contract", "fail")]).kind == "pending"
    assert classify_failures([row("build", "pass")]).kind == "none"


# --- signature and progress -----------------------------------------------------------------


def test_signature_ignores_times_hashes_and_counts_but_not_the_failing_test() -> None:
    a = "2026-12-05T21:01:02Z FooTest > bar FAILED\n  at Foo.kt:167 in 12m 45s build abc1234def"
    b = "2026-12-06T03:11:59Z FooTest > bar FAILED\n  at Foo.kt:170 in 9m 01s build 99ffee00aa"
    c = "2026-12-06T03:11:59Z FooTest > baz FAILED"
    assert failure_signature(["android-build"], a) == failure_signature(["android-build"], b)
    assert failure_signature(["android-build"], a) != failure_signature(["android-build"], c)
    # The UI contract check never changes the code fingerprint.
    assert failure_signature(["android-build", "android-ui-contract"], a) == failure_signature(["android-build"], a)


def test_progress_tracker_stalls_after_two_rounds_without_change() -> None:
    tracker = ProgressTracker(2)
    assert tracker.record("a") is False  # first failure
    assert tracker.record("a") is False  # one round, no change
    assert tracker.record("a") is True  # two rounds, no change
    tracker = ProgressTracker(2)
    for sig in ("a", "b", "a", "b"):
        assert tracker.record(sig) is False


# --- CircleCI failed log --------------------------------------------------------------------


def test_circleci_failed_log_puts_failing_tests_first() -> None:
    step_output = [{"message": "A > ok PASSED\nCockpitTest > ticks FAILED\n    java.lang.AssertionError: Tickers must not run\n        at CockpitTest.kt:167\nB > ok PASSED\nBUILD FAILED in 12m"}]

    def fake_get(url: str, headers: dict[str, str], timeout: int) -> Any:
        if url.endswith(f"/workflow/{WF}/job"):
            return {"items": [{"id": BUILD_JOB, "job_number": 316, "name": "android-build", "project_slug": "circleci/x/y"}]}
        if url.endswith("/project/circleci/x/y/316"):
            return {"steps": [{"actions": [{"name": "Unit tests", "status": "failed", "output_url": "https://s3.example/out"}]}]}
        if url == "https://s3.example/out":
            assert "Circle-Token" not in headers
            return step_output
        raise AssertionError(url)

    log = circleci_failed_log([BUILD_LINK], fake_get)
    assert log.index("Tickers must not run") < log.index("Log tail")
    assert "CockpitTest > ticks FAILED" in failure_blocks(step_output[0]["message"].splitlines())


# --- evidence helpers -----------------------------------------------------------------------


def shots(screen: str, base: str = "screenshots") -> list[CiArtifact]:
    return [CiArtifact(path=f"{base}/{screen}-{s}.png", url=f"https://ci/{screen}-{s}.png") for s in ("standard", "large_font", "compact")]


def test_pick_screenshots_matches_the_changed_screen() -> None:
    artifacts = shots("cockpit-setup-hub") + shots("cockpit-master-widget") + shots("settings-home")
    changed = ["app/src/main/java/com/drivelift/app/feature/cockpit/ui/CockpitMasterWidget.kt", "app/src/test/X.kt"]
    picked = pick_screenshots(artifacts, changed)
    assert picked is not None
    assert {s.screen for s in picked.values()} == {"cockpit-master-widget"}
    assert set(picked) == {"standard", "large_font", "compact"}


def test_pick_screenshots_needs_all_three_sizes_and_a_ui_file() -> None:
    partial = [a for a in shots("cockpit-master-widget") if "compact" not in a.path]
    ui = ["app/src/main/java/com/drivelift/app/feature/cockpit/ui/CockpitMasterWidget.kt"]
    assert pick_screenshots(partial, ui) is None
    assert pick_screenshots(shots("cockpit-master-widget"), ["app/src/main/java/a/CockpitViewModel.kt"]) is None


def test_ui_review_block_is_written_once_and_replaces_an_old_one() -> None:
    head = "a" * 40
    block = build_ui_review(head=head, reference="Phase", screenshots={s: f"https://x/{s}.png" for s in ("standard", "large_font", "compact")},
                            interactions="Tap tiles", accessibility="Checked large font", reviewer="AI", exceptions="None")
    body = upsert_ui_review_block("Summary\n\n```ui-review\n{\"head\": \"old\"}\n```\n", block)
    assert body.count("```ui-review") == 1
    assert json.loads(body.split("```ui-review\n", 1)[1].split("```", 1)[0])["head"] == head
    assert body.startswith("Summary")
    # A new agent description keeps the evidence block.
    assert keep_ui_review_block(body, "New summary").count("```ui-review") == 1


def test_look_verdict_needs_every_field_and_no_problems() -> None:
    ok = parse_look_verdict('noise {"verdict": "APPROVE", "interactions": "Tap the tile", "accessibility": "Large font fits", "exceptions": "None", "problems": []}', "codex")
    assert ok.approved and ok.reviewer_engine == "codex"
    bad = parse_look_verdict('{"verdict": "APPROVE", "interactions": "", "accessibility": "ok", "exceptions": "None", "problems": []}', "codex")
    assert not bad.approved
    rejected = parse_look_verdict('{"verdict": "REJECT", "interactions": "a b c", "accessibility": "a b c", "exceptions": "None", "problems": ["Text clipped at large font"]}', "codex")
    assert not rejected.approved and rejected.problems == ["Text clipped at large font"]
    assert parse_look_verdict("no json here", "codex").error


def test_agent_pr_body_reads_the_uncommitted_description(tmp_path: Path) -> None:
    assert agent_pr_body(tmp_path) == ""
    (tmp_path / ".nightshift").mkdir()
    (tmp_path / ".nightshift" / "pr_body.md").write_text("## Summary\nDone.\n", encoding="utf-8")
    assert agent_pr_body(tmp_path) == "## Summary\nDone."


# --- heal loop ------------------------------------------------------------------------------


class FakeEvidenceOps:
    def __init__(self, check_rows: list[list[dict[str, str]]], body: str = "Summary") -> None:
        self.check_rows = check_rows
        self.body = body
        self.published: list[tuple[str, list[str]]] = []
        self.reruns: list[list[str]] = []
        self.logs_for: list[list[str]] = []

    def list_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, str]]:
        return self.check_rows.pop(0) if len(self.check_rows) > 1 else self.check_rows[0]

    def failed_log(self, links: list[str]) -> str:
        self.logs_for.append(list(links))
        return "CockpitTest > ticks FAILED\n    java.lang.AssertionError: Tickers must not run"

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


APPROVE = json.dumps({"verdict": "APPROVE", "interactions": "Tiles update live without a tap", "accessibility": "Large font and compact fit, 48dp targets", "exceptions": "None", "problems": []})


def setup(tmp_path: Path, store: Store, ops: FakeEvidenceOps, runners: dict[str, Any], head: str = "b" * 40):
    vcs = FakeGitGh()
    vcs.add_pr("feat/w", number=130, head_sha=head)
    vcs.changed_files["feat/w"] = ["app/src/main/java/com/drivelift/app/feature/cockpit/ui/CockpitMasterWidget.kt"]
    vcs.commit_ci_checks[head] = [CiJobCheck(name="android-build", status="success", commit_sha=head, build_id="316",
                                              duration_seconds=700.0, artifacts=shots("cockpit-master-widget"))]
    wt = tmp_path / "wt"
    wt.mkdir()
    vcs.prepare_worktree(tmp_path, wt, "feat/w")
    sched = Scheduler(store, QuotaLedger(store))
    mgr = CiPipelineManager(vcs, store, sched, runners, evidence_ops=ops)
    return vcs, mgr, wt


async def heal(mgr: CiPipelineManager, tmp_path: Path, wt: Path, **kw: Any):
    return await mgr.watch_and_heal(
        repo="o/drivelift", local_repo=tmp_path, worktree_dir=wt, phase_id="p18", phase_title="Widget KPIs",
        branch="feat/w", pr_number=130, initial_engine="agy", risk=RiskAssessment(level="low"),
        require_independent_reviewer=False, **kw,
    )


@pytest.mark.asyncio
async def test_evidence_only_failure_is_fixed_by_the_evidence_step_without_a_fix_round(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
        ops = FakeEvidenceOps([[row("android-build", "pass"), row("android-ui-contract", "fail", UI_LINK)],
                               [row("android-build", "pass"), row("android-ui-contract", "pending", "new")]])
        coder = FakeRunner.success("agy")
        reviewer = FakeRunner("codex", [RunnerResult(rc=0, stdout=APPROVE, stderr="")])
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": coder, "codex": reviewer})
        vcs.ci_results[130] = [False, False, True]  # fail, flaky re-watch fails, green after evidence
        res = await heal(mgr, tmp_path, wt)
        assert res.passed is True
        assert res.rounds_used == 0
        assert ops.published == [("b" * 40, ["cockpit-master-widget-compact.png", "cockpit-master-widget-large_font.png", "cockpit-master-widget-standard.png"])]
        assert ops.reruns == [[UI_LINK]]
        block = json.loads(ops.body.split("```ui-review\n", 1)[1].split("```", 1)[0])
        assert block["head"] == "b" * 40
        assert block["screenshots"]["compact"] == f"https://github.com/o/drivelift/blob/evidence/{'b' * 40}/cockpit-master-widget-compact.png"
        assert "Automatic" in block["reviewer"] and "codex" in block["reviewer"]
        assert coder.calls == []  # no code fixer ran


@pytest.mark.asyncio
async def test_ask_me_mode_parks_for_the_owner_with_the_screenshot_links(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        ops = FakeEvidenceOps([[row("android-build", "pass"), row("android-ui-contract", "fail", UI_LINK)]])
        reviewer = FakeRunner("codex", [RunnerResult(rc=0, stdout=APPROVE, stderr="")])
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": FakeRunner.success("agy"), "codex": reviewer})
        vcs.ci_results[130] = [False, False]
        res = await heal(mgr, tmp_path, wt)
        assert res.passed is False
        assert res.block_reason == "awaiting_owner_approval"
        assert "evidence/" + "b" * 40 in res.detail
        assert ops.reruns == []  # nothing claims approval before the owner gives it
        assert "```ui-review" not in ops.body


@pytest.mark.asyncio
async def test_a_rejected_look_goes_to_a_fixer_with_the_problems(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
        reject = json.dumps({"verdict": "REJECT", "interactions": "a b c", "accessibility": "a b c", "exceptions": "None", "problems": ["Clock text clipped at large font"]})
        ops = FakeEvidenceOps([[row("android-build", "pass"), row("android-ui-contract", "fail", UI_LINK)]])
        coder = FakeRunner.success("agy")
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": coder, "codex": FakeRunner("codex", [RunnerResult(rc=0, stdout=reject, stderr="")])})
        vcs.ci_results[130] = [False, False, True]
        res = await heal(mgr, tmp_path, wt)
        assert res.passed is True
        assert res.rounds_used == 1
        prompt = (wt / ".nightshift_prompt.md").read_text(encoding="utf-8")
        assert "Clock text clipped at large font" in prompt


@pytest.mark.asyncio
async def test_code_failures_get_the_circleci_log_and_an_evidence_note(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        ops = FakeEvidenceOps([[row("android-build", "fail", BUILD_LINK), row("android-ui-contract", "fail", UI_LINK)]])
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": FakeRunner.success("agy")})
        vcs.ci_results[130] = [False, False, True]
        res = await heal(mgr, tmp_path, wt)
        assert res.passed is True
        assert ops.logs_for == [[BUILD_LINK]]
        prompt = (wt / ".nightshift_prompt.md").read_text(encoding="utf-8")
        assert "Tickers must not run" in prompt
        assert "Ignore it: Night-Shift adds the evidence" in prompt


@pytest.mark.asyncio
async def test_no_progress_switches_engine_once_then_parks_with_a_lesson(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        ops = FakeEvidenceOps([[row("android-build", "fail", BUILD_LINK)]])
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": FakeRunner.success("agy"), "claude": FakeRunner.success("claude")})
        vcs.ci_results[130] = [False] * 30
        res = await heal(mgr, tmp_path, wt, max_retries=10)
        assert res.passed is False
        assert res.block_reason == "ci_no_progress"
        assert res.rounds_used < 10
        assert "Saved lesson ci-stall-p18-" in res.detail
        lessons = [r["id"] for r in store.connection.execute("SELECT id FROM lessons")]
        assert any(i.startswith("ci-stall-p18-") for i in lessons)


@pytest.mark.asyncio
async def test_agent_description_becomes_the_pr_description(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        ops = FakeEvidenceOps([[row("android-build", "pass")]], body="Opened by Night-Shift")
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": FakeRunner.success("agy")})
        (wt / ".nightshift").mkdir()
        (wt / ".nightshift" / "pr_body.md").write_text("## Summary\nLive KPIs.\n", encoding="utf-8")
        res = await heal(mgr, tmp_path, wt)
        assert res.passed is True
        assert ops.body == "## Summary\nLive KPIs."


def test_publish_puts_screenshots_on_the_evidence_branch_only(tmp_path: Path) -> None:
    import subprocess

    from nightshift.engine.ui_evidence import EvidenceOps

    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    remote = tmp_path / "remote.git"
    git("init", "--bare", "-q", str(remote), cwd=tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    git("config", "user.email", "t@example.com", cwd=repo)
    git("config", "user.name", "t", cwd=repo)
    (repo / "a.txt").write_text("a", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    git("remote", "add", "origin", str(remote), cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)
    head = "c" * 40

    ops = EvidenceOps()
    ok, msg = ops.publish(repo, head, {"screen-standard.png": PNG})
    assert ok, msg
    shown = subprocess.run(["git", "show", f"evidence:{head}/screen-standard.png"], cwd=remote, check=True, capture_output=True)
    assert shown.stdout == PNG
    assert git("ls-tree", "--name-only", "evidence", cwd=remote) == head  # orphan: no code files
    main_before = git("rev-parse", "main", cwd=remote)
    ok, msg = ops.publish(repo, head, {"screen-standard.png": PNG})
    assert ok and "already" in msg
    assert git("rev-parse", "main", cwd=remote) == main_before
    assert git("worktree", "list", cwd=repo).count("\n") == 0  # no temporary worktree
    # A later phase adds its folder on top: earlier evidence stays, nothing is checked out.
    other = "d" * 40
    ok, msg = ops.publish(repo, other, {"screen-compact.png": PNG})
    assert ok, msg
    assert git("ls-tree", "--name-only", "evidence", cwd=remote).split() == [head, other]
    assert git("rev-list", "--count", "evidence", cwd=remote) == "2"
    assert git("status", "--porcelain", cwd=repo) == ""  # the working copy was never touched


@pytest.mark.asyncio
async def test_evidence_reruns_go_through_the_durable_guard(tmp_path: Path) -> None:
    from nightshift.engine.ui_evidence import LookVerdict, recover_ui_evidence

    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
        ops = FakeEvidenceOps([[row("android-ui-contract", "pending", "new")]])
        seen: list[Path] = []

        async def reviewer(folder: Path, screen: str) -> LookVerdict:
            seen.append(folder)
            return parse_look_verdict(APPROVE, "codex")

        kwargs = dict(ops=ops, store=store, repo="o/r", local_repo=tmp_path, pr_number=130, phase_id="p18",
                      phase_title="Widget", head="d" * 40, task_id=None,
                      changed_files=["app/src/main/java/a/ui/CockpitMasterWidget.kt"],
                      producer_artifacts=shots("cockpit-master-widget"), evidence_links=[UI_LINK],
                      look_reviewer=reviewer, wait_seconds=0)
        first = await recover_ui_evidence(**kwargs)
        assert first.kind == "retry"
        assert (seen[0] / ".git").exists()  # reviewer CLIs that need a git repository can run there
        second = await recover_ui_evidence(**kwargs)
        assert second.kind == "park" and second.block_reason == "evidence_rerun_limit"
        assert ops.reruns == [[UI_LINK]]  # the same evidence is never re-submitted


def test_every_circleci_link_form_resolves_for_logs_and_reruns(monkeypatch: pytest.MonkeyPatch) -> None:
    from nightshift.engine.ci_recovery import resolve_circle_job
    from nightshift.engine.ui_evidence import EvidenceOps

    slug = "gh/o/r"
    items = {"items": [{"id": BUILD_JOB, "job_number": 316, "name": "android-build", "project_slug": slug}]}

    def fake_get(url: str, headers: dict[str, str], timeout: int) -> Any:
        if url.endswith(f"/workflow/{WF}/job"):
            return items
        if url.endswith(f"/project/{slug}/job/316"):
            return {"latest_workflow": {"id": WF}}
        return None

    links = [
        BUILD_LINK,
        f"https://app.circleci.com/pipelines/github/o/r/90/workflows/{WF}/jobs/316",
        "https://circleci.com/gh/o/r/316",
    ]
    for link in links:
        job = resolve_circle_job(link, fake_get)
        assert job is not None, link
        assert (job["id"], job["workflow_id"], job["job_number"]) == (BUILD_JOB, WF, 316)
    assert resolve_circle_job("https://example.com/not-ci", fake_get) is None

    posted: list[tuple[str, dict[str, Any]]] = []
    ops = EvidenceOps(http_json_get=fake_get, http_post_json=lambda url, payload, headers: posted.append((url, payload)) or {})
    monkeypatch.setenv("CIRCLE_TOKEN", "test-token")
    ok, msg = ops.rerun_jobs(links[1:])
    assert ok, msg
    assert posted == [(f"https://circleci.com/api/v2/workflow/{WF}/rerun", {"jobs": [BUILD_JOB]})] * 2


@pytest.mark.asyncio
async def test_look_review_respects_the_run_call_budget(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        store.migrate()
        store.set_setting(SCREEN_APPROVAL_SETTING, "auto")
        ops = FakeEvidenceOps([[row("android-build", "pass"), row("android-ui-contract", "fail", UI_LINK)]])
        reviewer = FakeRunner("codex", [RunnerResult(rc=0, stdout=APPROVE, stderr="")])
        vcs, mgr, wt = setup(tmp_path, store, ops, {"agy": FakeRunner.success("agy"), "codex": reviewer})
        mgr.scheduler.max_run_invocations = 5
        mgr.scheduler.total_invocations_count = 5
        vcs.ci_results[130] = [False, False]
        res = await heal(mgr, tmp_path, wt)
        assert res.passed is False
        assert res.block_reason == "look_review_failed"
        assert "maximum AI calls" in res.detail
        assert reviewer.calls == []
        assert mgr.scheduler.total_invocations_count == 5
