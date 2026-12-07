"""Per-project quick check jobs use the gate minimum duration, never by default.

Found live on 2026-12-07: DriveLift's android-ui-contract job is a small lint/contract check that
legitimately finishes in about 6 seconds, so the 15-second build minimum rejected its evidence and
parked phase 18. The owner approved treating that one job as a gate job (5-second minimum). Only
jobs a project lists explicitly get the shorter minimum; build jobs keep the build minimum.
"""

from __future__ import annotations

from pathlib import Path

from nightshift.engine.pipeline_evidence import DEFAULT_GATE_JOB_NAMES, CiJobCheck, validate_ci_evidence
from nightshift.engine.state_machine import ProjectConfig
from nightshift.store import Store

SHA = "a" * 40
JOBS = ["android-build", "android-ui-contract"]


def _project(**extra: object) -> ProjectConfig:
    data = {
        "id": "p",
        "repo": "owner/drivelift-android",
        "local_path": ".",
        "required_ci_jobs_json": '["android-build", "android-ui-contract"]',
    }
    data.update(extra)
    return ProjectConfig.from_dict(data)


def _observed(build_s: float, contract_s: float) -> list[CiJobCheck]:
    return [
        CiJobCheck(name="android-build", status="success", commit_sha=SHA, build_id="1", duration_seconds=build_s),
        CiJobCheck(name="android-ui-contract", status="success", commit_sha=SHA, build_id="2", duration_seconds=contract_s),
    ]


def _validate(project: ProjectConfig, observed: list[CiJobCheck]):
    return validate_ci_evidence(
        expected_commit_sha=SHA,
        required_jobs=project.required_ci_jobs,
        observed_jobs=observed,
        min_gate_duration_s=project.min_gate_duration_seconds,
        min_build_duration_s=project.min_build_duration_seconds,
        gate_job_names=project.gate_job_names(),
    )


def test_unlisted_quick_job_still_needs_the_build_minimum() -> None:
    project = _project()
    assert project.gate_ci_jobs == []
    assert project.gate_job_names() == DEFAULT_GATE_JOB_NAMES
    res = _validate(project, _observed(300.0, 5.8))
    assert not res.verified
    assert res.rejection_reason == "suspicious_zero_duration_check"


def test_listed_quick_job_uses_the_gate_minimum() -> None:
    project = _project(gate_ci_jobs_json='["android-ui-contract"]')
    assert project.gate_ci_jobs == ["android-ui-contract"]
    assert _validate(project, _observed(300.0, 5.8)).verified


def test_listed_job_below_the_gate_minimum_is_still_rejected() -> None:
    project = _project(gate_ci_jobs_json='["android-ui-contract"]')
    res = _validate(project, _observed(300.0, 1.0))
    assert not res.verified


def test_build_job_keeps_the_build_minimum() -> None:
    project = _project(gate_ci_jobs_json='["android-ui-contract"]')
    res = _validate(project, _observed(6.0, 5.8))
    assert not res.verified
    assert any("android-build" in d for d in res.details)


def test_bad_or_missing_value_means_no_extra_gate_jobs() -> None:
    assert _project(gate_ci_jobs_json="not json").gate_ci_jobs == []
    assert _project(gate_ci_jobs_json="").gate_ci_jobs == []
    assert _project(gate_ci_jobs=["android-ui-contract", " "]).gate_ci_jobs == ["android-ui-contract"]


def test_store_column_defaults_to_empty_and_round_trips(tmp_path: Path) -> None:
    store = Store(tmp_path / "s.db")
    try:
        store.migrate()
        store.create_project("p", "P", "owner/drivelift-android", str(tmp_path))
        row = store.get_project("p")
        assert row["gate_ci_jobs_json"] == "[]"
        row = store.update_project("p", gate_ci_jobs_json='["android-ui-contract"]')
        assert ProjectConfig.from_dict(row).gate_ci_jobs == ["android-ui-contract"]
    finally:
        store.close()
