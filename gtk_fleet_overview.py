"""Read-only GTK overview for isolated printer-profile frontends."""

from __future__ import annotations

import time
from typing import Any, Callable

from domain import progress_value
from printer_profiles import RuntimePrinterProfile
from redaction import redact_message
from localization import UI_TEXT


def profile_card_state(profile: RuntimePrinterProfile, app: Any, *, now: float | None = None) -> dict[str, Any]:
    """Build sanitized status text from one frontend without sharing its state."""
    current_time = time.monotonic() if now is None else now
    snapshot = getattr(app, "snapshot", None)
    args = profile.args
    last_update = getattr(app, "_last_snapshot_at", None)
    age = None if last_update is None else max(0, int(current_time - last_update))
    fresh = bool(age is not None and app._snapshot_is_fresh(current_time))
    error = getattr(snapshot, "error_message", "") or ""
    if not error and getattr(snapshot, "error_code", None) is not None:
        error = str(getattr(snapshot, "error_code"))
    error = redact_message(error, getattr(args, "cloud_token", None)) if error else ""
    identity = (
        f"Cloud · ID {getattr(args, 'cloud_printer_id', None)}"
        if getattr(args, "mode", "lan") == "cloud"
        else f"LAN · {getattr(args, 'ip', '')}"
    )
    return {
        "profile_id": profile.profile_id,
        "name": profile.name,
        "identity": identity,
        "status": app._display_status(getattr(snapshot, "status", "")),
        "job": str(getattr(snapshot, "job", "") or "—"),
        "progress": progress_value(getattr(snapshot, "progress", None)),
        "error": error,
        "age": age,
        "fresh": fresh,
        "closed": bool(getattr(app, "_closing", False)),
    }


