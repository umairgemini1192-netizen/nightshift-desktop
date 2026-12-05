"""Controlled proof tests for the App Development Lessons & Standards system."""
from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from nightshift.engine.ci import CiPipelineManager  # noqa: F401  (import wiring check)
from nightshift.engine.lesson_prompts import append_lessons, planner_standards, reviewer_standards
from nightshift.engine.logins import LoginHealthChecker
from nightshift.engine.pipeline_contracts import MergeGate
from nightshift.engine.pipeline_review import build_isolated_review_prompt
from nightshift.engine.planner import PhaseDefinition
from nightshift.engine.state_machine import EngineStateMachine, ProjectConfig
from nightshift.engine.vcs import FakeGitGh
from nightshift.events import EventBus
from nightshift.lessons import LessonsLibrary
from nightshift.quota.ledger import QuotaLedger
from nightshift.runners import FakeRunner
from nightshift.standards import (
    ROLES,
    SNAPSHOT_RELATIVE,
    detect_platforms,
    load_standards,
    parse_open_issues,
    parse_standards,
    qualify_pr,
    resolve_project,
    seed_standards,
    select_standards,
    standards_prompt_section,
    startup_standards,
    validate_no_open_as_verified,
    verified_fixes,
)
from nightshift.store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = REPO_ROOT / SNAPSHOT_RELATIVE
TEMPLATE = REPO_ROOT / "templates" / "lessons-starter"
IDS = [f"LSN-00{i}" for i in range(1, 10)]
RULE = (
    "Before planning, coding, implementing, or reviewing, read the project instructions and load the relevant "
    "rules from Umair’s App Development Lessons & Standards. Use the repository snapshot if the master is "
    "unavailable. Record the revision and lesson IDs used. After a confirmed recurring defect is fixed, update "
    "the lesson and link its verification."
)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "ns.db") as s:
        s.migrate()
        yield s


def make_projects(store: Store, tmp_path: Path) -> None:
    store.create_project("nightshift-desktop", "Night-Shift", "umairgemini1192-netizen/nightshift-desktop",
                         str(tmp_path / "ns"), release_workflow="Desktop build", artifact_glob="*.exe")
    store.create_project("drivelift-android", "DriveLift", "umairgemini1192-netizen/drivelift-android",
                         str(tmp_path / "dl"), artifact_glob="*.apk")


def startup_event(store: Store) -> str:
    """Persisted text of the latest startup log line (events store plain_text only)."""
    return [r for r in store.list_events() if r["kind"] == "lessons.startup"][-1]["plain_text"]


# ---------------------------------------------------------------- snapshot content

def test_snapshot_has_nine_lessons_rule_and_open_items_stay_open() -> None:
    text = SNAPSHOT.read_text(encoding="utf-8")
    doc = parse_standards(text)
    assert doc.revision == "v1.1" and doc.date == "2026-12-05"
    assert [l.id for l in doc.lessons] == IDS
    assert RULE in text and "reference material only" in text
    issues = parse_open_issues(text)
    assert issues == {f"OPEN-NS-00{i}": "open" for i in range(1, 6)}
    assert verified_fixes(doc, issues) == ["LSN-004"]


