"""The CircleCI emulator launch job as the mandatory post-release launch test.

AGENT_PIPELINE 9.3 requires an Android release to be installed and opened before it counts as
RELEASED. DriveLift's android-launch-smoke CircleCI job installs the exact APK on an emulator, opens
it, and stores the tested APK's SHA-256. "circleci-launch:<job>" passes only when that job succeeded
on the merge commit and its recorded checksum matches the released file.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest

from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.release import ReleaseManager
from nightshift.engine.vcs import FakeGitGh

SHA = "c" * 40
JOB = "android-launch-smoke"
CMD = f"circleci-launch:{JOB}"
SUM_URL = "https://output.circle-artifacts.com/job/x/artifacts/0/launch-smoke/launched-apk.sha256"


def _apk_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("AndroidManifest.xml", b"m")
        zf.writestr("classes.dex", b"d")
    return buf.getvalue()


def _job(status: str = "success", *, sha: str = SHA, with_sum: bool = True) -> CiJobCheck:
    arts = [CiArtifact(path="launch-smoke/launched-apk.sha256", size_bytes=80, build_id="9", url=SUM_URL)] if with_sum else []
    return CiJobCheck(name=JOB, status=status, commit_sha=sha, build_id="9", duration_seconds=400.0, artifacts=arts)


class _Seq(FakeGitGh):
    def __init__(self, sequence: list[list[CiJobCheck]]) -> None:
        super().__init__()
        self.seq = list(sequence)
        self.polls = 0

    def get_commit_ci_checks(self, repo: str, commit_sha: str, branch: str = "") -> list[CiJobCheck]:
        self.polls += 1
        return list(self.seq.pop(0) if len(self.seq) > 1 else self.seq[0])


def _setup(tmp_path: Path, sequence: list[list[CiJobCheck]], *, recorded: str | None = None):
    vcs = _Seq(sequence)
    apk = tmp_path / "app-debug.apk"
    apk.write_bytes(_apk_bytes())
    sha = hashlib.sha256(apk.read_bytes()).hexdigest()
    vcs.ci_artifact_url_bytes[SUM_URL] = f"{recorded or sha}  app-debug.apk\n".encode()
    mgr = ReleaseManager(vcs)
    clock = {"t": 0.0}
    mgr._clock = lambda: clock["t"]

    def _sleep(s: float) -> None:
        clock["t"] += s

    mgr._sleep = _sleep
    return mgr, vcs, apk


def _run(mgr: ReleaseManager, apk: Path, *, timeout: int = 1800, repo: str = "o/drivelift", sha: str = SHA):
    return mgr.run_launch_smoke_test(
        artifact_path=apk, tag="v1.0.0-preview.50", smoke_command=CMD, timeout_seconds=timeout, repo=repo, merge_sha=sha
    )


def test_passes_when_the_job_opened_this_exact_apk(tmp_path: Path) -> None:
    mgr, vcs, apk = _setup(tmp_path, [[], [_job("running")], [_job()]])
    res = _run(mgr, apk)
    assert res.passed and res.status == "passed", res.detail
    assert "emulator" in res.detail and "matches the released file" in res.detail
    assert vcs.polls == 3
    assert vcs.ci_artifact_downloads == [SUM_URL]


def test_failed_job_fails_the_release(tmp_path: Path) -> None:
    mgr, _, apk = _setup(tmp_path, [[_job("failed")]])
    res = _run(mgr, apk)
    assert res.status == "failed" and "did not install and open" in res.detail


def test_job_on_another_commit_is_ignored_and_times_out(tmp_path: Path) -> None:
    mgr, _, apk = _setup(tmp_path, [[_job(sha="d" * 40)]])
    res = _run(mgr, apk, timeout=120)
    assert res.status == "unavailable" and "not found" in res.detail


def test_job_still_running_at_timeout_is_unavailable(tmp_path: Path) -> None:
    mgr, _, apk = _setup(tmp_path, [[_job("running")]])
    res = _run(mgr, apk, timeout=90)
    assert res.status == "unavailable" and "still running" in res.detail


def test_checksum_of_a_different_apk_fails(tmp_path: Path) -> None:
    mgr, _, apk = _setup(tmp_path, [[_job()]], recorded="e" * 64)
    res = _run(mgr, apk)
    assert res.status == "failed" and "different APK" in res.detail


def test_passed_job_without_a_checksum_fails(tmp_path: Path) -> None:
    mgr, _, apk = _setup(tmp_path, [[_job(with_sum=False)]])
    res = _run(mgr, apk)
    assert res.status == "failed" and "recorded no" in res.detail


@pytest.mark.parametrize(("repo", "sha"), [("", SHA), ("o/r", "")])
def test_missing_repo_or_commit_is_unavailable(tmp_path: Path, repo: str, sha: str) -> None:
    mgr, _, apk = _setup(tmp_path, [[_job()]])
    res = _run(mgr, apk, repo=repo, sha=sha)
    assert res.status == "unavailable"


def test_damaged_apk_fails_before_waiting_for_ci(tmp_path: Path) -> None:
    mgr, vcs, apk = _setup(tmp_path, [[_job()]])
    apk.write_bytes(b"not a zip")
    res = _run(mgr, apk)
    assert res.status == "failed"
    assert vcs.polls == 0


def test_verify_and_record_release_passes_repo_and_commit(tmp_path: Path) -> None:
    from nightshift.store import Store

    mgr, _, apk = _setup(tmp_path, [[_job()]])
    store = Store(tmp_path / "s.db")
    try:
        store.migrate()
        res = mgr.verify_and_record_release(
            store=store, repo="o/drivelift", tag="v1.0.0-preview.50", merge_sha=SHA,
            artifact_path=apk, smoke_command=CMD, timeout_seconds=600,
        )
        assert res.passed, res.detail
        assert store.get_release_verification("o/drivelift", "v1.0.0-preview.50")["smoke_status"] == "passed"
    finally:
        store.close()
