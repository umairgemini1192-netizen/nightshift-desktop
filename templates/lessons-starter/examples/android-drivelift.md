# Example: Android app (DriveLift)

Adoption steps only. This template does not modify any DriveLift branch. Apply these steps in a new, separate branch in `umairgemini1192-netizen/drivelift-android` after the owner approves.

Platform tags that apply: Android, Automation. Most relevant lessons: LSN-001 (repo-qualified PR numbers; `drivelift-android#80` is not `nightshift-desktop#80`), LSN-006 (preserve user data on updates), LSN-008 (explicit UTF-8), LSN-009 (commit-matched review evidence).

1. Create a new branch from the default branch (never reuse an active DriveLift branch).
2. Run `python init_lessons.py . --repo umairgemini1192-netizen/drivelift-android` from that checkout.
3. Confirm the startup rule was appended once to `AGENTS.md` / `CLAUDE.md` and any Gemini rule file.
4. Verify the snapshot revision equals the Drive master revision.
5. Open a focused PR; verify required CI on the exact HEAD SHA.
