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


class _FakeForm:
    def __init__(self, state: int = 0) -> None:
        self.WindowState = state
        self.invoked: list[object] = []

    def BeginInvoke(self, action: object) -> None:  # noqa: N802 - WinForms name
        self.invoked.append(action)


class _FakeWindow:
    def __init__(self, state: int = 0, fullscreen: bool = False) -> None:
        self.native = _FakeForm(state)
        self.fullscreen = fullscreen


def test_resize_state_is_off_without_a_native_windows_window(tmp_path: Path) -> None:
    store, bridge = _bridge(tmp_path)
    resp = bridge.call("window.resizeState", {})
    assert resp["ok"] is True
    assert resp["data"]["enabled"] is False
    assert "Windows app" in resp["data"]["reason"]
    store.close()


def test_resize_state_follows_platform_and_window_state(monkeypatch) -> None:
    import nightshift.window_resize as wr

    monkeypatch.setattr(wr.sys, "platform", "linux")
    assert wr.resize_state(_FakeWindow())[0] is False  # other platforms: the backend cannot resize

    monkeypatch.setattr(wr.sys, "platform", "win32")
    assert wr.resize_state(_FakeWindow()) == (True, "")
    assert wr.resize_state(_FakeWindow(state=2))[0] is False  # maximized
    assert wr.resize_state(_FakeWindow(state=1))[0] is False  # minimized
    assert wr.resize_state(_FakeWindow(fullscreen=True))[0] is False
    # Native state is the authority: maximized from the title bar, then restored by Windows (Win+Down or the
    # tray's Open) leaves the app's cached flag stale, but the window is Normal, so resizing is back on.
    assert wr.resize_state(_FakeWindow(state=0), maximized=True) == (True, "")
    assert wr.resize_state(_FakeWindow(state=2), maximized=False)[0] is False


def test_resize_state_falls_back_to_the_cached_flag_when_native_state_is_unreadable(monkeypatch) -> None:
    import nightshift.window_resize as wr

    monkeypatch.setattr(wr.sys, "platform", "win32")
    window = _FakeWindow()
    del window.native.WindowState
    assert wr.resize_state(window, maximized=True)[0] is False
    assert wr.resize_state(window, maximized=False) == (True, "")


def test_resize_state_reads_enum_names(monkeypatch) -> None:
    import nightshift.window_resize as wr

    class Enumish:
        def __init__(self, name: str) -> None:
            self.name = name

        def __int__(self) -> int:
            raise TypeError("not an int")

        def __str__(self) -> str:
            return f"System.Windows.Forms.FormWindowState.{self.name}"

    monkeypatch.setattr(wr.sys, "platform", "win32")
    window = _FakeWindow()
    window.native.WindowState = Enumish("Maximized")
    assert wr.resize_state(window)[0] is False
    window.native.WindowState = Enumish("Normal")
    assert wr.resize_state(window)[0] is True


def test_begin_resize_does_nothing_while_maximized_or_fullscreen(monkeypatch) -> None:
    import nightshift.window_resize as wr

    monkeypatch.setattr(wr.sys, "platform", "win32")
    for window in (_FakeWindow(state=2), _FakeWindow(state=1), _FakeWindow(fullscreen=True)):
        assert wr.begin_native_resize(window, "bottom-right") is False
        assert window.native.invoked == []
