"""Frameless window edge resizing: the bridge validates the edge and never crashes without a native window."""

from __future__ import annotations

from pathlib import Path

from nightshift.bridge import BridgeAPI
from nightshift.events import EventBus
from nightshift.modules.registry import ModuleRegistry
from nightshift.store import Store
from nightshift.window_resize import HIT_TEST_BY_EDGE, begin_native_resize


def _bridge(tmp_path: Path) -> tuple[Store, BridgeAPI]:
    store = Store(tmp_path / "w.db")
    store.migrate()
    return store, BridgeAPI(store, EventBus(store=store), ModuleRegistry())


def test_every_edge_and_corner_has_a_win32_hit_test_code() -> None:
    assert HIT_TEST_BY_EDGE == {
        "left": 10, "right": 11, "top": 12, "top-left": 13,
        "top-right": 14, "bottom": 15, "bottom-left": 16, "bottom-right": 17,
    }


def test_unknown_edge_is_rejected(tmp_path: Path) -> None:
    store, bridge = _bridge(tmp_path)
    resp = bridge.call("window.beginResize", {"edge": "middle"})
    assert resp["ok"] is False
    assert "Unknown window edge" in resp["error"]
    store.close()


def test_resize_without_a_native_window_is_a_safe_no_op(tmp_path: Path) -> None:
    store, bridge = _bridge(tmp_path)
    resp = bridge.call("window.beginResize", {"edge": "bottom-right"})
    assert resp == {"ok": True, "data": {"started": False}}
    store.close()


def test_helper_ignores_windows_without_a_native_form() -> None:
    class NoNative:
        native = None

    assert begin_native_resize(None, "left") is False
    assert begin_native_resize(NoNative(), "left") is False
    assert begin_native_resize(NoNative(), "nowhere") is False
