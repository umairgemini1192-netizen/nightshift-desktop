"""A crashed run says why, in the event and in a crash log (the packaged app has no console)."""

from __future__ import annotations

from pathlib import Path

from nightshift.bridge import BridgeAPI
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.store import Store


def _boom() -> None:
    raise ValueError("phase list is broken")


def test_crash_event_and_log_name_the_error(tmp_path: Path) -> None:
    with Store(tmp_path / "crash.db") as store:
        store.migrate()
        bridge = BridgeAPI(store, EventBus(store), ModuleRegistry())
        try:
            _boom()
        except ValueError as exc:
            bridge._record_run_crash(exc)
        event = next(e for e in store.list_events(limit=-1) if e["kind"] == "run.failed")
        assert "ValueError: phase list is broken" in event["plain_text"]
        assert event["plain_text"].startswith("The run stopped unexpectedly (")
        log = (tmp_path / "logs" / "run-crash.log").read_text(encoding="utf-8")
        assert "_boom" in log and "ValueError: phase list is broken" in log


def test_long_messages_are_shortened(tmp_path: Path) -> None:
    with Store(tmp_path / "long.db") as store:
        store.migrate()
        bridge = BridgeAPI(store, EventBus(store), ModuleRegistry())
        bridge._record_run_crash(RuntimeError("x" * 1000))
        event = next(e for e in store.list_events(limit=-1) if e["kind"] == "run.failed")
        assert len(event["plain_text"]) < 400
