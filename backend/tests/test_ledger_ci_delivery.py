"""Delivery visibility payload: resolved CI requirements, provider, and per-job evidence metadata."""
from __future__ import annotations

import json
from pathlib import Path

from nightshift.engine.pipeline_evidence import DEFAULT_NIGHTSHIFT_REQUIRED_JOBS
from nightshift.modules.pipeline_ledger import (
    _ci_provider,
    _ci_requirements,
    _evidence_item,
    _verified_release_assets,
)


class _FakeStore:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def list_evidence_for_task(self, task_id: str) -> list[dict]:
        return list(self._rows)


def _smoke(sha: str, *, verified: bool = True, names: list[str] | None = None, tag: str = "v1") -> dict:
    return {
        "kind": "smoke_test", "source": f"release:{tag}", "commit_sha": sha, "verified": 1 if verified else 0,
        "artifact_paths_json": json.dumps(names if names is not None else ["App.exe"]),
    }


def _release(**over: object) -> dict:
    base = {"tag": "v1", "task_id": "t1", "merge_sha": "m" * 40, "artifact_sha256": "f" * 64, "smoke_status": "passed"}
    base.update(over)
    return base


def test_release_assets_come_only_from_verified_evidence_on_the_merge_commit() -> None:
    merge = "m" * 40
    assert _verified_release_assets(_FakeStore([_smoke(merge)]), _release()) == ["App.exe"]
    # Wrong commit, unverified, other tag, no checksum, failed smoke test, no task: nothing is offered.
    assert _verified_release_assets(_FakeStore([_smoke("o" * 40)]), _release()) == []
    assert _verified_release_assets(_FakeStore([_smoke(merge, verified=False)]), _release()) == []
    assert _verified_release_assets(_FakeStore([_smoke(merge, tag="v2")]), _release()) == []
    assert _verified_release_assets(_FakeStore([_smoke(merge)]), _release(artifact_sha256="")) == []
    assert _verified_release_assets(_FakeStore([_smoke(merge)]), _release(smoke_status="failed")) == []
    assert _verified_release_assets(_FakeStore([_smoke(merge)]), _release(task_id="")) == []
    # Path-like names are dropped.
    assert _verified_release_assets(_FakeStore([_smoke(merge, names=["../x.exe", "dist/y.exe"])]), _release()) == []


def test_requirements_follow_the_gates_resolution() -> None:
    assert _ci_requirements(None) == {"jobs": [], "source": "unknown"}
    explicit = _ci_requirements({"required_ci_jobs_json": json.dumps(["a", "b"])})
    assert explicit == {"jobs": ["a", "b"], "source": "project"}
    fallback = _ci_requirements({"required_ci_jobs_json": None})
    assert fallback == {"jobs": list(DEFAULT_NIGHTSHIFT_REQUIRED_JOBS), "source": "default"}


def test_provider_from_checkout_and_unknown_when_ambiguous(tmp_path: Path) -> None:
    assert _ci_provider(None) == "unknown"
    circle = tmp_path / "circle"
    (circle / ".circleci").mkdir(parents=True)
    (circle / ".circleci" / "config.yml").write_text("version: 2.1\n")
    assert _ci_provider({"local_path": str(circle)}) == "circleci"
    gha = tmp_path / "gha"
    (gha / ".github" / "workflows").mkdir(parents=True)
    assert _ci_provider({"local_path": str(gha)}) == "github_actions"
    both = tmp_path / "both"
    (both / ".circleci").mkdir(parents=True)
    (both / ".circleci" / "config.yml").write_text("x")
    (both / ".github" / "workflows").mkdir(parents=True)
    assert _ci_provider({"local_path": str(both)}) == "unknown"
    assert _ci_provider({"local_path": str(tmp_path / "none")}) == "unknown"


def test_evidence_item_exposes_job_metadata_and_tolerates_old_rows() -> None:
    meta = {
        "status": "success",
        "provider": "circleci",
        "details_url": "https://app.circleci.com/x",
        "artifacts": [{"path": "r.zip", "size_bytes": 5, "build_id": "7", "url": "https://circleci.com/a"}],
    }
    meta["workflow_run_id"] = "777"
    meta["workflow_run_job_count"] = 2
    meta["artifacts"][0]["scope"] = "workflow_run"
    full = "a" * 40
    row = {
        "id": 1, "kind": "ci_check", "source": "circleci:j", "commit_sha": full, "build_id": "7",
        "duration_seconds": 3.0, "verified": 1, "rejection_reason": "", "metadata_json": json.dumps(meta),
    }
    item = _evidence_item(row)
    assert item["commitSha"] == full  # never truncated: delivery claims compare whole ids
    assert item["provider"] == "circleci" and item["jobStatus"] == "success"
    assert item["workflowRunId"] == "777" and item["workflowRunJobCount"] == 2
    assert item["artifacts"] == [
        {"path": "r.zip", "sizeBytes": 5, "buildId": "7", "url": "https://circleci.com/a", "scope": "workflow_run"}
    ]
    old = _evidence_item({**row, "metadata_json": "not json"})
    assert old["provider"] == "" and old["artifacts"] == []


def test_watch_head_follows_a_fix_push_but_not_an_unread_head() -> None:
    from nightshift.modules.pipeline_ledger import _watch_head_sha

    old, new = "a" * 40, "b" * 40
    rows = [
        {"id": 1, "head_sha": old, "observed_at": "2026-12-06T10:00:00Z"},
        {"id": 2, "head_sha": new, "observed_at": "2026-12-06T10:05:00Z"},
    ]
    # The watcher read the fix commit after the task's head: follow it.
    assert _watch_head_sha(rows, old) == new
    # The task's head moved on and has no reading yet: keep it (older readings stay "older head").
    assert _watch_head_sha(rows[:1], new) == new
    # Nothing newer than the task's head: keep it.
    assert _watch_head_sha(rows[:1], old) == old
    assert _watch_head_sha([], old) == old
