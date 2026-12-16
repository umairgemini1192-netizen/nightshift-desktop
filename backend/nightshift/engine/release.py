"""Post-merge build watcher, artifact download, SHA256SUMS, GitHub release publisher,
mandatory post-release launch/smoke test, and one-click rollback (BLUEPRINT 5, AGENT_PIPELINE §9.3).
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import shlex
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from nightshift.engine.vcs import GitGhClient
from nightshift.runners.base import run_subprocess_with_timeout

_CHECKSUM_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
DESKTOP_SELFTEST_SMOKE = "nightshift-desktop-selftest"
DESKTOP_SELFTEST_SMOKE_ALIASES = frozenset({DESKTOP_SELFTEST_SMOKE, "builtin:desktop-zip-selftest"})
# Static Android package check, run on every released APK *in addition to* the configured
# install/launch smoke test (AGENT_PIPELINE §9.3). It never substitutes for that launch test.
APK_PACKAGE_CHECK = "apk-package-check"
# Launch test run by a CI job on the merge commit, e.g. "circleci-launch:android-launch-smoke": the job
# installs and opens the exact APK on an emulator and stores its SHA-256 as launch-smoke/launched-apk.sha256.
CIRCLECI_LAUNCH_PREFIX = "circleci-launch:"
LAUNCHED_APK_CHECKSUM_NAME = "launched-apk.sha256"
_CI_FAILED_STATES = frozenset({"failed", "failure", "canceled", "cancelled", "error", "infrastructure_fail", "timedout", "skipped"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def check_apk_package(apk_path: Path, *, command: str = APK_PACKAGE_CHECK) -> SmokeTestResult:
    """Check that an APK is an intact Android package: valid archive, manifest and compiled code."""
    if apk_path.suffix.lower() != ".apk":
        return SmokeTestResult(
            passed=False,
            status="failed",
            detail=f"APK check expected an .apk file, got '{apk_path.name}'.",
            command=command,
        )
    try:
        with zipfile.ZipFile(apk_path, "r") as zf:
            bad = zf.testzip()
            names = set(zf.namelist())
    except (zipfile.BadZipFile, OSError) as exc:
        return SmokeTestResult(
            passed=False,
            status="failed",
            detail=f"'{apk_path.name}' is not a readable Android package: {exc}",
            command=command,
        )
    if bad is not None:
        return SmokeTestResult(
            passed=False,
            status="failed",
            detail=f"'{apk_path.name}' is damaged: entry '{bad}' fails its checksum.",
            command=command,
        )
    missing = []
    if "AndroidManifest.xml" not in names:
        missing.append("AndroidManifest.xml")
    if not any(re.fullmatch(r"classes\d*\.dex", n) for n in names):
        missing.append("classes.dex")
    if missing:
        return SmokeTestResult(
            passed=False,
            status="failed",
            detail=f"'{apk_path.name}' is missing {', '.join(missing)}.",
            command=command,
        )
    return SmokeTestResult(
        passed=True,
        status="passed",
        detail=f"'{apk_path.name}' is an intact Android package with a manifest and compiled code.",
        command=command,
        verified_at=_utc_now(),
    )


def compute_sha256(file_path: Path) -> str:
    """Compute hex-encoded SHA-256 checksum of a file."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``<sha256>  <filename>`` lines from ``SHA256SUMS.txt``."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _CHECKSUM_LINE_RE.match(line)
        if m:
            out[m.group(2).strip()] = m.group(1).lower()
    return out


@dataclass(frozen=True)
class SmokeTestResult:
    """Result of mandatory post-release launch/smoke verification (Amendment H)."""

    passed: bool
    status: str  # "passed" | "failed" | "unavailable"
    detail: str
    command: str = ""
    verified_at: str | None = None


@dataclass(frozen=True)
class RollbackResult:
    """Result of one-click release rollback (Amendment H)."""

    ok: bool
    faulty_tag: str
    restored_tag: str | None = None
    restored_files: list[str] = field(default_factory=list)
    revert_pr_created: bool = False
    detail: str = ""


# Signature for injectable smoke runner (for offline deterministic tests):
# (command_str, artifact_path, tag, timeout_seconds) -> SmokeTestResult
SmokeRunnerFn = Callable[[str, Path, str, int], SmokeTestResult]


