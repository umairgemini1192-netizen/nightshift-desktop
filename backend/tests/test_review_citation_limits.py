"""Reviewers are told how long each changed file is, so they cite lines that exist."""

from __future__ import annotations

from pathlib import Path

from nightshift.engine.pipeline_review import build_isolated_review_prompt, changed_file_line_counts

DIFF = """diff --git a/app/Boot.kt b/app/Boot.kt
--- a/app/Boot.kt
+++ b/app/Boot.kt
@@ -1,2 +1,3 @@
 a
+b
 c
diff --git a/gone.kt b/gone.kt
--- a/gone.kt
+++ /dev/null
"""


def test_line_counts_cover_changed_files_that_exist(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "Boot.kt").write_text("a\nb\nc\n")
    assert changed_file_line_counts(DIFF, tmp_path) == {"app/Boot.kt": 3}


def test_prompt_lists_the_limits_and_keeps_the_strict_rules() -> None:
    prompt = build_isolated_review_prompt(
        contract_canonical_json="{}",
        raw_diff=DIFF,
        file_line_counts={"app/Boot.kt": 52},
    )
    assert "app/Boot.kt: 52 lines" in prompt
    assert "not positions inside the diff" in prompt
    assert "exact 'file' and 1-based 'line' that exists" in prompt


def test_prompt_without_limits_is_unchanged() -> None:
    prompt = build_isolated_review_prompt(contract_canonical_json="{}", raw_diff=DIFF)
    assert "CITATION LIMITS" not in prompt
