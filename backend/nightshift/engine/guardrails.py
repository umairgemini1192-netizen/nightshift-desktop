"""The guardrail header that opens every coder prompt.

It tells the coding agent what the orchestrator does for it. The agent commits and pushes its
branch; when it cannot reach GitHub, Night-Shift pushes the commits and opens the pull request
(``deliver_local_work``). Night-Shift alone watches CI and merges. Builds and
test suites that need a heavy toolchain (Gradle above all) run in CI, never on the owner's machine:
a local Gradle run can take most of an hour, holds the agent while it runs, and keeps the idle
watchdog from firing because the build keeps using a little CPU.
"""

from __future__ import annotations


def build_guardrail_header(branch: str, ui_contract: str = "") -> str:
    header = (
        "CONTINUOUS ORCHESTRATOR GUARDRAILS:\n"
        f"- Isolated worktree on branch `{branch}`. Write code and tests here, commit, and push `{branch}`.\n"
        "- If GitHub is unreachable, commit locally and stop there: Night-Shift pushes the branch and opens "
        "or updates the pull request against `main`. Night-Shift watches CI and merges after CI passes; "
        "never merge or cut releases yourself.\n"
        "- NEVER run Gradle on this machine: no `gradlew`, `gradlew.bat`, `gradle`, or any build or test "
        "task that starts Gradle. CI builds the app and runs the test suite. Check your change by "
        "reading the code and the tests you wrote, and say in the commit message what CI must confirm.\n"
        "- Zero regressions: keep every existing test, check and gate; never weaken, skip or delete one.\n\n"
    )
    if ui_contract:
        header += f"{ui_contract}\n\n"
    return header
