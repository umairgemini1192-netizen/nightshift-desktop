"""Regression: a briefly locked MORNING_DIGEST.md must not fail the digest; the real reason is reported."""

from __future__ import annotations

import os
from pathlib import Path

from nightshift.engine import deck


def test_digest_write_retries_when_file_is_briefly_locked(tmp_path: Path, monkeypatch) -> None:
    real_replace = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked by OneDrive")
        return real_replace(src, dst)

    monkeypatch.setattr(deck.os, "replace", flaky)
    monkeypatch.setattr(deck.time, "sleep", lambda s: None)
    path = deck.write_morning_digest(tmp_path, "Proj", [{"title": "p", "status": "PARKED"}], None)
    assert calls["n"] == 3
    assert "Continuous Delivery Digest" in path.read_text(encoding="utf-8")
    assert not (tmp_path / "MORNING_DIGEST.md.tmp").exists()
