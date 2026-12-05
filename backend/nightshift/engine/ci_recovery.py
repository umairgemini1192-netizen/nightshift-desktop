"""Read a CI failure the way a person would, so the heal loop picks the right recovery.

Three things live here:

* ``classify_failures`` splits failing checks into evidence checks (the UI contract, which fails until
  screenshot evidence and the ``ui-review`` block are in place) and code checks (build and tests).
  Evidence failures go to the evidence step, never to a code fixer, and never use up a fix round.
* ``failure_signature`` reduces a failure to the failing checks plus its error lines, with times,
  hashes and counts taken out. Two rounds in a row with the same signature means the fixes are not
  making progress, so the loop stops early instead of spending all its rounds.
* ``circleci_failed_log`` fetches the failed step output of a CircleCI job, so a fixer sees the real
  test failures (``gh run`` only knows GitHub Actions and returned nothing for CircleCI projects).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

# A check whose name contains one of these is an evidence check: it fails until screenshot evidence
# and the PR description's ui-review block match the current head.
EVIDENCE_CHECK_TOKENS = ("ui-contract", "ui_contract", "ui-review", "ui_review")

# Consecutive fix rounds that may end on the same failure before the loop stops.
NO_PROGRESS_ROUNDS = 2

DEFAULT_CI_FIX_ROUNDS = 10

_ERROR_LINE = re.compile(
    r"(FAILED|FAILURE|\bfailed\b|\berror\b|Error:|Exception|AssertionError|expected|Expected|"
    r"Unresolved reference|cannot find symbol|BUILD FAILED|e: )"
)
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[T ][\d:.,]+Z?")
_HEX = re.compile(r"\b[0-9a-f]{7,64}\b", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_JOB_LINK = re.compile(r"/workflow/(?P<workflow>[0-9a-f-]{36})/job/(?P<job>[0-9a-f-]{36})", re.I)


@dataclass(frozen=True)
class FailingCheck:
    name: str
    state: str
    link: str = ""

    @property
    def is_evidence(self) -> bool:
        return is_evidence_check(self.name)


@dataclass(frozen=True)
class FailureClass:
    """What failed: ``kind`` is ``evidence_only``, ``code``, ``pending`` or ``none``."""

    kind: str
    evidence: list[FailingCheck] = field(default_factory=list)
    code: list[FailingCheck] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)


def is_evidence_check(name: str) -> bool:
    low = (name or "").lower()
    return any(token in low for token in EVIDENCE_CHECK_TOKENS)


def classify_failures(checks: Iterable[dict[str, Any]]) -> FailureClass:
    """Classify ``gh pr checks --json name,state,bucket,link`` rows."""
    evidence: list[FailingCheck] = []
    code: list[FailingCheck] = []
    pending: list[str] = []
    for row in checks:
        name = str(row.get("name") or "")
        bucket = str(row.get("bucket") or "").lower()
        state = str(row.get("state") or "").upper()
        if bucket == "pending" or state in ("PENDING", "QUEUED", "IN_PROGRESS"):
            pending.append(name)
            continue
        if bucket not in ("fail", "cancel") and state not in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT"):
            continue
        check = FailingCheck(name=name, state=state or bucket, link=str(row.get("link") or ""))
        (evidence if check.is_evidence else code).append(check)
    if pending:
        kind = "pending"
    elif code:
        kind = "code"
    elif evidence:
        kind = "evidence_only"
    else:
        kind = "none"
    return FailureClass(kind=kind, evidence=evidence, code=code, pending=pending)


def failure_signature(code_checks: Iterable[str], log: str) -> str:
    """A short stable fingerprint of a failure: failing code checks plus normalized error lines."""
    names = sorted({n.strip() for n in code_checks if n and not is_evidence_check(n)})
    lines: set[str] = set()
    for raw in (log or "").splitlines():
        if not _ERROR_LINE.search(raw):
            continue
        line = _TIMESTAMP.sub("", raw)
        line = _HEX.sub("<h>", line)
        line = _NUMBER.sub("#", line)
        line = " ".join(line.split())
        if line:
            lines.add(line[:240])
    material = "\n".join(names) + "\n--\n" + "\n".join(sorted(lines))
    return hashlib.sha1(material.encode("utf-8", errors="replace")).hexdigest()[:12]


class ProgressTracker:
    """Notices fix rounds that end on the same failure as the round before."""

    def __init__(self, limit: int = NO_PROGRESS_ROUNDS) -> None:
        self.limit = max(1, limit)
        self.last: str = ""
        self.repeats = 0

    def record(self, signature: str) -> bool:
        """Record the failure seen after a fix round; True once ``limit`` rounds made no progress."""
        if signature and signature == self.last:
            self.repeats += 1
        else:
            self.repeats = 0
        self.last = signature
        return self.repeats >= self.limit


def circle_token() -> str:
    return os.environ.get("CIRCLE_TOKEN") or os.environ.get("CIRCLECI_TOKEN") or ""


def parse_job_link(link: str) -> tuple[str, str] | None:
    m = _JOB_LINK.search(link or "")
    return (m.group("workflow"), m.group("job")) if m else None


def circle_headers() -> dict[str, str]:
    headers = {"Accept": "application/json", "User-Agent": "NightShift-Desktop/0.1"}
    token = circle_token()
    if token:
        headers["Circle-Token"] = token
    return headers


def resolve_circle_job(
    link: str, http_json_get: Callable[[str, dict[str, str], int], Any]
) -> dict[str, Any] | None:
    """The CircleCI job a check links to, from any supported link form, as its workflow item.

    Handles ``/workflow/<id>/job/<uuid>``, ``/pipelines/<slug>/<n>/workflows/<id>/jobs/<number>`` and
    legacy ``circleci.com/gh/<owner>/<repo>/<number>`` links (same forms as ``vcs._parse_circleci_target``).
    The result carries ``id`` (job UUID), ``job_number``, ``project_slug``, ``name`` and ``workflow_id``.
    """
    from nightshift.engine.vcs import _parse_circleci_target

    target = _parse_circleci_target(link or "", "")
    if not target:
        return None
    headers = circle_headers()
    workflow_id = target.get("workflow_id") or ""
    job_number = str(target.get("job_number") or "")
    if not workflow_id and target.get("project_slug") and job_number:
        detail = http_json_get(
            f"https://circleci.com/api/v2/project/{target['project_slug']}/job/{job_number}", headers, 30
        ) or {}
        workflow_id = str((detail.get("latest_workflow") or {}).get("id") or "")
    if not workflow_id:
        return None
    jobs = http_json_get(f"https://circleci.com/api/v2/workflow/{workflow_id}/job", headers, 30) or {}
    for job in jobs.get("items") or []:
        if (target.get("job_uuid") and job.get("id") == target["job_uuid"]) or (
            not target.get("job_uuid") and job_number and str(job.get("job_number") or "") == job_number
        ):
            return {**job, "workflow_id": workflow_id}
    return None


def circleci_failed_log(
    links: Iterable[str],
    http_json_get: Callable[[str, dict[str, str], int], Any],
    *,
    max_lines: int = 120,
) -> str:
    """Failed step output of each linked CircleCI job, or '' when none can be read."""
    headers = circle_headers()
    parts: list[str] = []
    for link in links:
        job = resolve_circle_job(link, http_json_get)
        if not job or not job.get("job_number") or not job.get("project_slug"):
            continue
        detail = http_json_get(
            f"https://circleci.com/api/v1.1/project/{job['project_slug']}/{job['job_number']}", headers, 30
        ) or {}
        for step in detail.get("steps") or []:
            for action in step.get("actions") or []:
                if action.get("status") not in ("failed", "timedout") or not action.get("output_url"):
                    continue
                output = http_json_get(str(action["output_url"]), {}, 60)
                text = ""
                if isinstance(output, list):
                    text = "".join(str(o.get("message") or "") for o in output if isinstance(o, dict))
                elif isinstance(output, dict):
                    text = str(output.get("message") or "")
                lines = text.splitlines()
                failures = failure_blocks(lines)
                tail = "\n".join(lines[-max_lines:])
                section = f"CircleCI job {job.get('name')} step '{action.get('name')}' failed:\n"
                if failures:
                    section += f"Failing tests and errors:\n{failures}\n\nLog tail:\n"
                parts.append(section + tail)
    return "\n\n".join(parts)


_FAILED_TEST = re.compile(r"^\S.* > .+ FAILED\s*$|^e: |^FAIL(?:ED)?\b|Error:|^\s*\S+Exception\b")


def failure_blocks(lines: list[str], *, context: int = 12, max_chars: int = 6000) -> str:
    """The lines that name a failing test or a compile error, each with the lines that explain it."""
    picked: list[str] = []
    i = 0
    while i < len(lines):
        if _FAILED_TEST.search(lines[i]) and "PASSED" not in lines[i]:
            block = [ln for ln in lines[i:i + context + 1] if ln.strip()]
            picked.append("\n".join(block))
            i += context + 1
            continue
        i += 1
    out = "\n---\n".join(picked)
    return out[:max_chars]


def http_json_any(url: str, headers: dict[str, str], timeout: int = 30) -> Any:
    """GET JSON that may be a list (CircleCI step output is a list); None on any error."""
    import urllib.request

    from nightshift.engine.vcs import _SAFE_CIRCLE_OPENER, _is_circleci_host

    req_headers = dict(headers) if _is_circleci_host(url) else {
        k: v for k, v in headers.items() if k.lower() != "circle-token"
    }
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with _SAFE_CIRCLE_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
