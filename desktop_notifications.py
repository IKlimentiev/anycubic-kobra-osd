"""Desktop notifications through the freedesktop session D-Bus service."""

from __future__ import annotations

import logging
from typing import Any


LOGGER = logging.getLogger(__name__)


class DesktopNotifier:
    """Send asynchronous notifications without depending on a desktop shell."""

    def __init__(self) -> None:
        self._connection: Any = None
        self._gio: Any = None
        self._glib: Any = None

    def _load_bus(self) -> None:
        if self._connection is not None:
            return
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._gio, self._glib = Gio, GLib
        self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def notify(self, title: str, body: str, *, urgent: bool = False) -> bool:
        """Queue a freedesktop notification; return false if D-Bus is unavailable."""
        try:
            self._load_bus()
            urgency = 2 if urgent else 1
            hints = {"urgency": self._glib.Variant("y", urgency)}
            parameters = self._glib.Variant(
                "(susssasa{sv}i)",
                ("Kobra S1 OSD", 0, "printer", title[:128], body[:512], [], hints, 5000),
            )
            self._connection.call(
                "org.freedesktop.Notifications",
                "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications",
                "Notify",
                parameters,
                None,
                self._gio.DBusCallFlags.NONE,
                1500,
                None,
                self._on_complete,
            )
            return True
        except Exception as exc:
            LOGGER.debug("Desktop notification service unavailable: %s", type(exc).__name__)
            return False

    @staticmethod
    def _on_complete(connection: Any, result: Any, _user_data: Any = None) -> None:
        try:
            connection.call_finish(result)
        except Exception as exc:
            LOGGER.debug("Desktop notification request failed: %s", type(exc).__name__)
