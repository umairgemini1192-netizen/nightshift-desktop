"""Native edge and corner resizing for the frameless Night-Shift window.

A frameless WinForms window has no resize border, so the frontend puts thin invisible strips on the
window edges and asks for a resize when one is pressed. This hands the press to Windows' own resize
loop (the same one a normal window border uses), so dragging stays smooth and respects ``min_size``.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

WM_NCLBUTTONDOWN = 0x00A1

# Win32 hit-test codes for each window edge and corner.
HIT_TEST_BY_EDGE: dict[str, int] = {
    "left": 10,
    "right": 11,
    "top": 12,
    "top-left": 13,
    "top-right": 14,
    "bottom": 15,
    "bottom-left": 16,
    "bottom-right": 17,
}


FORM_WINDOW_STATE_NORMAL = 0  # System.Windows.Forms.FormWindowState.Normal (Minimized = 1, Maximized = 2)


def _native_form(window: Any) -> Any | None:
    if window is None or sys.platform != "win32":
        return None
    form = getattr(window, "native", None)
    if form is None or not hasattr(form, "BeginInvoke"):
        return None
    return form


def resize_state(window: Any, *, maximized: bool = False) -> tuple[bool, str]:
    """Whether edge resizing makes sense right now, and why not when it does not.

    Off when there is no native Windows window (tests, other platforms), and while the window is
    maximized, minimized or fullscreen: Windows would not resize it, so the strips must not catch clicks.
    """
    form = _native_form(window)
    if form is None:
        return False, "Resizing from the edges is only available in the Windows app."
    if bool(getattr(window, "fullscreen", False)):
        return False, "The window is fullscreen."
    state = _window_state(form)
    if state is None:
        # The native state cannot be read: fall back to what the app last did with the window.
        return (False, "The window is maximized.") if maximized else (True, "")
    # The native state is the authority. A cached "maximized" flag can be stale after Windows restores the
    # window itself (Win+Down, the tray's Open action), so it is not consulted here.
    if state != FORM_WINDOW_STATE_NORMAL:
        return False, "The window is maximized or minimized."
    return True, ""


def _window_state(form: Any) -> int | None:
    raw = getattr(form, "WindowState", None)
    if raw is None:
        return None
    try:
        return int(raw)
    except Exception:
        pass
    names = {"Normal": 0, "Minimized": 1, "Maximized": 2}
    return names.get(str(raw).rsplit(".", 1)[-1])


def begin_native_resize(window: Any, edge: str, *, maximized: bool = False) -> bool:
    """Start the native resize loop from ``edge``. Returns False when it cannot start (no-op)."""
    hit_test = HIT_TEST_BY_EDGE.get(edge)
    if hit_test is None:
        return False
    if not resize_state(window, maximized=maximized)[0]:
        return False
    form = _native_form(window)
    try:
        import ctypes

        from System import Action  # type: ignore[import-not-found]
    except Exception:
        logger.debug("Native resize is unavailable", exc_info=True)
        return False

    user32 = ctypes.windll.user32

    def _start() -> None:
        # Runs on the window's UI thread: release the web view's mouse capture, then tell the window the
        # press landed on its border so Windows runs the resize until the button is released.
        hwnd = ctypes.c_void_p(int(form.Handle.ToInt64()))
        user32.ReleaseCapture()
        user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, hit_test, 0)

    try:
        form.BeginInvoke(Action(_start))
    except Exception:
        logger.debug("Native resize could not start", exc_info=True)
        return False
    return True
