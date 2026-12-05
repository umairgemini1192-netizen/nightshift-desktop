# Adoption checklist

Use this for any repository that adopts "App Development Lessons & Standards".

1. [ ] Resolve identity: app name, `owner/repo`, default branch. Always write PR numbers repo-qualified (`owner/repo#N`).
2. [ ] Run `python init_lessons.py <path-to-repo> --repo <owner/repo>` (stdlib only; no database needed). It copies `LESSONS_SNAPSHOT.md` to `<repo>/.ai/LESSONS_SNAPSHOT.md` and appends the startup rule to the entry files that exist (it creates `AGENTS.md` if none exists).
3. [ ] Confirm the snapshot header revision matches the Drive master revision.
4. [ ] Review each entry file diff: existing rules must be untouched and the startup rule appended once.
5. [ ] Pick the example for your platform (`examples/`) and apply only the listed adoption steps.
6. [ ] Make sure session logs record: source (`drive_master`, `repo_snapshot`, `unavailable`), revision, lesson IDs, fallback status.
7. [ ] Open a focused PR. Do not bundle unrelated fixes. Confirm required CI passed on the exact HEAD SHA before asking for merge.
8. [ ] Refresh process when the master changes: update the master first, bump the revision, copy the new text into `.ai/LESSONS_SNAPSHOT.md`, re-seed, and start a fresh session.

Open issues stay Open until live repository and CI evidence confirms the fix.
