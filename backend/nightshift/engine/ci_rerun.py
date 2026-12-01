"""Standalone CircleCI rerun primitives. Reserve before POST; never retry an ambiguous POST."""
from __future__ import annotations

import json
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


def _pages(client: Any, path: str):
    seen: set[str] = set()
    token = ""
    while True:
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
    if job_name:
        return job_name
    contract = project.get("ui_contract") if isinstance(project, dict) else getattr(project, "ui_contract", None)
    if isinstance(contract, str):
        try:
            contract = json.loads(contract)
        except ValueError:
            contract = None
    if isinstance(contract, dict) and isinstance(contract.get("job_name"), str) and contract["job_name"].strip():
        return contract["job_name"]
    raise RerunError("A UI contract job name is required")


def resolve_rerun_target(head_sha: str, job_name: str, client: Any) -> tuple[str, str]:
    if not head_sha or not job_name:
        raise RerunError("Head SHA and job name are required")
    slug = urllib.parse.quote(client.project_slug, safe="/")
    matches = []
    for pipeline in _pages(client, f"/project/{slug}/pipeline"):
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
            if status in {"failed", "error", "canceled", "unauthorized", "not_run"}:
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
