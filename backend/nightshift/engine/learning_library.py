"""Durable, portable learning entries with replayable relevance scenarios."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from nightshift.engine.lesson_context import select_lesson_context
from nightshift.store import Store, _utc_now


class LearningLibrary:
    def __init__(self, store: Store) -> None:
        self.store = store

    def export_entries(self) -> list[dict[str, Any]]:
        rows = self.store.connection.execute(
            "SELECT id, text, status, tags_json, replay_json, check_reference "
            "FROM learning_entries ORDER BY id"
        ).fetchall()
        entries = []
        for row in rows:
            entry = {"id": row["id"], "text": row["text"], "status": row["status"],
                     "tags": json.loads(row["tags_json"]), "replay": json.loads(row["replay_json"])}
            if row["check_reference"] is not None:
                entry["check_reference"] = row["check_reference"]
            entries.append(entry)
        return entries

    def import_entries(self, entries: Iterable[Mapping[str, Any]]) -> None:
        # Validate the complete batch before making any changes.
        prepared = []
        for source in entries:
            entry = dict(source)
            if not isinstance(entry.get("id"), str) or not entry["id"].strip():
                raise ValueError("Each entry needs an id")
            if not isinstance(entry.get("text"), str) or not entry["text"].strip():
                raise ValueError("Each entry needs text")
            if entry.get("status") not in ("lesson", "check"):
                raise ValueError("Imported entries must be active")
            if entry["status"] == "check" and not entry.get("check_reference"):
                raise ValueError("A check needs a reference")
            replay = entry.get("replay")
            if not isinstance(replay, dict):
                raise ValueError("Each entry needs a replay scenario")
            matching, nonmatching = replay.get("matching_tags"), replay.get("nonmatching_tags")
            if not isinstance(matching, dict) or not isinstance(nonmatching, dict):
                raise ValueError("Replay needs matching and nonmatching task tags")
            if not select_lesson_context([entry], matching) or select_lesson_context([entry], nonmatching):
                raise ValueError("Replay did not prove relevance selection")
            prepared.append(entry)
        with self.store.connection as conn:
            for entry in prepared:
                values = (entry["id"], entry["text"], entry["status"],
                          json.dumps(entry["tags"], sort_keys=True), json.dumps(entry["replay"], sort_keys=True),
                          entry.get("check_reference"), _utc_now())
                existing = conn.execute("SELECT text, status, tags_json, replay_json, check_reference "
                                        "FROM learning_entries WHERE id = ?", (entry["id"],)).fetchone()
                if existing is not None:
                    if tuple(existing) != values[1:6]:
                        raise ValueError("An entry with this id already exists and differs")
                    continue
                conn.execute("INSERT INTO learning_entries "
                             "(id, text, status, tags_json, replay_json, check_reference, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)", values)

    def context(self, task_tags: Mapping[str, Iterable[str]], *, max_chars: int = 4000) -> str:
        return select_lesson_context(self.export_entries(), task_tags, max_chars=max_chars)