class ReleaseManager:
    """Orchestrates post-merge artifact download, verification, release creation, smoke test, and rollback."""

    def __init__(
        self,
        vcs: GitGhClient,
        *,
        smoke_runner: SmokeRunnerFn | None = None,
    ) -> None:
        self.vcs = vcs
        self._smoke_runner = smoke_runner
        self.ci_poll_seconds: float = 30.0
        self._clock: Callable[[], float] = time.monotonic
        self._sleep: Callable[[float], None] = time.sleep

    def prepare_verified_artifacts(
        self,
        repo: str,
        run_id: int,
        work_tmp: Path,
        *,
        artifact_glob: str = "*.apk",
    ) -> tuple[list[Path], dict[str, str]]:
        """Download artifacts from a verified workflow run, filter by glob, and compute SHA-256 checksums."""
        if work_tmp.exists():
            shutil.rmtree(work_tmp, ignore_errors=True)
        work_tmp.mkdir(parents=True, exist_ok=True)

        downloaded_files = self.vcs.download_run_artifact(repo, run_id, work_tmp)
        effective_glob = artifact_glob.strip() if artifact_glob else "*"
        matching_artifacts: list[Path] = []
        for f in downloaded_files:
            if f.name == "SHA256SUMS.txt":
                continue
            if fnmatch.fnmatch(f.name, effective_glob) or fnmatch.fnmatch(str(f), effective_glob):
                matching_artifacts.append(f)

        if not matching_artifacts:
            # Fallback: if glob didn't match nested paths, check all files
            matching_artifacts = [
                f
                for f in work_tmp.rglob("*")
                if f.is_file() and f.name != "SHA256SUMS.txt" and fnmatch.fnmatch(f.name, effective_glob)
            ]

        if not matching_artifacts:
            raise RuntimeError(f"No artifact matching glob '{effective_glob}' found in workflow run {run_id}")

        checksums = {art.name: compute_sha256(art) for art in matching_artifacts}
        return matching_artifacts, checksums

    def prepare_circleci_artifacts(
        self,
        observed_jobs: list[Any],
        *,
        merge_sha: str,
        required_jobs: list[str],
        work_tmp: Path,
        artifact_glob: str = "*.apk",
    ) -> tuple[list[Path], dict[str, str], str]:
        """Download release files from CircleCI jobs that passed on the exact merge commit.

        Only jobs named in ``required_jobs`` that report ``success`` on ``merge_sha`` are used, so a
        release can never be built from another commit or from a failed build. Returns
        (files, checksums, ci_reference) where ``ci_reference`` names the producing CircleCI build(s).
        """
        if not merge_sha:
            raise RuntimeError("Merged commit SHA is required to release from CircleCI artifacts")
        if work_tmp.exists():
            shutil.rmtree(work_tmp, ignore_errors=True)
        work_tmp.mkdir(parents=True, exist_ok=True)
        effective_glob = artifact_glob.strip() if artifact_glob else "*"
        required = {str(j) for j in required_jobs}
        files: list[Path] = []
        refs: list[str] = []
        seen: set[str] = set()
        for job in observed_jobs:
            name = str(getattr(job, "name", "") or "")
            if name not in required:
                continue
            if str(getattr(job, "commit_sha", "") or "") != merge_sha:
                continue
            if str(getattr(job, "status", "") or "") != "success":
                continue
            for art in getattr(job, "artifacts", None) or []:
                art_path = str(getattr(art, "path", "") or "")
                url = str(getattr(art, "url", "") or "")
                base = art_path.replace("\\", "/").rsplit("/", 1)[-1]
                if not base or not url or base == "SHA256SUMS.txt":
                    continue
                if not (fnmatch.fnmatch(base, effective_glob) or fnmatch.fnmatch(art_path, effective_glob)):
                    continue
                if base in seen:
                    raise RuntimeError(
                        f"Two CircleCI artifacts are both named '{base}'; refusing to guess which one to release"
                    )
                seen.add(base)
                files.append(self.vcs.download_ci_artifact(url, work_tmp / base))
                build_id = str(getattr(art, "build_id", "") or getattr(job, "build_id", "") or "")
                ref = f"CircleCI {name}" + (f" build {build_id}" if build_id else "")
                if ref not in refs:
                    refs.append(ref)
        if not files:
            raise RuntimeError(
                f"No CircleCI artifact matching '{effective_glob}' from a passing required job on {merge_sha[:7]}"
            )
        checksums = {f.name: compute_sha256(f) for f in files}
        return files, checksums, ", ".join(refs)

    def publish_verified_release(
        self,
        repo: str,
        output_dir: Path,
        title_note: str,
        *,
        merge_sha: str,
        workflow_name: str = "Android build",
        artifact_glob: str = "*.apk",
        tag_prefix: str = "v1.0.0-preview.",
        temp_dir: Path | None = None,
        run_id: int | None = None,
        prepared_artifacts: list[Path] | None = None,
        ci_reference: str = "",
    ) -> tuple[str, list[Path]]:
        """Watch post-merge build, download artifacts, compute SHA256, create release, copy to output_dir.

        ``ci_reference`` marks artifacts that were already verified and downloaded from another CI
        (CircleCI); the GitHub Actions watch is then skipped and the reference goes in the notes.

        Returns (tag, list_of_published_files). Never overwrites an existing release tag or asset.
        """
        if ci_reference and prepared_artifacts is None:
            raise RuntimeError("A CI reference needs the verified artifacts it refers to")
        # 1. Watch main build workflow
        if run_id is None and not ci_reference:
            ok, msg, run_id = self.vcs.watch_workflow_run(
                repo, branch="main", workflow=workflow_name, timeout_seconds=3600, commit_sha=merge_sha
            )
            if not ok or run_id is None:
                raise RuntimeError(f"Main workflow '{workflow_name}' failed or not found: {msg}")

        # 2. Download artifacts (or reuse already-prepared artifacts from release reconciliation)
        work_tmp = temp_dir or (output_dir / "temp_download")
        if prepared_artifacts is not None:
            work_tmp.mkdir(parents=True, exist_ok=True)
            matching_artifacts = list(prepared_artifacts)
            if not matching_artifacts:
                raise RuntimeError(f"No artifact matching glob '{artifact_glob}' found in workflow run {run_id}")
            checksums = {art.name: compute_sha256(art) for art in matching_artifacts}
        else:
            matching_artifacts, checksums = self.prepare_verified_artifacts(
                repo,
                run_id,
                work_tmp,
                artifact_glob=artifact_glob,
            )

        # 3. Create next release tag (never overwrite an existing tag)
        tag = self.vcs.next_preview_tag(repo, tag_prefix=tag_prefix)

        # 4. Generate SHA256SUMS.txt
        sums_path = work_tmp / "SHA256SUMS.txt"
        sums_lines: list[str] = []
        for art in matching_artifacts:
            sha = checksums[art.name]
            sums_lines.append(f"{sha}  {art.name}")
        sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

        # 5. Create GitHub Release (embed merge_sha marker for durable reconciliation, AGENT_PIPELINE §4)
        release_files = matching_artifacts + [sums_path]
        title = f"{repo.split('/')[-1]} {tag}"
        notes = (
            f"Continuous Auto-Build: {title_note}\n"
            f"Main CI run: {ci_reference or run_id}\n"
            f"<!-- nightshift-merge-sha: {merge_sha} -->\n\n"
            f"Checksums:\n```\n" + "\n".join(sums_lines) + "\n```"
        )
        rel_ok, rel_msg = self.vcs.create_github_release(repo, tag, title, notes, release_files, prerelease=True)
        if not rel_ok:
            raise RuntimeError(f"GitHub release creation failed: {rel_msg}")

        # 6. Copy artifacts and checksums to project output directory
        output_dir.mkdir(parents=True, exist_ok=True)
        copied_files: list[Path] = []
        for art in matching_artifacts:
            dest_art = output_dir / art.name
            shutil.copy2(art, dest_art)
            copied_files.append(dest_art)

        dest_sums = output_dir / f"{tag}-SHA256SUMS.txt"
        shutil.copy2(sums_path, dest_sums)
        copied_files.append(dest_sums)

        # Cleanup temp dir if created inside output_dir
        if temp_dir is None:
            shutil.rmtree(work_tmp, ignore_errors=True)

        return tag, copied_files

    # ------------------------------------------------------------------
    # Mandatory post-release launch / smoke test (Amendment H / §9.3)
    # ------------------------------------------------------------------

    def run_launch_smoke_test(
        self,
        *,
        artifact_path: Path,
        tag: str,
        smoke_command: str,
        timeout_seconds: int = 120,
        repo: str = "",
        merge_sha: str = "",
    ) -> SmokeTestResult:
        """Execute the configured runtime launch/smoke test on the published artifact.

        Fail-closed: returns ``status='unavailable'`` if ``smoke_command`` is empty or
        the required executable/emulator is missing; returns ``status='failed'`` if the
        launch/smoke check fails.
        """
        cmd_spec = (smoke_command or "").strip()
        # A damaged APK fails before anything else; an intact one still needs the launch test below.
        if artifact_path.suffix.lower() == ".apk" and artifact_path.is_file():
            package = check_apk_package(artifact_path.resolve(), command=cmd_spec or APK_PACKAGE_CHECK)
            if not package.passed:
                return package
        if not cmd_spec:
            return SmokeTestResult(
                passed=False,
                status="unavailable",
                detail="No post-release launch/smoke test procedure is configured for this project.",
                command="",
            )

        resolved_artifact = artifact_path.resolve()
        if not resolved_artifact.exists() or not resolved_artifact.is_file():
            return SmokeTestResult(
                passed=False,
                status="unavailable",
                detail=f"Release artifact '{resolved_artifact}' is missing and cannot be smoke-tested.",
                command=cmd_spec,
            )

        if cmd_spec.startswith(CIRCLECI_LAUNCH_PREFIX):
            return self._run_circleci_launch_job(
                cmd_spec,
                job_name=cmd_spec[len(CIRCLECI_LAUNCH_PREFIX):].strip(),
                repo=repo,
                merge_sha=merge_sha,
                artifact_path=resolved_artifact,
                timeout_seconds=timeout_seconds,
            )

        if self._smoke_runner is not None:
            return self._smoke_runner(cmd_spec, resolved_artifact, tag, timeout_seconds)

        # Built-in Night-Shift Desktop zip smoke test (AGENT_PIPELINE §9.3)
        if cmd_spec in DESKTOP_SELFTEST_SMOKE_ALIASES:
            return self._run_desktop_zip_selftest(resolved_artifact, timeout_seconds=timeout_seconds)

        # Custom configured launch/smoke command (parsed as argv, never shell=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="nightshift-smoke-"))
        try:
            output_file = tmp_dir / "smoke-result.txt"
            extract_dir = tmp_dir / "extracted"
            if resolved_artifact.suffix.lower() == ".zip":
                extract_dir.mkdir(parents=True, exist_ok=True)
                try:
                    with zipfile.ZipFile(resolved_artifact, "r") as zf:
                        zf.extractall(extract_dir)
                except Exception as exc:
                    return SmokeTestResult(
                        passed=False,
                        status="failed",
                        detail=f"Could not extract release archive '{resolved_artifact.name}': {exc}",
                        command=cmd_spec,
                    )

            try:
                raw_argv = shlex.split(cmd_spec, posix=False)
            except ValueError as exc:
                return SmokeTestResult(
                    passed=False,
                    status="unavailable",
                    detail=f"Invalid smoke_command syntax: {exc}",
                    command=cmd_spec,
                )
            if not raw_argv:
                return SmokeTestResult(
                    passed=False,
                    status="unavailable",
                    detail="Empty smoke_command after parsing.",
                    command=cmd_spec,
                )

            substitutions = {
                "{artifact}": str(resolved_artifact),
                "{extract_dir}": str(extract_dir),
                "{output_file}": str(output_file),
                "{tag}": tag,
            }
            argv: list[str] = []
            for tok in raw_argv:
                clean = tok.strip('"') if len(tok) >= 2 and tok[0] == tok[-1] == '"' else tok
                for k, v in substitutions.items():
                    clean = clean.replace(k, v)
                argv.append(clean)

            rc, out, err, timed_out = run_subprocess_with_timeout(
                argv,
                cwd=tmp_dir,
                timeout_seconds=timeout_seconds,
            )
            if rc in (127, -1) and "Executable not found" in (err or ""):
                return SmokeTestResult(
                    passed=False,
                    status="unavailable",
                    detail=f"Smoke test runner executable not found: {err}",
                    command=cmd_spec,
                )
            if timed_out:
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"Post-release smoke test timed out after {timeout_seconds}s.",
                    command=cmd_spec,
                )
            if rc != 0:
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"Post-release smoke test exited with code {rc}: {(err or out)[:300]}",
                    command=cmd_spec,
                )
            return SmokeTestResult(
                passed=True,
                status="passed",
                detail=f"Post-release smoke test passed: {(out or 'OK')[:200]}",
                command=cmd_spec,
                verified_at=_utc_now(),
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _run_desktop_zip_selftest(self, zip_path: Path, *, timeout_seconds: int = 120) -> SmokeTestResult:
        """Extract NightShift-windows.zip to a clean temp dir and run NightShift.exe --self-test."""
        tmp_dir = Path(tempfile.mkdtemp(prefix="nightshift-desktop-smoke-"))
        try:
            extract_dir = tmp_dir / "app"
            extract_dir.mkdir(parents=True, exist_ok=True)
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(extract_dir)
            except Exception as exc:
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"Failed to extract {zip_path.name}: {exc}",
                    command=DESKTOP_SELFTEST_SMOKE,
                )

            exe_candidates = list(extract_dir.rglob("NightShift.exe"))
            if not exe_candidates:
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"NightShift.exe not found inside extracted {zip_path.name}.",
                    command=DESKTOP_SELFTEST_SMOKE,
                )
            exe_path = exe_candidates[0]
            result_file = tmp_dir / "selftest-result.txt"
            rc, out, err, timed_out = run_subprocess_with_timeout(
                [str(exe_path), "--self-test", "--self-test-output", str(result_file)],
                cwd=exe_path.parent,
                timeout_seconds=timeout_seconds,
            )
            if timed_out:
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"NightShift.exe --self-test timed out after {timeout_seconds}s.",
                    command=DESKTOP_SELFTEST_SMOKE,
                )
            if rc != 0:
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"NightShift.exe --self-test exited with code {rc}: {(err or out)[:200]}",
                    command=DESKTOP_SELFTEST_SMOKE,
                )
            if not result_file.exists():
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail="NightShift.exe --self-test wrote no result file.",
                    command=DESKTOP_SELFTEST_SMOKE,
                )
            trimmed = result_file.read_text(encoding="utf-8", errors="replace").strip()
            if trimmed != "OK":
                return SmokeTestResult(
                    passed=False,
                    status="failed",
                    detail=f"NightShift.exe --self-test reported unexpected result: '{trimmed}'.",
                    command=DESKTOP_SELFTEST_SMOKE,
                )
            return SmokeTestResult(
                passed=True,
                status="passed",
                detail="NightShift.exe --self-test passed with OK.",
                command=DESKTOP_SELFTEST_SMOKE,
                verified_at=_utc_now(),
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _run_circleci_launch_job(
        self,
        cmd_spec: str,
        *,
        job_name: str,
        repo: str,
        merge_sha: str,
        artifact_path: Path,
        timeout_seconds: int,
    ) -> SmokeTestResult:
        """Use a CI job that installed and opened this exact APK on an emulator as the launch test.

        Passes only when the named job succeeded on ``merge_sha`` and the APK checksum it recorded matches
        the released file byte for byte; anything else fails closed.
        """
        def _result(passed: bool, status: str, detail: str) -> SmokeTestResult:
            return SmokeTestResult(
                passed=passed,
                status=status,
                detail=detail,
                command=cmd_spec,
                verified_at=_utc_now() if passed else None,
            )

        if not job_name:
            return _result(False, "unavailable", "No CI launch job named in the smoke command.")
        if not repo or not merge_sha:
            return _result(False, "unavailable", "The CI launch test needs the repository and merged commit.")
        expected = compute_sha256(artifact_path)
        start = self._clock()
        job = None
        while True:
            try:
                observed = self.vcs.get_commit_ci_checks(repo, merge_sha, branch="main")
            except Exception:  # transient API error: keep waiting until the timeout
                observed = []
            matches = [j for j in observed if j.name == job_name and j.commit_sha == merge_sha]
            job = matches[-1] if matches else None
            status = str(getattr(job, "status", "") or "") if job else ""
            if status == "success":
                break
            if status in _CI_FAILED_STATES:
                return _result(
                    False,
                    "failed",
                    f"Launch test job '{job_name}' {status} on {merge_sha[:7]}: the app did not install and open cleanly.",
                )
            if self._clock() - start >= timeout_seconds:
                state = f"still {status}" if status else "not found"
                return _result(
                    False,
                    "unavailable",
                    f"Launch test job '{job_name}' is {state} on {merge_sha[:7]} after {int(timeout_seconds)}s.",
                )
            self._sleep(self.ci_poll_seconds)

        checksum_art = next(
            (
                a for a in (getattr(job, "artifacts", None) or [])
                if str(getattr(a, "path", "") or "").replace("\\", "/").rsplit("/", 1)[-1] == LAUNCHED_APK_CHECKSUM_NAME
                and str(getattr(a, "url", "") or "")
            ),
            None,
        )
        if checksum_art is None:
            return _result(
                False,
                "failed",
                f"Launch test job '{job_name}' passed but recorded no {LAUNCHED_APK_CHECKSUM_NAME}, so the tested APK is unknown.",
            )
        tmp_dir = Path(tempfile.mkdtemp(prefix="nightshift-launch-"))
        try:
            try:
                local = self.vcs.download_ci_artifact(str(checksum_art.url), tmp_dir / LAUNCHED_APK_CHECKSUM_NAME)
                text = local.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                return _result(False, "unavailable", f"Could not read the launch test's APK checksum: {exc}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        m = re.search(r"\b([0-9a-fA-F]{64})\b", text)
        if not m:
            return _result(False, "failed", f"The launch test's {LAUNCHED_APK_CHECKSUM_NAME} holds no SHA-256.")
        if m.group(1).lower() != expected.lower():
            return _result(
                False,
                "failed",
                f"The launch test opened a different APK ({m.group(1)[:12]}) than the one released ({expected[:12]}).",
            )
        build = str(getattr(job, "build_id", "") or "")
        return _result(
            True,
            "passed",
            f"Installed and opened on an Android emulator by CI job '{job_name}'"
            + (f" (build {build})" if build else "")
            + f" on {merge_sha[:7]}; the tested APK matches the released file.",
        )

    def verify_and_record_release(
        self,
        *,
        store: Any,
        repo: str,
        tag: str,
        merge_sha: str,
        artifact_path: Path,
        smoke_command: str,
        task_id: str | None = None,
        contract_sha256: str | None = None,
        timeout_seconds: int = 120,
    ) -> SmokeTestResult:
        """Run mandatory post-release smoke test and persist ``release_verifications`` + ``evidence_records``."""
        existing = store.get_release_verification(repo, tag)
        if existing and str(existing.get("smoke_status") or "") == "rolled_back":
            return SmokeTestResult(
                passed=False,
                status="rolled_back",
                detail=f"Release {tag} was already rolled back and will not be re-verified.",
                command=smoke_command or "",
            )

        artifact_sha = compute_sha256(artifact_path) if artifact_path.exists() else ""
        prev_good = store.get_latest_good_release(repo, exclude_tag=tag)
        previous_good_tag = str(prev_good["tag"]) if prev_good else None

        res = self.run_launch_smoke_test(
            artifact_path=artifact_path,
            tag=tag,
            smoke_command=smoke_command,
            timeout_seconds=timeout_seconds,
            repo=repo,
            merge_sha=merge_sha,
        )

        db_status = "passed" if res.passed else ("failed" if res.status == "failed" else "pending")
        store.record_release_verification(
            tag=tag,
            task_id=task_id,
            repo=repo,
            merge_sha=merge_sha,
            previous_good_tag=previous_good_tag,
            artifact_sha256=artifact_sha,
            smoke_command=smoke_command or "",
            smoke_status=db_status,
            smoke_detail=res.detail,
            verified_at=res.verified_at if res.passed else None,
        )

        if task_id and contract_sha256:
            store.record_evidence(
                task_id=task_id,
                contract_sha256=contract_sha256,
                commit_sha=merge_sha,
                kind="smoke_test",
                source=f"release:{tag}",
                artifact_paths=[str(artifact_path.name)],
                metadata={
                    "tag": tag,
                    "smoke_command": smoke_command,
                    "smoke_status": res.status,
                    "artifact_sha256": artifact_sha,
                    "previous_good_tag": previous_good_tag,
                },
                verified=res.passed,
                rejection_reason="" if res.passed else f"smoke_test_{res.status}",
            )

        return res

    # ------------------------------------------------------------------
    # One-click rollback (Amendment H / §9.3)
    # ------------------------------------------------------------------

    def rollback_release(
        self,
        *,
        store: Any,
        repo: str,
        faulty_tag: str,
        output_dir: Path,
        open_revert_pr: bool = False,
        local_repo: Path | None = None,
    ) -> RollbackResult:
        """Roll back a faulty release to ``previous_good_tag`` without deleting history or overwriting tags.

        Steps (AGENT_PIPELINE §9.3):
        1. Look up ``faulty_tag`` and its ``previous_good_tag`` in ``release_verifications``.
        2. Append a superseded warning to ``faulty_tag``'s GitHub release notes.
        3. Restore ``previous_good_tag``'s verified artifact(s) + ``SHA256SUMS.txt`` into ``output_dir``
           and verify SHA-256 checksums.
        4. Optionally open a revert PR on ``main`` for the faulty ``merge_sha``.
        5. Mark ``faulty_tag`` as ``rolled_back`` in ``release_verifications``.
        """
        faulty = store.get_release_verification(repo, faulty_tag)
        if faulty is None:
            return RollbackResult(
                ok=False,
                faulty_tag=faulty_tag,
                detail=f"Release verification record not found for {repo} tag '{faulty_tag}'.",
            )
        if str(faulty.get("smoke_status") or "") == "rolled_back":
            return RollbackResult(
                ok=False,
                faulty_tag=faulty_tag,
                restored_tag=str(faulty.get("previous_good_tag") or "").strip() or None,
                detail=f"Release '{faulty_tag}' for {repo} was already rolled back.",
            )

        prev_tag = str(faulty.get("previous_good_tag") or "").strip()
        if not prev_tag:
            prev_row = store.get_latest_good_release(repo, exclude_tag=faulty_tag)
            prev_tag = str(prev_row["tag"]) if prev_row else ""
        if not prev_tag:
            return RollbackResult(
                ok=False,
                faulty_tag=faulty_tag,
                detail=f"No previous known-good release recorded for {repo}; cannot roll back '{faulty_tag}'.",
            )

        prev_rec = store.get_release_verification(repo, prev_tag)
        expected_prev_sha = str((prev_rec or {}).get("artifact_sha256") or "").lower()
        if prev_rec is None or str(prev_rec.get("smoke_status") or "") != "passed" or not expected_prev_sha:
            return RollbackResult(
                ok=False,
                faulty_tag=faulty_tag,
                restored_tag=prev_tag,
                detail=(
                    f"Previous release '{prev_tag}' for {repo} is not a verified passed release "
                    f"with a recorded checksum; refusing unverified rollback."
                ),
            )

        # 1. Append superseded warning to faulty release notes (never delete tags/history)
        warning_text = (
            f"> **SUPERSEDED / ROLLED BACK**: Release `{faulty_tag}` failed post-release verification "
            f"and was rolled back to `{prev_tag}` at {_utc_now()}."
        )
        warn_ok, warn_msg = self.vcs.append_release_warning(repo, faulty_tag, warning_text)
        if not warn_ok:
            return RollbackResult(
                ok=False,
                faulty_tag=faulty_tag,
                restored_tag=prev_tag,
                detail=f"Could not append superseded warning to {faulty_tag}: {warn_msg}",
            )

        # 2. Download & verify previous_good_tag assets + SHA256SUMS.txt
        tmp_restore = Path(tempfile.mkdtemp(prefix="nightshift-rollback-"))
        restored_files: list[str] = []
        try:
            downloaded = self.vcs.download_release_assets(repo, prev_tag, tmp_restore)
            sums_file = next((p for p in downloaded if p.name == "SHA256SUMS.txt"), None)
            if sums_file is None:
                return RollbackResult(
                    ok=False,
                    faulty_tag=faulty_tag,
                    restored_tag=prev_tag,
                    detail=f"Previous good release '{prev_tag}' is missing SHA256SUMS.txt; refusing unverified restore.",
                )
            recorded_sums = parse_sha256sums(sums_file.read_text(encoding="utf-8", errors="replace"))
            artifacts = [p for p in downloaded if p.name != "SHA256SUMS.txt"]
            if not artifacts:
                return RollbackResult(
                    ok=False,
                    faulty_tag=faulty_tag,
                    restored_tag=prev_tag,
                    detail=f"Previous good release '{prev_tag}' has no downloadable artifacts.",
                )

            matched_prev_sha = False
            for art in artifacts:
                actual_sha = compute_sha256(art).lower()
                exp_sum = recorded_sums.get(art.name)
                if not exp_sum or actual_sha != exp_sum:
                    return RollbackResult(
                        ok=False,
                        faulty_tag=faulty_tag,
                        restored_tag=prev_tag,
                        detail=f"Checksum mismatch restoring '{art.name}' from '{prev_tag}'.",
                    )
                if expected_prev_sha and actual_sha == expected_prev_sha:
                    matched_prev_sha = True

            if expected_prev_sha and not matched_prev_sha:
                return RollbackResult(
                    ok=False,
                    faulty_tag=faulty_tag,
                    restored_tag=prev_tag,
                    detail=f"Downloaded assets from '{prev_tag}' do not match recorded artifact_sha256.",
                )

            output_dir.mkdir(parents=True, exist_ok=True)
            for art in artifacts:
                dest = output_dir / art.name
                shutil.copy2(art, dest)
                restored_files.append(dest.name)
            dest_sums = output_dir / f"{prev_tag}-SHA256SUMS.txt"
            shutil.copy2(sums_file, dest_sums)
            restored_files.append(dest_sums.name)
        finally:
            shutil.rmtree(tmp_restore, ignore_errors=True)

        # 3. Optionally open a revert PR on main for the faulty merge_sha (left open for review & MergeGate)
        revert_created = False
        if open_revert_pr and local_repo is not None and faulty.get("merge_sha"):
            rev_ok, rev_msg = self.vcs.open_revert_pr(repo, local_repo, str(faulty["merge_sha"]))
            if not rev_ok:
                return RollbackResult(
                    ok=False,
                    faulty_tag=faulty_tag,
                    restored_tag=prev_tag,
                    restored_files=restored_files,
                    revert_pr_created=False,
                    detail=f"Restored {prev_tag}, but revert PR failed: {rev_msg}",
                )
            revert_created = True

        # 4. Update release_verifications record (and associated blocked task if applicable)
        store.update_release_verification(
            repo,
            faulty_tag,
            smoke_status="rolled_back",
            rolled_back_at=_utc_now(),
        )
        linked_task_id = str(faulty.get("task_id") or "").strip()
        linked_task = None
        if linked_task_id and hasattr(store, "get_task") and hasattr(store, "update_task_fields"):
            linked_task = store.get_task(linked_task_id)
            if (
                linked_task
                and linked_task.get("status") == "BLOCKED"
                and str(linked_task.get("release_tag") or "") == faulty_tag
                and str(linked_task.get("block_reason") or "") == "smoke_test_failed"
            ):
                store.update_task_fields(
                    linked_task_id,
                    block_reason="release_rolled_back",
                    block_detail=f"Release {faulty_tag} was rolled back to verified release {prev_tag}.",
                    next_step=f"Ship a new fix and release tag (previous good release {prev_tag} restored).",
                )
        if linked_task_id and hasattr(store, "record_pipeline_ledger"):
            from nightshift.engine.pipeline_economics import PipelineEconomics

            PipelineEconomics(store).record_task_terminal_outcome(
                task_id=linked_task_id,
                outcome="reverted",
                risk_class=str((linked_task or {}).get("risk_class") or "business_logic"),
            )

        revert_note = " Revert PR opened for review." if revert_created else ""
        return RollbackResult(
            ok=True,
            faulty_tag=faulty_tag,
            restored_tag=prev_tag,
            restored_files=restored_files,
            revert_pr_created=revert_created,
            detail=f"Rolled back {faulty_tag} to verified release {prev_tag} ({len(restored_files)} files restored).{revert_note}",
        )
