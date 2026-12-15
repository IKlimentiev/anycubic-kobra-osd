"""Optional desktop launcher integration shared across Linux environments."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

APPLICATION_ID = "io.github.kobra_s1_osd"
ICON_KOBRA_S1 = APPLICATION_ID
ICON_KOBRA_X = f"{APPLICATION_ID}-kobra-x"
ICON_ANYCUBIC = f"{APPLICATION_ID}-anycubic"
UNITY_LAUNCHER_ENTRY_PATH = "/com/canonical/unity/launcherentry"
UNITY_LAUNCHER_ENTRY_INTERFACE = "com.canonical.Unity.LauncherEntry"

LOGGER = logging.getLogger(__name__)
_UNSET = object()


@dataclass(frozen=True)
class DesktopIconProfile:
    application_id: str
    application_name: str
    wmclass_name: str
    wmclass_class: str
    icon_name: str


DESKTOP_ICON_PROFILES = {
    "kobra-s1": DesktopIconProfile(APPLICATION_ID, "Kobra S1 OSD", "kobra-s1-osd", "KobraS1OSD", ICON_KOBRA_S1),
    "kobra-x": DesktopIconProfile(ICON_KOBRA_X, "Kobra X OSD", "kobra-x-osd", "KobraXOSD", ICON_KOBRA_X),
    "anycubic": DesktopIconProfile(ICON_ANYCUBIC, "Anycubic FDM OSD", "anycubic-osd", "AnycubicOSD", ICON_ANYCUBIC),
}


def desktop_icon_profile(name: str) -> DesktopIconProfile:
    """Return the desktop identity selected by a model-specific launcher."""
    return DESKTOP_ICON_PROFILES.get(name, DESKTOP_ICON_PROFILES["kobra-s1"])


def printer_icon_name(snapshot: Any, *, fallback: str = ICON_ANYCUBIC) -> str:
    """Choose a model icon from reported model/name fields, with a generic fallback."""
    details = " ".join(str(getattr(snapshot, name, "") or "") for name in ("model", "printer_name"))
    normalized = details.casefold().replace("_", " ").replace("-", " ")
    if re.search(r"\bkobra\s*x\b", normalized):
        return ICON_KOBRA_X
    if re.search(r"\bkobra\s*s1\b", normalized):
        return ICON_KOBRA_S1
    return fallback


class UnityLauncherProgress:
    """Publish progress using the Unity LauncherEntry D-Bus protocol."""

    def __init__(self, connection: Any, glib: Any, application_id: str = APPLICATION_ID):
        self._connection = connection
        self._glib = glib
        self._app_uri = f"application://{application_id}.desktop"
        self._source_progress: dict[object, int] = {}
        self._last_progress: int | None | object = _UNSET

    @classmethod
    def connect(cls, glib: Any, application_id: str = APPLICATION_ID) -> UnityLauncherProgress | None:
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio

            connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as exc:  # noqa: BLE001 - optional session-bus integration
            LOGGER.debug("Unity LauncherEntry is unavailable: %s", type(exc).__name__)
            return None
        return cls(connection, glib, application_id)

    def set_progress(self, progress: int | None, *, owner: object | None = None) -> bool:
        """Publish a single active window's progress, hiding ambiguous values."""
        normalized = None if progress is None else max(0, min(100, int(progress)))
        source = self if owner is None else owner
        if normalized is None:
            self._source_progress.pop(source, None)
        else:
            self._source_progress[source] = normalized
        active = tuple(self._source_progress.values())
        published = active[0] if len(active) == 1 else None
        if published == self._last_progress:
            return True

        properties: dict[str, Any] = {
            "progress-visible": self._glib.Variant("b", published is not None),
        }
        if published is not None:
            properties["progress"] = self._glib.Variant("d", published / 100.0)
        parameters = self._glib.Variant("(sa{sv})", (self._app_uri, properties))
        try:
            sent = self._connection.emit_signal(
                None,
                UNITY_LAUNCHER_ENTRY_PATH,
                UNITY_LAUNCHER_ENTRY_INTERFACE,
                "Update",
                parameters,
            )
        except Exception as exc:  # noqa: BLE001 - optional desktop integration must not break the OSD
            LOGGER.warning("Cannot update desktop launcher progress: %s", type(exc).__name__)
            return False
        if sent:
            self._last_progress = published
        return bool(sent)
