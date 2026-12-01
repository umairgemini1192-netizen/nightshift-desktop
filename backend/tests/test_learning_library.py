"""Replay coverage for durable, portable learning entries."""

import sqlite3

import pytest

from nightshift.engine.learning_library import LearningLibrary
from nightshift.store import Store


def test_replay_import_and_no_deletion(tmp_path):
    with Store(tmp_path / "learning.db") as store:
        store.migrate()
        library = LearningLibrary(store)
        entry = {
            "id": "python-fix", "text": "Check the failure before fixing it.",
            "status": "lesson", "tags": {"language": ["python"], "stage": ["fix"]},
            "replay": {"matching_tags": {"language": ["python"], "stage": ["fix"]},
                       "nonmatching_tags": {"language": ["typescript"], "stage": ["fix"]}},
        }
        library.import_entries([entry])
        assert library.export_entries() == [entry]
        assert library.context({"language": ["python"], "stage": ["fix"]}) == "- Check the failure before fixing it."
        assert library.context({"language": ["typescript"], "stage": ["fix"]}) == ""
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute("DELETE FROM learning_entries")
        library.import_entries([entry])
        assert len(library.export_entries()) == 1


def test_replay_rejects_unproven_or_overwritten_entries(tmp_path):
    with Store(tmp_path / "learning.db") as store:
        store.migrate()
        library = LearningLibrary(store)
        invalid = {"id": "bad", "text": "Unclassified", "status": "lesson", "tags": {},
                   "replay": {"matching_tags": {}, "nonmatching_tags": {}}}
        with pytest.raises(ValueError):
            library.import_entries([invalid])
        assert library.export_entries() == []
