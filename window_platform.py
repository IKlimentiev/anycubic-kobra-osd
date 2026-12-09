"""Window manager operations with an explicit X11/Wayland boundary."""

from __future__ import annotations

from typing import Any


def is_wayland_session(display: Any) -> bool:
    """Detect the GDK backend without depending on a particular desktop shell."""
    if display is None:
        return False
    try:
        return "wayland" in str(display.get_name()).lower()
    except Exception:
        return False


def move_window(window: Any, x: int, y: int, *, wayland: bool) -> bool:
    """Set absolute window coordinates where the display protocol supports it."""
    if wayland:
        return False
    window.move(x, y)
    return True


def request_keep_above(window: Any, enabled: bool, *, wayland: bool) -> bool:
    """Ask X11 window managers to raise a window; Wayland owns stacking policy."""
    if wayland:
        return False
    window.set_keep_above(enabled)
    return True
