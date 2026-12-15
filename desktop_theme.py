"""Read desktop appearance through stable GTK and XDG Portal interfaces."""

from __future__ import annotations

import logging
from typing import Any, Callable

from ui_tokens import ThemePalette, build_theme_palette


LOGGER = logging.getLogger(__name__)
PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_INTERFACE = "org.freedesktop.portal.Settings"
APPEARANCE_NAMESPACE = "org.freedesktop.appearance"


def _unpack(value: Any) -> Any:
    while hasattr(value, "unpack"):
        value = value.unpack()
    return value


def _rgba_hex(value: Any) -> str | None:
    try:
        red, green, blue = (float(value.red), float(value.green), float(value.blue))
        alpha = max(0.0, min(1.0, float(value.alpha)))
    except (AttributeError, TypeError, ValueError):
        return None
    if alpha < 0.35:
        return None
    channels = tuple(
        round(max(0.0, min(1.0, channel)) * alpha * 255 + 255 * (1 - alpha)) for channel in (red, green, blue)
    )
    return "#%02x%02x%02x" % channels


def _rgb_tuple_hex(value: Any) -> str | None:
    try:
        channels = tuple(float(channel) for channel in value)
    except (TypeError, ValueError):
        return None
    if len(channels) != 3 or any(channel < 0 or channel > 1 for channel in channels):
        return None
    return "#%02x%02x%02x" % tuple(round(channel * 255) for channel in channels)


def _color_from_context(context: Any, names: tuple[str, ...]) -> str | None:
    for name in names:
        try:
            found, color = context.lookup_color(name)
            if found:
                result = _rgba_hex(color)
                if result:
                    return result
        except (AttributeError, TypeError, ValueError, RuntimeError):
            continue
    return None


def _style_color(context: Any, getter: str, state: Any) -> str | None:
    try:
        color = getattr(context, getter)(state)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return None
    return _rgba_hex(color)


