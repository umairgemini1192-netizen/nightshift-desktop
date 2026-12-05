from nightshift.engine.guardrails import build_guardrail_header


def test_header_forbids_running_gradle_on_this_machine() -> None:
    header = build_guardrail_header("feat/x")
    assert "NEVER run Gradle on this machine" in header
    assert "gradlew" in header
    assert "CI builds the app and runs the test suite" in header


def test_header_leaves_push_pr_and_merge_to_night_shift() -> None:
    header = build_guardrail_header("feat/x")
    assert "`feat/x`" in header
    assert "Night-Shift pushes the branch" in header
    assert "Do not push, open pull requests, merge or cut releases yourself" in header
    assert "push `feat/x`" not in header


def test_header_keeps_the_no_weakening_rule_and_appends_the_ui_contract() -> None:
    header = build_guardrail_header("feat/x", "UI CONTRACT: tokens only.")
    assert "never weaken, skip or delete one" in header
    assert header.endswith("UI CONTRACT: tokens only.\n\n")
    assert "UI CONTRACT" not in build_guardrail_header("feat/x")