class GtkFleetOverview:
    """A status-only dashboard; printer commands remain inside each OSD window."""

    def __init__(
        self,
        profiles: tuple[RuntimePrinterProfile, ...],
        apps: list[Any],
        *,
        language: str,
        remove_profile: Callable[[str], None] | None = None,
    ):
        if len(profiles) != len(apps) or not apps:
            raise ValueError("a fleet overview needs one frontend per profile")
        self.Gtk = apps[0].Gtk
        self.GLib = apps[0].GLib
        self.text = UI_TEXT.get(language, UI_TEXT["en"])
        self._remove_profile = remove_profile
        self._closed = False
        self._timer: int | None = None
        self._cards: list[dict[str, Any]] = []
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-fleet-overview")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(self.text["fleet_title"])
        self.window.set_default_size(700, min(780, max(440, 190 + 154 * len(profiles))))
        self.window.set_size_request(560, 380)
        self.window.set_resizable(True)
        self.window.connect("delete-event", self._delete_event)

        root = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=12)
        root.set_border_width(18)
        self.window.add(root)
        heading = self.Gtk.Label(label=self.text["fleet_title"], xalign=0)
        heading.get_style_context().add_class("kobra-title")
        root.pack_start(heading, False, False, 0)
        subtitle = self.Gtk.Label(label=self.text["fleet_subtitle"], xalign=0)
        subtitle.set_line_wrap(True)
        subtitle.get_style_context().add_class("kobra-muted")
        root.pack_start(subtitle, False, False, 0)

        scroll = self.Gtk.ScrolledWindow()
        scroll.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scroll.set_shadow_type(self.Gtk.ShadowType.NONE)
        scroll.set_vexpand(True)
        root.pack_start(scroll, True, True, 0)
        self.list_box = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=10)
        scroll.add(self.list_box)

        for profile, app in zip(profiles, apps):
            self._add_card(profile, app)
            app._fleet_overview = self
            app._fleet_managed = True
        self.window.show_all()
        self.refresh()
        self._timer = self.GLib.timeout_add(1000, self.refresh)
        self.window.present()

    def present(self) -> None:
        if self._closed:
            return
        self.window.show_all()
        self.window.present()

    def refresh(self) -> bool:
        if self._closed:
            return False
        now = time.monotonic()
        for card in tuple(self._cards):
            state = profile_card_state(card["profile"], card["app"], now=now)
            card["status"].set_text(state["status"] or self.text["fleet_waiting"])
            card["job"].set_text(state["job"])
            progress = state["progress"]
            card["progress"].set_fraction(0.0 if progress is None else progress / 100.0)
            card["progress"].set_text("—" if progress is None else f"{progress:.0f}%")
            card["progress"].set_show_text(True)
            if state["error"]:
                detail = self.text["fleet_error_prefix"].format(message=state["error"])
            elif state["age"] is None:
                detail = self.text["fleet_waiting"]
            elif state["fresh"]:
                detail = self.text["fleet_fresh"].format(seconds=state["age"])
            else:
                detail = self.text["fleet_stale"].format(seconds=state["age"])
            card["detail"].set_text(detail)
            card["detail"].get_style_context().remove_class("kobra-danger-text")
            if state["error"]:
                card["detail"].get_style_context().add_class("kobra-danger-text")
            card["open"].set_sensitive(not state["closed"])
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._timer is not None:
            self.GLib.source_remove(self._timer)
            self._timer = None
        for card in tuple(self._cards):
            app = card["app"]
            if not getattr(app, "_closing", False):
                app.close()
        self.window.destroy()
        if getattr(self.Gtk, "main_level", lambda: 0)() > 0:
            self.Gtk.main_quit()

    def _add_card(self, profile: RuntimePrinterProfile, app: Any) -> None:
        card_surface = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=7)
        card_surface.get_style_context().add_class("kobra-card")
        card_surface.set_border_width(12)
        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        title = self.Gtk.Label(label=profile.name, xalign=0)
        title.set_ellipsize(app.Pango.EllipsizeMode.END)
        title.set_hexpand(True)
        title.get_style_context().add_class("kobra-section")
        header.pack_start(title, True, True, 0)
        status = self.Gtk.Label(xalign=1)
        status.get_style_context().add_class("kobra-muted")
        header.pack_end(status, False, False, 0)
        card_surface.pack_start(header, False, False, 0)

        connection = (
            f"Cloud · ID {getattr(profile.args, 'cloud_printer_id', None)}"
            if getattr(profile.args, "mode", "lan") == "cloud"
            else f"LAN · {getattr(profile.args, 'ip', '')}"
        )
        identity = self.Gtk.Label(label=connection, xalign=0)
        identity.get_style_context().add_class("kobra-muted")
        card_surface.pack_start(identity, False, False, 0)
        job = self.Gtk.Label(xalign=0)
        job.set_ellipsize(app.Pango.EllipsizeMode.MIDDLE)
        job.set_selectable(True)
        card_surface.pack_start(job, False, False, 0)
        progress = self.Gtk.ProgressBar()
        progress.set_show_text(True)
        card_surface.pack_start(progress, False, False, 0)
        detail = self.Gtk.Label(xalign=0)
        detail.set_line_wrap(True)
        detail.get_style_context().add_class("kobra-muted")
        card_surface.pack_start(detail, False, False, 0)

        actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        open_button = self.Gtk.Button(label=self.text["fleet_open"])
        open_button.get_style_context().add_class("kobra-secondary")
        open_button.connect("clicked", lambda *_args, target=app: self._open_osd(target))
        actions.pack_start(open_button, False, False, 0)
        remove_button = None
        if profile.is_saved:
            remove_button = self.Gtk.Button(label=self.text["fleet_remove"])
            remove_button.get_style_context().add_class("kobra-link")
            remove_button.connect("clicked", lambda *_args, target=profile: self._remove(target))
            actions.pack_end(remove_button, False, False, 0)
        card_surface.pack_start(actions, False, False, 0)
        self.list_box.pack_start(card_surface, False, False, 0)
        self._cards.append(
            {
                "profile": profile,
                "app": app,
                "surface": card_surface,
                "status": status,
                "job": job,
                "progress": progress,
                "detail": detail,
                "open": open_button,
                "remove": remove_button,
            }
        )

    def _open_osd(self, app: Any) -> None:
        if getattr(app, "_closing", False):
            return
        app.window.show_all()
        app.window.present()

    def _remove(self, profile: RuntimePrinterProfile) -> None:
        if len(self._cards) <= 1:
            self._message(self.text["fleet_remove_last"])
            return
        dialog = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=self.Gtk.MessageType.WARNING,
            buttons=self.Gtk.ButtonsType.CANCEL,
            text=self.text["fleet_remove_confirm"].format(name=profile.name),
        )
        dialog.add_button(self.text["fleet_remove"], self.Gtk.ResponseType.OK)
        response = dialog.run()
        dialog.destroy()
        if response != self.Gtk.ResponseType.OK or self._remove_profile is None:
            return
        try:
            self._remove_profile(profile.profile_id)
        except (OSError, ValueError) as exc:
            self._message(str(exc))
            return
        card = next((item for item in self._cards if item["profile"].profile_id == profile.profile_id), None)
        if card is None:
            return
        if not getattr(card["app"], "_closing", False):
            card["app"].close()
        card["surface"].destroy()
        self._cards.remove(card)

    def _message(self, message: str) -> None:
        dialog = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=self.Gtk.MessageType.INFO,
            buttons=self.Gtk.ButtonsType.CLOSE,
            text=message,
        )
        dialog.run()
        dialog.destroy()

    def _delete_event(self, *_args: Any) -> bool:
        self.close()
        return True
