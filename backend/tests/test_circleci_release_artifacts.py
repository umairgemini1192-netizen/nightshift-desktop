"""Release files for CircleCI-built projects, and the built-in APK package check.

Found live on 2026-12-07: DriveLift builds on CircleCI only (its GitHub Actions are billing-locked),
so a phase with release_after_merge could merge but never publish its APK. The release now uses
the APK that a passing required CircleCI job stored on the exact merge commit, and the built-in
"builtin:apk-check" smoke step checks the package is intact before the release counts as done.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from nightshift.engine.pipeline_evidence import CiArtifact, CiJobCheck
from nightshift.engine.release import ReleaseManager, check_apk_package
from nightshift.engine.vcs import FakeGitGh

SHA = "sha_merge_abc1234"


def _apk(*, manifest: bool = True, dex: str | None = "classes.dex") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if manifest:
            zf.writestr("AndroidManifest.xml", b"m")
        if dex:
            zf.writestr(dex, b"d")
    return buf.getvalue()


def _job(name: str, url: str, *, sha: str = SHA, status: str = "success", path: str = "out/app-debug.apk") -> CiJobCheck:
    return CiJobCheck(
        name=name,
        status=status,
        commit_sha=sha,
        build_id="77",
        duration_seconds=300.0,
        artifacts=[CiArtifact(path=path, size_bytes=10, build_id="77", url=url)],
    )


def _mgr() -> tuple[ReleaseManager, FakeGitGh]:
    vcs = FakeGitGh()
    return ReleaseManager(vcs), vcs


def test_uses_only_passing_required_jobs_on_the_merge_commit(tmp_path: Path) -> None:
    mgr, vcs = _mgr()
    good = "https://output.circle-artifacts.com/good/app-debug.apk"
    vcs.ci_artifact_url_bytes[good] = _apk()
    jobs = [
        _job("android-build", "https://x.circle-artifacts.com/other-sha.apk", sha="sha_other"),
        _job("android-build", "https://x.circle-artifacts.com/failed.apk", status="failed"),
        _job("lint-only", "https://x.circle-artifacts.com/not-required.apk"),
        _job("android-build", good),
    ]
    files, sums, ref = mgr.prepare_circleci_artifacts(
        jobs, merge_sha=SHA, required_jobs=["android-build"], work_tmp=tmp_path / "w", artifact_glob="*.apk"
    )
    assert [f.name for f in files] == ["app-debug.apk"]
    assert vcs.ci_artifact_downloads == [good]
    assert len(sums["app-debug.apk"]) == 64
    assert ref == "CircleCI android-build build 77"


def test_no_matching_artifact_fails_closed(tmp_path: Path) -> None:
    mgr, _ = _mgr()
    jobs = [_job("android-build", "https://x.circle-artifacts.com/report.html", path="reports/index.html")]
    with pytest.raises(RuntimeError, match="No CircleCI artifact matching"):
        mgr.prepare_circleci_artifacts(
            jobs, merge_sha=SHA, required_jobs=["android-build"], work_tmp=tmp_path / "w", artifact_glob="*.apk"
        )


def test_two_artifacts_with_the_same_name_are_refused(tmp_path: Path) -> None:
    mgr, vcs = _mgr()
    a = "https://x.circle-artifacts.com/a/app-debug.apk"
    b = "https://x.circle-artifacts.com/b/app-debug.apk"
    vcs.ci_artifact_url_bytes[a] = _apk()
    vcs.ci_artifact_url_bytes[b] = _apk()
    jobs = [_job("android-build", a), _job("android-ui-contract", b)]
    with pytest.raises(RuntimeError, match="refusing to guess"):
        mgr.prepare_circleci_artifacts(
            jobs,
            merge_sha=SHA,
            required_jobs=["android-build", "android-ui-contract"],
            work_tmp=tmp_path / "w",
            artifact_glob="*.apk",
        )


def test_ci_reference_requires_prepared_artifacts(tmp_path: Path) -> None:
    mgr, _ = _mgr()
    with pytest.raises(RuntimeError, match="needs the verified artifacts"):
        mgr.publish_verified_release(
            "o/r", tmp_path / "out", "t", merge_sha=SHA, ci_reference="CircleCI android-build build 1"
        )


def test_download_refuses_plain_http(tmp_path: Path) -> None:
    from nightshift.engine.vcs import SubprocessGitGh

    client = SubprocessGitGh(http_bytes_get=lambda *_a: b"x", circle_token="")
    with pytest.raises(RuntimeError, match="non-HTTPS"):
        client.download_ci_artifact("http://circle-artifacts.com/a.apk", tmp_path / "a.apk")
    assert client.download_ci_artifact("https://circle-artifacts.com/a.apk", tmp_path / "a.apk").read_bytes() == b"x"


@pytest.mark.parametrize("dex", ["classes.dex", "classes2.dex"])
def test_apk_check_passes_an_intact_package(tmp_path: Path, dex: str) -> None:
    apk = tmp_path / "app.apk"
    apk.write_bytes(_apk(dex=dex))
    res = check_apk_package(apk)
    assert res.passed and res.status == "passed"
    assert "phone test" in res.detail


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (_apk(manifest=False), "AndroidManifest.xml"),
        (_apk(dex=None), "classes.dex"),
        (b"not a zip at all", "not a readable Android package"),
    ],
)
def test_apk_check_fails_a_broken_package(tmp_path: Path, content: bytes, expected: str) -> None:
    apk = tmp_path / "app.apk"
    apk.write_bytes(content)
    res = check_apk_package(apk)
    assert not res.passed and res.status == "failed"
    assert expected in res.detail


def test_apk_check_rejects_non_apk_files(tmp_path: Path) -> None:
    f = tmp_path / "app.zip"
    f.write_bytes(_apk())
    assert check_apk_package(f).status == "failed"


def test_apk_check_is_a_builtin_smoke_alias(tmp_path: Path) -> None:
    mgr, _ = _mgr()
    apk = tmp_path / "app.apk"
    apk.write_bytes(_apk())
    res = mgr.run_launch_smoke_test(artifact_path=apk, tag="v1", smoke_command="builtin:apk-check")
    assert res.passed, res.detail
