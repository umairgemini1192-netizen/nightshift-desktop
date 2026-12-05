#!/usr/bin/env python3
"""Initialise lessons in a repository. Standard library only; no Night-Shift database required.

Usage: python init_lessons.py TARGET_REPO [--repo OWNER/REPO]
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRY_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
PLACEHOLDER = "`<owner>/<repo>` (replace when you copy this into `.ai/LESSONS_SNAPSHOT.md`)"


def startup_rule() -> str:
    text = (HERE / "STARTUP_RULE.md").read_text(encoding="utf-8")
    match = re.search(r"```text\n(.*?)\n```", text, re.S)
    if not match:
        raise SystemExit("STARTUP_RULE.md has no rule block")
    return match.group(1).strip()


def init(target: Path, repo: str | None) -> list[str]:
    changes: list[str] = []
    ai_dir = target / ".ai"
    ai_dir.mkdir(parents=True, exist_ok=True)
    snapshot = (HERE / "LESSONS_SNAPSHOT.md").read_text(encoding="utf-8")
    if repo:
        snapshot = snapshot.replace(PLACEHOLDER, repo)
    dest = ai_dir / "LESSONS_SNAPSHOT.md"
    if not dest.exists() or dest.read_text(encoding="utf-8") != snapshot:
        dest.write_text(snapshot, encoding="utf-8", newline="\n")
        changes.append(".ai/LESSONS_SNAPSHOT.md")
    rule = startup_rule()
    entries = [target / n for n in ENTRY_FILES if (target / n).exists()] or [target / "AGENTS.md"]
    for entry in entries:
        existing = entry.read_text(encoding="utf-8") if entry.exists() else ""
        if rule in existing:
            continue
        if existing and not existing.endswith("\n"):
            existing += "\n"
        joined = existing + ("\n" if existing else "") + rule + "\n"
        entry.write_text(joined, encoding="utf-8", newline="\n")
        changes.append(entry.name)
    return changes


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("target")
    parser.add_argument("--repo")
    args = parser.parse_args()
    target = Path(args.target)
    if not target.is_dir():
        print(f"not a directory: {target}", file=sys.stderr)
        return 2
    changed = init(target, args.repo)
    print("changed: " + (", ".join(changed) if changed else "nothing"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