class DesktopTheme:
    """Follow system appearance, preferring XDG settings and GTK theme colors."""

    def __init__(self, Gtk: Any, GLib: Any, on_change: Callable[[ThemePalette], None]):
        self.Gtk = Gtk
        self.GLib = GLib
        self.on_change = on_change
        self.settings = Gtk.Settings.get_default()
        self._refresh_source: int | None = None
        self._closed = False
        self._portal_values: dict[str, Any] = {}
        self._connection: Any = None
        self._signal_id: int | None = None
        self._gio: Any = None
        self._settings_handlers: list[int] = []
        self._read_portal()
        self._connect_gtk_settings()
        self.palette = self._build_palette()

    def _connect_portal(self) -> None:
        try:
            from gi.repository import Gio

            self._gio = Gio
            self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._signal_id = self._connection.signal_subscribe(
                PORTAL_BUS,
                PORTAL_INTERFACE,
                "SettingChanged",
                PORTAL_PATH,
                APPEARANCE_NAMESPACE,
                Gio.DBusSignalFlags.NONE,
                self._on_portal_setting_changed,
                None,
            )
        except Exception as exc:  # desktop portal support is optional
            self._connection = None
            self._signal_id = None
            LOGGER.debug("Desktop appearance portal is unavailable: %s", type(exc).__name__)

    def _read_portal(self) -> None:
        self._connect_portal()
        if self._connection is None or self._gio is None:
            return
        try:
            reply = self._connection.call_sync(
                PORTAL_BUS,
                PORTAL_PATH,
                PORTAL_INTERFACE,
                "ReadAll",
                self.GLib.Variant("(as)", ([APPEARANCE_NAMESPACE],)),
                self.GLib.VariantType.new("(a{sa{sv}})"),
                self._gio.DBusCallFlags.NONE,
                250,
                None,
            )
            namespaces = _unpack(reply)[0]
            values = namespaces.get(APPEARANCE_NAMESPACE, {})
            self._portal_values = {key: _unpack(value) for key, value in values.items()}
        except Exception as exc:  # absent backend, older portal or unsupported key
            LOGGER.debug("Desktop appearance settings are unavailable: %s", type(exc).__name__)

    def _connect_gtk_settings(self) -> None:
        if self.settings is None:
            return
        for property_name in (
            "gtk-theme-name",
            "gtk-application-prefer-dark-theme",
            "gtk-color-scheme",
        ):
            try:
                handler = self.settings.connect(f"notify::{property_name}", self._on_gtk_setting_changed)
                self._settings_handlers.append(handler)
            except (TypeError, RuntimeError):
                continue

    def _on_gtk_setting_changed(self, *_args: Any) -> None:
        self._schedule_refresh()

    def _on_portal_setting_changed(
        self,
        _connection: Any,
        _sender: str,
        _path: str,
        _interface: str,
        _signal: str,
        parameters: Any,
        _user_data: Any,
    ) -> None:
        try:
            namespace, key, value = _unpack(parameters)
        except (TypeError, ValueError):
            return
        if namespace != APPEARANCE_NAMESPACE or key not in {"color-scheme", "accent-color", "contrast"}:
            return
        self._portal_values[key] = _unpack(value)
        self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        if self._closed or self._refresh_source is not None:
            return
        self._refresh_source = self.GLib.idle_add(self._publish_palette)

    def _publish_palette(self) -> bool:
        self._refresh_source = None
        if self._closed:
            return False
        self.palette = self._build_palette()
        self.on_change(self.palette)
        return False

    def _build_palette(self) -> ThemePalette:
        portal_accent = _rgb_tuple_hex(self._portal_values.get("accent-color"))
        colors: dict[str, str | None] = {
            "background": None,
            "foreground": None,
            "base": None,
            "text": None,
            "accent": portal_accent,
        }
        theme_name = ""
        if self.settings is not None:
            try:
                theme_name = str(self.settings.get_property("gtk-theme-name") or "")
            except (TypeError, AttributeError, RuntimeError):
                pass

        widgets: list[Any] = []
        try:
            window = self.Gtk.Window()
            entry = self.Gtk.Entry()
            label = self.Gtk.Label()
            button = self.Gtk.Button()
            widgets.extend((window, entry, label, button))
            window_context = window.get_style_context()
            entry_context = entry.get_style_context()
            label_context = label.get_style_context()
            button_context = button.get_style_context()
            colors["background"] = _color_from_context(
                window_context, ("theme_bg_color", "window_bg_color", "bg_color")
            ) or _style_color(window_context, "get_background_color", self.Gtk.StateFlags.NORMAL)
            colors["foreground"] = _color_from_context(
                window_context, ("theme_fg_color", "window_fg_color", "fg_color")
            ) or _style_color(window_context, "get_color", self.Gtk.StateFlags.NORMAL)
            colors["base"] = _color_from_context(entry_context, ("theme_base_color", "base_color")) or _style_color(
                entry_context, "get_background_color", self.Gtk.StateFlags.NORMAL
            )
            colors["text"] = _color_from_context(entry_context, ("theme_text_color", "text_color")) or _style_color(
                entry_context, "get_color", self.Gtk.StateFlags.NORMAL
            )
            colors["accent"] = colors["accent"] or _color_from_context(
                button_context,
                ("theme_selected_bg_color", "selected_bg_color", "accent_color", "focus_color"),
            )
            colors["accent"] = colors["accent"] or _color_from_context(
                label_context, ("theme_selected_bg_color", "selected_bg_color", "accent_color")
            )
        except Exception as exc:  # style extraction varies among GTK themes
            LOGGER.debug("GTK theme color sampling failed: %s", type(exc).__name__)
        finally:
            for widget in widgets:
                try:
                    widget.destroy()
                except Exception:
                    pass

        scheme = self._portal_values.get("color-scheme")
        dark_preference = True if scheme == 1 else False if scheme == 2 else None
        high_contrast = self._portal_values.get("contrast") == 1
        sources = []
        if dark_preference is not None or portal_accent is not None or high_contrast:
            sources.append("XDG portal")
        if colors["background"] or colors["foreground"]:
            sources.append("GTK")
        return build_theme_palette(
            **colors,
            dark_preference=dark_preference,
            high_contrast=high_contrast,
            theme_name=theme_name,
            source=" + ".join(sources) if sources else "built-in fallback",
        )

    def close(self) -> None:
        self._closed = True
        if self._refresh_source is not None:
            try:
                self.GLib.source_remove(self._refresh_source)
            except Exception:
                pass
            self._refresh_source = None
        if self._connection is not None and self._signal_id is not None:
            try:
                self._connection.signal_unsubscribe(self._signal_id)
            except Exception:
                pass
            self._signal_id = None
        if self.settings is not None:
            for handler in self._settings_handlers:
                try:
                    self.settings.disconnect(handler)
                except Exception:
                    pass
        self._settings_handlers.clear()