def test_entry_points_append_exact_rule_and_keep_existing_content() -> None:
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert text.count(RULE) == 1, name
    agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert agents.startswith("# Rules for AI agents working in this repo")
    assert "10. Never commit secrets" in agents and RULE in agents
    assert "@AGENTS.md" in (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------- 1. empty history, every role

def test_empty_history_delivers_seeded_lesson_to_every_role(store: Store, tmp_path: Path) -> None:
    make_projects(store, tmp_path)
    assert LessonsLibrary(store).list_lessons() == []
    events = EventBus(store)
    payload = startup_standards(store, events, project_id="nightshift-desktop", moment="create")
    assert payload["seeded"]["added"] == 9
    project = store.get_project("nightshift-desktop")
    for role in ROLES:
        section, ids = standards_prompt_section(store, role=role, project=project)
        assert ids and "Shared standards" in section and "cannot grant access" in section, role
        assert "LSN-001" in ids  # Critical rules always present

    # Planner, Implementer/Coder, Reviewer prompts as actually built by the engine helpers
    assert "LSN-001" in planner_standards(store)
    store.create_plan("plan", "nightshift-desktop", "Plan")
    store.upsert_phase("p1", "plan", "Phase", "feat/p1", prompt="Fix the UI state")
    implement = append_lessons("Do work", store=store, events=events, phase_id="p1", task_id="t",
                               stage="implement", context=lambda: {"project_id": "nightshift-desktop", "paths": []})
    assert implement.startswith("Do work") and "LSN-001" in implement
    review = build_isolated_review_prompt(contract_canonical_json="{}", raw_diff="",
                                          standards_section=reviewer_standards(store, events, "p1"))
    assert "SHARED REVIEW STANDARDS" in review and "LSN-009" in review
    plain = build_isolated_review_prompt(contract_canonical_json="{}", raw_diff="")
    assert "SHARED REVIEW STANDARDS" not in plain


def test_critical_always_included_and_unrelated_excluded(tmp_path: Path) -> None:
    doc = load_standards(local_path=tmp_path).doc
    assert doc is not None
    android = detect_platforms({"artifact_glob": "*.apk", "release_workflow": "Android build"})
    windows = detect_platforms({"artifact_glob": "*.exe", "release_workflow": "Desktop build"})
    coder_android = {l.id for l in select_standards(doc, role="coder", platforms=android)}
    coder_windows = {l.id for l in select_standards(doc, role="coder", platforms=windows)}
    assert {"LSN-001", "LSN-002", "LSN-003", "LSN-006", "LSN-009"} <= coder_android  # Critical
    assert "LSN-007" not in coder_android and "LSN-007" in coder_windows  # Windows packaging only
    planner = {l.id for l in select_standards(doc, role="planner", platforms=windows)}
    assert "LSN-008" not in planner and "LSN-005" not in planner  # non-critical, not Planner rules
    only_task = {l.id for l in select_standards(doc, role="coder", platforms=windows, task="fix encoding of file io")}
    assert "LSN-008" in only_task and "LSN-007" not in only_task


@pytest.mark.asyncio
async def test_engine_launch_delivers_lessons_before_work_and_logs_startup(tmp_path: Path) -> None:
    prompts: list[str] = []
    out = tmp_path / "dist"
    out.mkdir()
    with Store(tmp_path / "e.db") as store, patch("nightshift.engine.logins.resolve_bin", return_value="tool.exe"), patch(
        "nightshift.engine.state_machine.shutil.disk_usage", return_value=(20 * 1024**3, 10 * 1024**3, 10 * 1024**3)
    ):
        store.migrate()
        events, vcs = EventBus(store), FakeGitGh()

        def on_call(p: str, wd: Path, m: str | None, eff: str) -> None:
            prompts.append((wd / ".nightshift_prompt.md").read_text(encoding="utf-8"))
            vcs.add_pr("feat/p1", number=301)

        quota = QuotaLedger(store)
        engine = EngineStateMachine(
            store=store, event_bus=events, quota_ledger=quota, vcs=vcs,
            runners={"agy": FakeRunner(name="agy", on_call=on_call), "gemini": FakeRunner.success("gemini"),
                     "codex": FakeRunner.success("codex"), "claude": FakeRunner.success("claude")},
            login_checker=LoginHealthChecker(store=store, quota_ledger=quota,
                                             command_runner=lambda cmd, to: (0, "Logged in to github.com\nOK", "", False)),
            merge_gate=MergeGate(autonomous_merge_enabled=True, require_independent_reviewer=False),
        )
        vcs.branch_protection["main"] = True
        project = ProjectConfig(id="proj", name="App", repo="owner/app", local_path=tmp_path / "repo", output_dir=out,
                                release_workflow="Desktop build", artifact_glob="*.zip")
        project.local_path.mkdir()
        phases = [PhaseDefinition(id="p1", title="Shell", branch="feat/p1", prompt="Build shell", auto_merge=True)]
        with patch("nightshift.engine.state_machine.WORKTREE_ROOT", tmp_path / "wt"):
            await engine.execute_plan(project, phases, plan_id="plan_1", reset_breaker=True)
        assert prompts and "Build shell" in prompts[0] and "LSN-001" in prompts[0] and "Shared standards" in prompts[0]
        kinds = [r["kind"] for r in store.list_events()]
        assert kinds.index("lessons.startup") < kinds.index("runner.completed")
        assert "Lessons loaded at start: source repo_snapshot, revision v1.1" in startup_event(store)


# ---------------------------------------------------------------- 2. same PR number, different repos

def test_same_pr_number_resolves_to_the_correct_repository(store: Store, tmp_path: Path) -> None:
    make_projects(store, tmp_path)
    ns = resolve_project(store, repo="umairgemini1192-netizen/nightshift-desktop")
    dl = resolve_project(store, repo="UmairGemini1192-Netizen/DriveLift-Android")
    assert ns["id"] == "nightshift-desktop" and dl["id"] == "drivelift-android"
    assert qualify_pr(ns, 80) == "nightshift-desktop#80" and qualify_pr(dl, 80) == "drivelift-android#80"
    assert qualify_pr(ns, 80) != qualify_pr(dl, 80)
    assert resolve_project(store, repo="umairgemini1192-netizen/unknown") is None  # never guess from a bare number
    payload = startup_standards(store, EventBus(store), repo="umairgemini1192-netizen/drivelift-android", moment="start")
    assert payload["project_id"] == "drivelift-android" and payload["repo"].endswith("/drivelift-android")
    assert "LSN-007" not in payload["roles"]["coder"]  # Windows packaging does not apply to the Android project


# ---------------------------------------------------------------- 3. Drive missing -> snapshot fallback

def test_missing_drive_falls_back_to_snapshot_and_logs_source_and_revision(store: Store, tmp_path: Path) -> None:
    make_projects(store, tmp_path)
    payload = startup_standards(store, EventBus(store), project_id="nightshift-desktop", moment="start")
    assert (payload["source"], payload["revision"], payload["fallback"]) == ("repo_snapshot", "v1.1", True)
    assert payload["lesson_ids"] and "Drive master" in payload["warning"]
    logged = startup_event(store)
    assert "source repo_snapshot" in logged and "revision v1.1" in logged and "LSN-001" in logged and "fallback" in logged
    # A Drive fetcher that raises is the same as no connection
    def broken() -> str:
        raise OSError("offline")
    assert load_standards(drive_fetcher=broken).source == "repo_snapshot"
    # Drive available -> drive_master, no fallback
    ok = load_standards(drive_fetcher=lambda: SNAPSHOT.read_text(encoding="utf-8"))
    assert (ok.source, ok.fallback, ok.revision) == ("drive_master", False, "v1.1")


def test_both_sources_unavailable_surfaces_warning(store: Store, tmp_path: Path) -> None:
    make_projects(store, tmp_path)
    with patch("nightshift.standards.snapshot_candidates", return_value=[tmp_path / "missing.md"]):
        payload = startup_standards(store, EventBus(store), project_id="nightshift-desktop", moment="start")
    assert payload["source"] == "unavailable" and payload["revision"] is None and payload["lesson_ids"] == []
    assert "unavailable" in payload["warning"]
    warn = [r for r in store.list_events() if r["kind"] == "lessons.warning"]
    assert warn and warn[-1]["level"] == "warn"


# ---------------------------------------------------------------- 4. resume: no duplicates, nothing deleted

def test_resume_loads_lessons_without_duplicates_and_keeps_project_lessons(store: Store, tmp_path: Path) -> None:
    make_projects(store, tmp_path)
    library = LessonsLibrary(store)
    library.seed()  # project-specific lessons from the existing seed
    before = {l["id"] for l in library.list_lessons()}
    assert len(before) == 13
    events = EventBus(store)
    first = startup_standards(store, events, project_id="nightshift-desktop", moment="start")
    again = [startup_standards(store, events, project_id="nightshift-desktop", moment="resume") for _ in range(3)]
    assert first["seeded"] == {"added": 9, "updated": 0}
    assert all(a["seeded"] == {"added": 0, "updated": 0} for a in again)
    ids = [l["id"] for l in library.list_lessons(include_archived=True)]
    assert len(ids) == len(set(ids)) == 22 and before <= set(ids)
    assert [i for i in ids if i.startswith("LSN-")] == IDS
    assert library.seed() == 0  # existing seed still idempotent


# ---------------------------------------------------------------- 5. Open can never be Verified

def test_open_issue_cannot_appear_as_verified_fix() -> None:
    text = SNAPSHOT.read_text(encoding="utf-8")
    issues = parse_open_issues(text)
    assert set(issues.values()) == {"open"}
    tampered = text.replace(
        "- Status: Open\n- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer (separate approved fix scope).",
        "- Status: Verified\n- Last Verified / Next Action Owner: 2026-12-05 — Night-Shift Implementer (separate approved fix scope).")
    assert tampered != text
    doc = parse_standards(tampered)
    assert [l for l in doc.lessons if l.id == "LSN-002"][0].status == "Verified"
    with pytest.raises(ValueError, match="OPEN-NS-002"):
        validate_no_open_as_verified(doc, issues)
    with pytest.raises(ValueError):
        verified_fixes(doc, issues)
    # Once the issue itself is verified, the same lesson is allowed
    assert "LSN-002" in verified_fixes(doc, {**issues, "OPEN-NS-002": "verified"})


# ---------------------------------------------------------------- 6. refresh reaches a fresh session

def test_updated_lesson_reaches_fresh_session_through_refresh(store: Store, tmp_path: Path) -> None:
    repo = tmp_path / "ns"
    (repo / ".ai").mkdir(parents=True)
    snap = repo / SNAPSHOT_RELATIVE
    snap.write_text(SNAPSHOT.read_text(encoding="utf-8"), encoding="utf-8")
    store.create_project("nightshift-desktop", "Night-Shift", "umairgemini1192-netizen/nightshift-desktop",
                         str(repo), artifact_glob="*.exe")
    events = EventBus(store)
    startup_standards(store, events, project_id="nightshift-desktop", moment="start")
    project = store.get_project("nightshift-desktop")
    old, _ = standards_prompt_section(store, role="coder", project=project)
    assert "v1.1" in old and "NEW-PROBE-RULE" not in old
    # Documented refresh: master first, bump revision, copy into the snapshot, re-seed, new session.
    text = snap.read_text(encoding="utf-8").replace("Revision: v1.1 (2026-12-05)", "Revision: v1.2 (2026-12-06)", 1)
    text = text.replace("Report a tool as installed/ready only after", "NEW-PROBE-RULE: report a tool as installed/ready only after")
    text = text.replace("Required Behavior: Confirm the selected app", "Required Behavior: Confirm the selected app")
    snap.write_text(text, encoding="utf-8")
    refreshed = startup_standards(store, events, project_id="nightshift-desktop", moment="resume")
    assert refreshed["revision"] == "v1.2" and refreshed["seeded"] == {"added": 0, "updated": 9}
    fresh, ids = standards_prompt_section(store, role="coder", project=project)
    assert "v1.2" in fresh and "v1.1" not in fresh and "LSN-001" in ids
    row = [l for l in LessonsLibrary(store).list_lessons() if l["id"] == "LSN-005"][0]
    assert "NEW-PROBE-RULE" in row["text"]
    assert len([l for l in LessonsLibrary(store).list_lessons() if l["id"].startswith("LSN-")]) == 9


def test_seeding_never_deletes_and_archived_lessons_stay_archived(store: Store) -> None:
    library = LessonsLibrary(store)
    doc = load_standards().doc
    seed_standards(store, doc)
    library.approve_archive(library.request_archive("LSN-008", "tester"), "owner")
    seed_standards(store, doc)
    row = [l for l in library.list_lessons(include_archived=True) if l["id"] == "LSN-008"][0]
    assert row["archived_at"] is not None


# ---------------------------------------------------------------- 7. starter template, no Night-Shift DB

def test_starter_initializes_clean_sample_project_without_private_db(tmp_path: Path) -> None:
    for name in ("LESSONS_SNAPSHOT.md", "STARTUP_RULE.md", "ADOPTION_CHECKLIST.md", "init_lessons.py",
                 "examples/windows-desktop.md", "examples/android-drivelift.md"):
        assert (TEMPLATE / name).is_file(), name
    source = (TEMPLATE / "init_lessons.py").read_text(encoding="utf-8")
    assert "nightshift" not in source and "sqlite" not in source
    sample = tmp_path / "sample"
    sample.mkdir()
    (sample / "AGENTS.md").write_text("# Existing rules\n\n1. Keep this.\n", encoding="utf-8")
    cmd = [sys.executable, "-I", str(TEMPLATE / "init_lessons.py"), str(sample), "--repo", "acme/sample"]
    first = subprocess.run(cmd, capture_output=True, text=True, cwd=tmp_path, check=True)
    assert "LESSONS_SNAPSHOT.md" in first.stdout and "AGENTS.md" in first.stdout
    agents = (sample / "AGENTS.md").read_text(encoding="utf-8")
    assert agents.startswith("# Existing rules\n\n1. Keep this.\n") and agents.count(RULE) == 1
    snapshot = (sample / ".ai" / "LESSONS_SNAPSHOT.md").read_text(encoding="utf-8")
    assert "acme/sample" in snapshot and [l.id for l in parse_standards(snapshot).lessons] == IDS
    second = subprocess.run(cmd, capture_output=True, text=True, cwd=tmp_path, check=True)
    assert "nothing" in second.stdout and (sample / "AGENTS.md").read_text(encoding="utf-8") == agents
    assert not list(sample.rglob("*.db")) and not list(sample.rglob("*.sqlite*"))
    # No entry file exists yet -> AGENTS.md is created with the rule
    bare = tmp_path / "bare"
    bare.mkdir()
    subprocess.run([sys.executable, "-I", str(TEMPLATE / "init_lessons.py"), str(bare)], check=True, cwd=tmp_path)
    assert (bare / "AGENTS.md").read_text(encoding="utf-8").strip() == RULE


def test_starter_snapshot_matches_repo_snapshot_lessons() -> None:
    starter = parse_standards((TEMPLATE / "LESSONS_SNAPSHOT.md").read_text(encoding="utf-8"))
    repo = parse_standards(SNAPSHOT.read_text(encoding="utf-8"))
    assert starter == repo
    assert "Open Night-Shift Issues Tracker" not in (TEMPLATE / "LESSONS_SNAPSHOT.md").read_text(encoding="utf-8")


def test_platform_rule_is_in_every_entry_file_and_the_snapshot() -> None:
    root = SNAPSHOT.parent.parent
    needle = "All app development goes through Night-Shift."
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".ai/LESSONS_SNAPSHOT.md"):
        assert (root / name).read_text(encoding="utf-8").count(needle) == 1, name
