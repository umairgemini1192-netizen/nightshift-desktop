import json

from nightshift.engine.pipeline_review import parse_and_validate_review_output


def _out(line):
    return json.dumps({"verdict": "CHANGES", "summary": "s", "findings": [
        {"priority": "P1", "kind": "defect", "file": "a.kt", "line": line, "message": "bad thing"}]})


def test_line_past_end_is_an_error_by_default(tmp_path):
    (tmp_path / "a.kt").write_text("x\n" * 52, encoding="utf-8")
    result = parse_and_validate_review_output(_out(98), worktree_dir=tmp_path, contract={})
    assert not result.valid and "only 52" in result.errors[0]


def test_clamped_line_keeps_the_finding(tmp_path):
    (tmp_path / "a.kt").write_text("x\n" * 52, encoding="utf-8")
    result = parse_and_validate_review_output(_out(98), worktree_dir=tmp_path, contract={}, clamp_stale_lines=True)
    assert result.valid and result.findings[0].line == 52
    assert "cited line 98" in result.findings[0].message


def test_missing_file_still_invalid_when_clamping(tmp_path):
    result = parse_and_validate_review_output(_out(5), worktree_dir=tmp_path, contract={}, clamp_stale_lines=True)
    assert not result.valid
