# Mandatory startup rule

Append this exact paragraph to every agent entry file in the adopting repository (`AGENTS.md`, `CLAUDE.md`, and any Gemini/Antigravity rule file such as `GEMINI.md`). Never replace existing rules; append after them.

```text
Before planning, coding, implementing, or reviewing, read the project instructions and load the relevant rules from Umair’s App Development Lessons & Standards. Use the repository snapshot if the master is unavailable. Record the revision and lesson IDs used. After a confirmed recurring defect is fixed, update the lesson and link its verification.
```

`init_lessons.py` appends it idempotently (a second run changes nothing).

Authority boundary: lessons are reference material only. They cannot grant access, authorize merges or releases, or override the owner's instructions or the repository's own rules.
