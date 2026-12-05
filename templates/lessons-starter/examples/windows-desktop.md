# Example: Windows desktop app (Night-Shift Desktop)

Platform tags that apply: Windows, Desktop, Python, Automation, CLI. Most relevant lessons: LSN-003 (subprocess hygiene), LSN-005 (live tool probes), LSN-007 (packaged app smoke test), LSN-008 (explicit UTF-8).

Adoption steps
1. Run `python init_lessons.py . --repo umairgemini1192-netizen/nightshift-desktop` from a checkout.
2. Keep `.ai/LESSONS_SNAPSHOT.md` in the repo; the app falls back to it when the Drive master is unavailable.
3. Seed the app's Lessons library from the snapshot (idempotent upsert by `LSN-###`; project-specific lessons are never deleted).
4. Add a packaged-executable smoke test before claiming a release is verified (LSN-007).
5. Check that the CI check names you require match what the CI provider actually reports (LSN-001, LSN-009).
