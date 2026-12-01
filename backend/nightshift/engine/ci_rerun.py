"""Standalone CircleCI rerun primitives. Reserve before POST; never retry an ambiguous POST."""
from __future__ import annotations

import json
import hashlib
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from nightshift.engine.vcs import _SAFE_CIRCLE_OPENER, _default_http_json_get
from nightshift.store import Store


class RerunError(Exception):
    """A target, API response, or guard could not be verified."""


class TargetNotFound(RerunError):
    pass


class AmbiguousTarget(RerunError):
    pass


class GuardRefused(RerunError):
    pass


class CircleClient:
    """CircleCI API client bound to a project slug, with the existing safe HTTP style."""

    def __init__(self, project_slug: str, token: str = "") -> None:
        self.project_slug = project_slug
        self.headers = {"Circle-Token": token} if token else {}

    def get(self, path: str) -> dict[str, Any]:
        result = _default_http_json_get("https://circleci.com/api/v2" + path, self.headers)
        if result is None:
            raise RerunError("CircleCI GET failed")
        return result

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {**self.headers, "Content-Type": "application/json"}
        req = urllib.request.Request("https://circleci.com/api/v2" + path,
                                     data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with _SAFE_CIRCLE_OPENER.open(req, timeout=30) as response:
                result = json.loads(response.read())
            if not isinstance(result, dict):
                raise ValueError("not an object")
            return result
        except Exception as exc:
            raise RerunError("CircleCI POST failed or its outcome is unknown") from exc


def _pages(client: Any, path: str, *, max_pages: int | None = None):
    seen: set[str] = set()
    token = ""
    page_count = 0
    while True:
        if max_pages is not None and page_count >= max_pages:
            return
        page_count += 1
        suffix = ("&" if "?" in path else "?") + urllib.parse.urlencode({"page-token": token}) if token else ""
        data = client.get(path + suffix)
        items = data.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise RerunError("Invalid CircleCI list response")
        yield from items
        next_token = data.get("next_page_token")
        if not next_token:
            return
        if not isinstance(next_token, str) or next_token in seen:
            raise RerunError("Invalid CircleCI pagination")
        seen.add(next_token)
        token = next_token


def _id(value: Any) -> str:
    if not isinstance(value, str) or not value or any(c not in '0123456789abcdefABCDEF-' for c in value):
        raise RerunError("Invalid CircleCI identifier")
    return value


def job_name_for_project(project: Any, job_name: str | None = None) -> str:
    """Use an explicit name or structured ui_contract; legacy contracts are prose."""
    if job_name and job_name.strip():
        return job_name.strip()
    contract = project.get("ui_contract") if isinstance(project, dict) else getattr(project, "ui_contract", None)
    if isinstance(contract, str):
        try:
            contract = json.loads(contract)
        except ValueError:
            contract = None
    if isinstance(contract, dict) and isinstance(contract.get("job_name"), str) and contract["job_name"].strip():
        return contract["job_name"].strip()
    raise RerunError("A UI contract job name is required")


def resolve_rerun_target(head_sha: str, job_name: str, client: Any) -> tuple[str, str]:
    if not head_sha or not job_name:
        raise RerunError("Head SHA and job name are required")
    slug = urllib.parse.quote(client.project_slug, safe="/")
    matches = []
    for index, pipeline in enumerate(_pages(client, f"/project/{slug}/pipeline", max_pages=10)):
        if index >= 500:
            break
        if not isinstance(pipeline.get("vcs"), dict) or pipeline["vcs"].get("revision") != head_sha:
            continue
        pipeline_id = _id(pipeline.get("id"))
        # Fetch authoritative pipeline detail, as in the 8d evidence adapter.
        detail = client.get(f"/pipeline/{pipeline_id}")
        if not isinstance(detail.get("vcs"), dict) or detail["vcs"].get("revision") != head_sha:
            continue
        for workflow in _pages(client, f"/pipeline/{pipeline_id}/workflow"):
            workflow_id = _id(workflow.get("id"))
            for job in _pages(client, f"/workflow/{workflow_id}/job"):
                if job.get("name") == job_name:
                    matches.append((workflow_id, _id(job.get("id"))))
        break  # Only the first authoritative pipeline for this exact SHA.
    if not matches:
        raise TargetNotFound("No CircleCI job found for the exact head SHA")
    if len(matches) != 1:
        raise AmbiguousTarget("Multiple CircleCI jobs match the head SHA and name")
    return matches[0]


def rerun_job(client: Any, workflow_id: str, job_id: str) -> dict[str, Any]:
    return client.post(f"/workflow/{_id(workflow_id)}/rerun", {"jobs": [_id(job_id)]})


@dataclass(frozen=True)
class JobResult:
    status: str
    url: str | None


def wait_for_job(client: Any, workflow_id: str, job_name: str, timeout: float, *, poll_interval: float = 5) -> JobResult:
    workflow_id = _id(workflow_id)
    if timeout < 0 or poll_interval <= 0 or not job_name:
        raise ValueError("Invalid polling arguments")
    deadline = time.monotonic() + timeout
    url = None
    while True:
        jobs = [j for j in _pages(client, f"/workflow/{workflow_id}/job") if j.get("name") == job_name]
        if len(jobs) > 1:
            raise AmbiguousTarget("Multiple jobs with the requested name")
        if jobs:
            job = jobs[0]
            job_id = _id(job.get("id"))
            url = f"https://app.circleci.com/workflow/{workflow_id}/job/{job_id}"
            status = job.get("status")
            if status == "success":
                return JobResult("success", url)
            if status in {"failed", "error", "canceled", "unauthorized", "not_run", "timedout", "infrastructure_fail", "terminated-unknown"}:
                return JobResult("failed", url)
            if status not in {"queued", "running", "on_hold", "blocked", "failing"}:
                raise RerunError("Unknown CircleCI job status")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return JobResult("timeout", url)
        time.sleep(min(poll_interval, remaining))


class RerunGuard:
    """Global UTC daily budget and durable at-most-once evidence reservations.

    Reserve immediately before POST. Reservations remain consumed on any error or
    crash because the remote side effect may already have occurred.
    """
    def __init__(self, store: Store, daily_limit: int) -> None:
        if daily_limit < 0:
            raise ValueError("daily_limit must be nonnegative")
        self.store = store
        self.daily_limit = daily_limit

    def can_rerun(self, *, day: str | None = None) -> bool:
        day = day or datetime.now(timezone.utc).date().isoformat()
        count = self.store.connection.execute(
            "SELECT COUNT(*) FROM ci_rerun_reservations WHERE utc_day = ?", (day,)).fetchone()[0]
        return count < self.daily_limit

    def reserve(self, project: str, head_sha: str, evidence_digest: str) -> None:
        if not all((project, head_sha, evidence_digest)):
            raise ValueError("Project, head SHA, and evidence digest are required")
        conn = self.store.connection
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM ci_rerun_reservations WHERE project=? AND head_sha=? AND evidence_digest=?",
                            (project, head_sha, evidence_digest)).fetchone():
                raise GuardRefused("Evidence already reserved for this head")
            day = datetime.now(timezone.utc).date().isoformat()
            if not self.can_rerun(day=day):
                raise GuardRefused("Daily CI limit reached")
            conn.execute("INSERT INTO ci_rerun_reservations VALUES (?, ?, ?, ?)",
                         (project, head_sha, evidence_digest, day))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def rerun_ui_contract(store: Store, project: Any, phase_id: str, head_sha: str, manifest: bytes | None) -> None:
    """Best-effort rerun after verified screenshot evidence has been persisted."""
    try:
        try:
            name = job_name_for_project(project)
        except RerunError:
            return
        if manifest is None:
            raise RerunError("Verified screenshot manifest could not be read")
        repo = project.get("repo") if isinstance(project, dict) else project.repo
        project_id = project.get("id") if isinstance(project, dict) else project.id
        client = CircleClient(f"gh/{repo}", os.environ.get("CIRCLE_TOKEN", ""))
        workflow, job = resolve_rerun_target(head_sha, name, client)
        digest = hashlib.sha256(manifest).hexdigest()
        RerunGuard(store, daily_limit=10).reserve(str(project_id), head_sha, digest)
        response = rerun_job(client, workflow, job)
        new_workflow = _id(response.get("workflow_id"))
        result = wait_for_job(client, new_workflow, name, timeout=600)
        detail = f"UI contract job {result.status}" + (f": {result.url}" if result.url else "")
        store.record_guard_result(phase_id, "ui_contract_rerun", passed=result.status == "success", detail=detail)
    except Exception as exc:
        try:
            store.record_guard_result(phase_id, "ui_contract_rerun", passed=False,
                                      detail=f"UI contract rerun could not complete: {exc}")
        except Exception:
            pass
