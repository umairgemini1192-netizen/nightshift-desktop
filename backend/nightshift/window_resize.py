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


def begin_native_resize(window: Any, edge: str) -> bool:
    """Start the native resize loop from ``edge``. Returns False when it cannot start (no-op)."""
    hit_test = HIT_TEST_BY_EDGE.get(edge)
    if hit_test is None or window is None or sys.platform != "win32":
        return False
    form = getattr(window, "native", None)
    if form is None or not hasattr(form, "BeginInvoke"):
        return False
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
