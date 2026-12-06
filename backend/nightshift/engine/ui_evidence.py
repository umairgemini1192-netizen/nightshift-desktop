"""The evidence step: what Night-Shift does when only the UI contract check fails.

A UI change passes the project's UI contract only when the pull request description holds one
``ui-review`` JSON block for the current head, with three screenshots (standard, large font, compact)
published on the ``evidence`` branch in a folder named after the head SHA. No code fix can produce
that, so fix rounds used to burn out on it. This step does it instead:

1. Pick the changed screen's screenshots from the CI job that produced them (the build job records
   ``screenshots/<screen>-<scenario>.png`` artifacts).
2. Publish them on the ``evidence`` branch under ``<head sha>/``. The implementation branch is
   untouched, so the head stays the same.
3. Have an independent AI reviewer look at the three images and describe interactions,
   accessibility and exceptions, or reject the look with the problems it saw.
4. Who approves the look is the owner's setting ``pipeline.screenChangeApproval``:
   ``ask`` (default) parks the phase until the owner approves the screenshots for this head;
   ``auto`` lets the AI reviewer's approval stand, and the ``reviewer`` field says so.
5. Write the ``ui-review`` block into the PR description and re-run the UI contract job.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from nightshift.engine.ci_recovery import circle_token, http_json_any, parse_job_link, resolve_circle_job

SCENARIOS = ("standard", "large_font", "compact")
SCREEN_APPROVAL_SETTING = "pipeline.screenChangeApproval"
SCREEN_APPROVAL_ASK = "ask"
SCREEN_APPROVAL_AUTO = "auto"
EVIDENCE_BRANCH = "evidence"
PR_BODY_FILE = Path(".nightshift") / "pr_body.md"
RERUN_DAILY_LIMIT = 10

_BLOCK = re.compile(r"^```ui-review\s*\n.*?^```\s*$\n?", re.M | re.S)
_SHOT = re.compile(r"(?:^|/)screenshots/(?P<screen>[A-Za-z0-9_.-]+?)-(?P<scenario>standard|large_font|compact)\.png$")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_STOP_TOKENS = {"app", "src", "main", "java", "kotlin", "com", "kt", "ui", "res", "screen", "activity", "feature", "drivelift"}


def screen_approval_mode(store: Any) -> str:
    value = str(store.get_setting(SCREEN_APPROVAL_SETTING, SCREEN_APPROVAL_ASK) or SCREEN_APPROVAL_ASK)
    return SCREEN_APPROVAL_AUTO if value.strip().lower() == SCREEN_APPROVAL_AUTO else SCREEN_APPROVAL_ASK


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for part in re.split(r"[^A-Za-z0-9]+", text):
        for word in _CAMEL.findall(part):
            low = word.lower()
            if len(low) > 1 and low not in _STOP_TOKENS:
                out.add(low)
    return out


def is_ui_file(path: str) -> bool:
    if path.endswith("ViewModel.kt"):
        return False
    return path.startswith("app/src/main/") and (
        "/ui/" in path or "/res/" in path or path.endswith("Activity.kt") or path.endswith("AndroidManifest.xml")
    )


@dataclass(frozen=True)
class Screenshot:
    screen: str
    scenario: str
    path: str
    url: str


def pick_screenshots(artifacts: Iterable[Any], changed_files: Iterable[str]) -> dict[str, Screenshot] | None:
    """The best-matching screen that has all three scenarios, or None.

    A screen matches a changed UI file when they share name words, so ``CockpitMasterWidget.kt`` picks
    ``cockpit-master-widget-*.png``. The screen whose words are most covered by one changed file wins.
    """
    by_screen: dict[str, dict[str, Screenshot]] = {}
    for art in artifacts:
        path = str(getattr(art, "path", "") or (art.get("path") if isinstance(art, dict) else "") or "")
        url = str(getattr(art, "url", "") or (art.get("url") if isinstance(art, dict) else "") or "")
        m = _SHOT.search(path)
        if not m or not url:
            continue
        by_screen.setdefault(m.group("screen"), {})[m.group("scenario")] = Screenshot(
            m.group("screen"), m.group("scenario"), path, url
        )
    file_tokens = [_tokens(Path(f).stem) | _tokens(Path(f).parent.name) for f in changed_files if is_ui_file(f)]
    best: tuple[float, int, str] | None = None
    for screen, shots in by_screen.items():
        if any(s not in shots for s in SCENARIOS):
            continue
        words = _tokens(screen)
        if not words:
            continue
        for ft in file_tokens:
            hit = len(words & ft)
            if not hit:
                continue
            key = (hit / len(words), hit, screen)
            if best is None or key[:2] > best[:2]:
                best = key
    if best is None:
        return None
    return by_screen[best[2]]


def evidence_url(repo: str, head: str, filename: str) -> str:
    return f"https://github.com/{repo}/blob/{EVIDENCE_BRANCH}/{head}/{filename}"


def build_ui_review(
    *,
    head: str,
    reference: str,
    screenshots: dict[str, str],
    interactions: str,
    accessibility: str,
    reviewer: str,
    exceptions: str,
) -> str:
    data = {
        "head": head,
        "reference": reference,
        "screenshots": {s: screenshots[s] for s in SCENARIOS},
        "interactions": interactions,
        "accessibility": accessibility,
        "reviewer": reviewer,
        "exceptions": exceptions,
    }
    return "```ui-review\n" + json.dumps(data, indent=2, ensure_ascii=False) + "\n```\n"


def upsert_ui_review_block(body: str, block: str) -> str:
    """Replace every ui-review block in ``body`` with ``block`` (the gate wants exactly one)."""
    stripped = _BLOCK.sub("", (body or "").replace("\r\n", "\n")).rstrip()
    heading = "## UI review evidence"
    if heading in stripped:
        stripped = stripped.replace(heading, "").rstrip()
    return f"{stripped}\n\n{heading}\n\n{block}" if stripped else f"{heading}\n\n{block}"


def agent_pr_body(worktree_dir: Path) -> str:
    """The PR description the agent wrote to ``.nightshift/pr_body.md``, or ''."""
    try:
        path = worktree_dir / PR_BODY_FILE
        return path.read_text(encoding="utf-8").strip()[:60000] if path.is_file() else ""
    except OSError:
        return ""


def keep_ui_review_block(old_body: str, new_body: str) -> str:
    """New description text from the agent, keeping a ui-review block the old description had."""
    blocks = _BLOCK.findall((old_body or "").replace("\r\n", "\n"))
    if len(blocks) == 1 and not _BLOCK.search(new_body or ""):
        return upsert_ui_review_block(new_body, blocks[0].rstrip("\n") + "\n")
    return new_body


# ---------------------------------------------------------------------------
# AI look review


@dataclass(frozen=True)
class LookVerdict:
    approved: bool
    interactions: str = ""
    accessibility: str = ""
    exceptions: str = ""
    problems: list[str] = field(default_factory=list)
    reviewer_engine: str = ""
    error: str = ""

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "LookVerdict | None":
        try:
            data = json.loads(raw)
            return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})
        except Exception:
            return None


def look_review_prompt(phase_title: str, changed_files: list[str], screen: str) -> str:
    files = "\n".join(f"- {f}" for f in changed_files[:40])
    return (
        "You review the look of an Android screen change before it merges. Three screenshots of the "
        f"screen `{screen}` are in this folder:\n"
        "- standard.png: default font size and width\n"
        "- large_font.png: font scale at least 1.5x\n"
        "- compact.png: a 320dp wide screen\n\n"
        f"The change: {phase_title}\nChanged files:\n{files}\n\n"
        "Open and look at each image. Reject the change if any image shows: clipped, cut-off or "
        "overlapping text; content pushed off screen at large font or compact width; touch targets that "
        "look smaller than 48dp; text with poor contrast against its background; an empty, broken or "
        "crashed screen; or placeholder, debug or test text.\n\n"
        "Reply with only one JSON object and nothing else:\n"
        '{"verdict": "APPROVE" or "REJECT", '
        '"interactions": "what a user can tap or see change on this screen, in one or two sentences", '
        '"accessibility": "what you checked for large font, compact width, contrast and touch targets", '
        '"exceptions": "anything that differs from the design rules and why, or \\"None\\"", '
        '"problems": ["each visible problem, empty when approving"]}'
    )


def parse_look_verdict(text: str, engine: str) -> LookVerdict:
    candidates = re.findall(r"\{[^{}]*\"verdict\"[^{}]*(?:\[[^\]]*\][^{}]*)?\}", text or "", re.S)
    for raw in reversed(candidates):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        verdict = str(data.get("verdict") or "").upper()
        if verdict not in ("APPROVE", "REJECT"):
            continue
        problems = [str(p) for p in data.get("problems") or [] if str(p).strip()]
        fields = {k: str(data.get(k) or "").strip() for k in ("interactions", "accessibility", "exceptions")}
        approved = verdict == "APPROVE" and not problems and all(len(v) >= 3 for v in fields.values())
        return LookVerdict(approved=approved, problems=problems, reviewer_engine=engine, **fields)
    return LookVerdict(approved=False, reviewer_engine=engine, error="The reviewer did not return a verdict.")


# ---------------------------------------------------------------------------
# GitHub, git and CircleCI operations (real implementation; tests pass a fake)


def _run(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 120,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    from nightshift.runners.base import NO_WINDOW

    try:
        out = subprocess.run(
            args, cwd=cwd, capture_output=True, timeout=timeout, input=(stdin.encode("utf-8") if stdin is not None else None),
            stdin=None if stdin is not None else subprocess.DEVNULL, creationflags=NO_WINDOW,
            env={**os.environ, **env} if env else None,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return out.returncode, out.stdout.decode("utf-8", "replace"), out.stderr.decode("utf-8", "replace")


def ensure_git_dir(folder: Path) -> None:
    """Make ``folder`` a throwaway git repository, so reviewer CLIs that need one can run there."""
    if not (folder / ".git").exists():
        _run(["git", "init", "-q"], cwd=folder)


class EvidenceOps:
    """The side effects of the evidence step. Every method is safe to retry."""

    def __init__(self, http_bytes_get: Callable[[str, dict[str, str], int], bytes | None] | None = None,
                 http_post_json: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any] | None] | None = None,
                 http_json_get: Callable[[str, dict[str, str], int], Any] | None = None) -> None:
        self._http_bytes_get = http_bytes_get
        self._http_post_json = http_post_json
        self._http_json_get = http_json_get

    def list_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        rc, out, _ = _run(["gh", "pr", "checks", str(pr_number), "--repo", repo, "--json", "name,state,bucket,link"], timeout=60)
        # gh exits 8 while checks are pending and 1 when some failed; the JSON is still printed.
        try:
            rows = json.loads(out) if out.strip() else []
        except ValueError:
            return []
        return rows if isinstance(rows, list) else []

    def failed_log(self, links: Iterable[str]) -> str:
        from nightshift.engine.ci_recovery import circleci_failed_log

        try:
            return circleci_failed_log([link for link in links if link], self._http_json_get or http_json_any)
        except Exception:
            return ""

    def get_pr_body(self, repo: str, pr_number: int) -> str | None:
        rc, out, _ = _run(["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "body"], timeout=60)
        if rc != 0:
            return None
        try:
            return str(json.loads(out).get("body") or "")
        except ValueError:
            return None

    def update_pr_body(self, repo: str, pr_number: int, body: str) -> tuple[bool, str]:
        rc, out, err = _run(["gh", "pr", "edit", str(pr_number), "--repo", repo, "--body-file", "-"], timeout=60, stdin=body)
        return rc == 0, (out or err).strip()

    def download(self, url: str) -> bytes | None:
        from nightshift.engine.vcs import _default_http_bytes_get

        headers = {"User-Agent": "NightShift-Desktop/0.1"}
        token = circle_token()
        if token:
            headers["Circle-Token"] = token
        getter = self._http_bytes_get or _default_http_bytes_get
        return getter(url, headers, 60)

    def publish(self, local_repo: Path, folder: str, files: dict[str, bytes]) -> tuple[bool, str]:
        """Commit ``files`` under ``<folder>/`` on the evidence branch and push it. Retries once on a race."""
        last = ""
        for _attempt in range(2):
            ok, last = self._publish_once(local_repo, folder, files)
            if ok:
                return True, last
        return False, last

    def _publish_once(self, local_repo: Path, folder: str, files: dict[str, bytes]) -> tuple[bool, str]:
        """Build the evidence commit with git plumbing on a private index: nothing is checked out.

        The evidence branch keeps every screenshot ever published, so checking it out grows slower
        with each phase (it passed two minutes on Windows). Writing blobs and a tree directly takes seconds.
        """
        tmp = Path(tempfile.mkdtemp(prefix="ns-evidence-"))
        env = {"GIT_INDEX_FILE": str(tmp / "index")}
        try:
            remote_ref = f"refs/remotes/origin/{EVIDENCE_BRANCH}"
            fetched = _run(["git", "fetch", "origin", f"+refs/heads/{EVIDENCE_BRANCH}:{remote_ref}"], cwd=local_repo, timeout=180)
            parent = ""
            if fetched[0] == 0:
                rc, out, _ = _run(["git", "rev-parse", "--verify", "-q", f"{remote_ref}^{{commit}}"], cwd=local_repo)
                parent = out.strip() if rc == 0 else ""
            if parent:
                rc, _, err = _run(["git", "read-tree", parent], cwd=local_repo, env=env)
                if rc != 0:
                    return False, f"Could not read the evidence branch: {err.strip()}"
            for name, data in files.items():
                blob_file = tmp / "blob"
                blob_file.write_bytes(data)
                rc, sha, err = _run(["git", "hash-object", "-w", str(blob_file)], cwd=local_repo)
                if rc != 0:
                    return False, f"Could not store {name}: {err.strip()}"
                rc, _, err = _run(
                    ["git", "update-index", "--add", "--cacheinfo", f"100644,{sha.strip()},{folder}/{name}"],
                    cwd=local_repo, env=env,
                )
                if rc != 0:
                    return False, f"Could not stage {name}: {err.strip()}"
            rc, tree, err = _run(["git", "write-tree"], cwd=local_repo, env=env)
            if rc != 0:
                return False, f"Could not build the evidence tree: {err.strip()}"
            tree = tree.strip()
            if parent and _run(["git", "rev-parse", f"{parent}^{{tree}}"], cwd=local_repo)[1].strip() == tree:
                return True, "Evidence already published."
            commit_args = ["git", "commit-tree", tree, "-m", f"evidence: screenshots for {folder[:12]}"]
            if parent:
                commit_args[3:3] = ["-p", parent]
            rc, commit, err = _run(commit_args, cwd=local_repo)
            if rc != 0:
                return False, f"Could not commit evidence: {err.strip()}"
            rc, _, err = _run(["git", "push", "origin", f"{commit.strip()}:refs/heads/{EVIDENCE_BRANCH}"], cwd=local_repo, timeout=180)
            if rc != 0:
                return False, f"Could not push the evidence branch: {err.strip()}"
            return True, "Evidence published."
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def rerun_jobs(self, links: Iterable[str]) -> tuple[bool, str]:
        token = circle_token()
        if not token:
            return False, "No CircleCI token (CIRCLE_TOKEN or CIRCLECI_TOKEN) to re-run the UI contract job."
        done = []
        for link in links:
            ids = parse_job_link(link)
            if not ids:
                job = resolve_circle_job(link, self._http_json_get or http_json_any)
                ids = (str(job["workflow_id"]), str(job.get("id") or "")) if job and job.get("id") else None
            if not ids:
                return False, f"Could not resolve the CircleCI job behind {link}"
            workflow_id, job_id = ids
            result = self._post(f"https://circleci.com/api/v2/workflow/{workflow_id}/rerun", {"jobs": [job_id]}, token)
            if result is None:
                return False, f"CircleCI refused to re-run job {job_id}."
            done.append(job_id)
        return bool(done), f"Re-ran {len(done)} job(s)."

    def _post(self, url: str, payload: dict[str, Any], token: str) -> dict[str, Any] | None:
        headers = {"Circle-Token": token, "Content-Type": "application/json", "Accept": "application/json"}
        if self._http_post_json is not None:
            return self._http_post_json(url, payload, headers)
        import urllib.request

        from nightshift.engine.vcs import _SAFE_CIRCLE_OPENER

        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with _SAFE_CIRCLE_OPENER.open(req, timeout=30) as resp:
                data = json.loads(resp.read() or b"{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return None


# ---------------------------------------------------------------------------
# The step itself


@dataclass(frozen=True)
class EvidenceOutcome:
    """``retry``: evidence written and the check re-run, watch CI again. ``park``: stop with a reason.
    ``fix``: the look was rejected; ``feedback`` goes to a code fixer."""

    kind: str
    detail: str = ""
    block_reason: str = ""
    next_step: str = ""
    feedback: str = ""


# Downloaded screenshots and the AI look verdict, per phase and head, so an owner approval after a park
# reuses the same review. Tests point this somewhere private.
EVIDENCE_ROOT = Path(tempfile.gettempdir()) / "nightshift-evidence"


def evidence_dir(phase_id: str, head: str) -> Path:
    return EVIDENCE_ROOT / phase_id.replace("/", "_").replace("\\", "_") / head


async def recover_ui_evidence(
    *,
    ops: Any,
    store: Any,
    repo: str,
    local_repo: Path,
    pr_number: int,
    phase_id: str,
    phase_title: str,
    head: str,
    task_id: str | None,
    changed_files: list[str],
    producer_artifacts: list[Any],
    evidence_links: list[str],
    look_reviewer: Callable[[Path, str], Any] | None,
    owner_name: str = "Owner",
    wait_seconds: float = 120.0,
    poll_seconds: float = 5.0,
) -> EvidenceOutcome:
    shots = pick_screenshots(producer_artifacts, changed_files)
    if not shots:
        return EvidenceOutcome(
            "park",
            "The UI contract needs screenshots of the changed screen, but CI recorded no standard, large-font "
            "and compact screenshots that match the changed UI files. Add a screenshot test for this screen.",
            block_reason="missing_ui_screenshots",
            next_step="Add a screenshot test that records the changed screen in all three sizes",
        )
    screen = next(iter(shots.values())).screen
    folder = evidence_dir(phase_id, head)
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    for scenario, shot in shots.items():
        data = ops.download(shot.url)
        if not data or not data.startswith(b"\x89PNG"):
            return EvidenceOutcome("park", f"Could not download the {scenario} screenshot from CI ({shot.path}).",
                                   block_reason="evidence_download_failed", next_step="Re-run CI, then resume")
        files[f"{screen}-{scenario}.png"] = data
        (folder / f"{scenario}.png").write_bytes(data)

    ok, msg = ops.publish(local_repo, head, files)
    if not ok:
        return EvidenceOutcome("park", f"Could not publish screenshot evidence: {msg}",
                               block_reason="evidence_publish_failed", next_step="Check GitHub access, then resume")
    urls = {s: evidence_url(repo, head, f"{screen}-{s}.png") for s in SCENARIOS}

    verdict_file = folder / "look_review.json"
    verdict = LookVerdict.from_json(verdict_file.read_text(encoding="utf-8")) if verdict_file.exists() else None
    if verdict is None:
        if look_reviewer is None:
            return EvidenceOutcome("park", "No independent AI reviewer is available to look at the screenshots.",
                                   block_reason="no_look_reviewer", next_step="Enable a second engine, then resume")
        ensure_git_dir(folder)  # some reviewer CLIs (Codex) refuse to run outside a git repository
        verdict = await look_reviewer(folder, screen)
        verdict_file.write_text(verdict.to_json(), encoding="utf-8")
    if not verdict.approved:
        problems = "; ".join(verdict.problems) or verdict.error or "the reviewer did not approve the look"
        if verdict.error:
            verdict_file.unlink(missing_ok=True)
            return EvidenceOutcome("park", f"The AI look review could not finish: {verdict.error}",
                                   block_reason="look_review_failed", next_step="Resume to try the look review again")
        return EvidenceOutcome(
            "fix",
            f"The AI look review ({verdict.reviewer_engine}) rejected the screen: {problems}",
            feedback=(
                f"An independent reviewer looked at the CI screenshots of `{screen}` (standard, large font, compact) "
                f"and found these visible problems:\n- " + "\n- ".join(verdict.problems or [problems])
                + "\nFix them in the UI code. Screenshots: " + ", ".join(urls.values())
            ),
        )

    mode = screen_approval_mode(store)
    task = store.get_task(task_id) if task_id else None
    owner_approved = bool(task and str(task.get("owner_approved_sha") or "") == head)
    if mode == SCREEN_APPROVAL_AUTO:
        reviewer = (f"Night-Shift AI look review by {verdict.reviewer_engine}; the owner chose Automatic "
                    "screen-change approval in Night-Shift settings")
    elif owner_approved:
        reviewer = (f"{owner_name} approved these screenshots in Night-Shift, after an AI look review by "
                    f"{verdict.reviewer_engine}")
    else:
        links = "\n".join(f"{s}: {u}" for s, u in urls.items())
        return EvidenceOutcome(
            "park",
            f"Screen change ready for your look (AI review by {verdict.reviewer_engine} passed). "
            f"Approve it to finish the PR, or switch Screen changes to Automatic in Settings.\n{links}",
            block_reason="awaiting_owner_approval",
            next_step="Look at the screenshots and approve the screen change",
        )

    block = build_ui_review(
        head=head,
        reference=f"{phase_title} (Night-Shift phase {phase_id}); design rules in docs/AI_CONTEXT.md",
        screenshots=urls,
        interactions=verdict.interactions,
        accessibility=verdict.accessibility,
        reviewer=reviewer,
        exceptions=verdict.exceptions or "None",
    )
    body = ops.get_pr_body(repo, pr_number)
    if body is None:
        return EvidenceOutcome("park", "Could not read the PR description to add the ui-review block.",
                               block_reason="evidence_body_failed", next_step="Check GitHub access, then resume")
    ok, msg = ops.update_pr_body(repo, pr_number, upsert_ui_review_block(body, block))
    if not ok:
        return EvidenceOutcome("park", f"Could not update the PR description: {msg}",
                               block_reason="evidence_body_failed", next_step="Check GitHub access, then resume")
    # Same durable guard as every other UI contract rerun: one rerun per head and evidence, and a global
    # daily limit, so resuming a phase whose contract stays red cannot resubmit the job forever.
    from nightshift.engine.ci_rerun import GuardRefused, RerunGuard

    digest = hashlib.sha256(block.encode("utf-8")).hexdigest()
    try:
        RerunGuard(store, daily_limit=RERUN_DAILY_LIMIT).reserve(repo, head, digest)
    except GuardRefused as exc:
        return EvidenceOutcome("park", f"Evidence is in place but the UI contract job was not re-run: {exc}.",
                               block_reason="evidence_rerun_limit", next_step="Re-run the UI contract job, then resume")
    ok, msg = ops.rerun_jobs(evidence_links)
    if not ok:
        return EvidenceOutcome("park", f"Evidence is in place but the UI contract job was not re-run: {msg}",
                               block_reason="evidence_rerun_failed", next_step="Re-run the UI contract job, then resume")
    # Wait until the old failure is replaced, so the next watch does not read the stale result.
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        rows = ops.list_pr_checks(repo, pr_number)
        stale = [r for r in rows if str(r.get("link") or "") in evidence_links and str(r.get("bucket") or "") == "fail"]
        if not stale:
            break
        await asyncio.sleep(poll_seconds)
    return EvidenceOutcome("retry", f"Published screenshot evidence for {head[:7]} and re-ran the UI contract check.")
