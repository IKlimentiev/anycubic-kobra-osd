"""GTK dialog for opening and deleting finalized local timelapse videos."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from timelapse import TimelapseManager, TimelapseVideo


class GtkTimelapseLibrary:
    """Present the local video library without involving printer transport."""

    def __init__(self, owner: Any, manager: TimelapseManager) -> None:
        self.owner = owner
        self.manager = manager
        self.Gtk = owner.Gtk
        self.window = self.Gtk.Dialog(
            title=owner.labels["timelapse_library_title"],
            transient_for=owner.window,
            flags=self.Gtk.DialogFlags.DESTROY_WITH_PARENT,
        )
        owner.timelapse_window = self.window
        owner._set_keep_above(self.window, True)
        self.window.set_name("kobra-timelapse-library")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_modal(False)
        self.window.set_default_size(520, 360)
        self.window.connect("destroy", self._closed)
        self.window.add_button(owner.labels["timelapse_library_close"], self.Gtk.ResponseType.CLOSE)
        self.window.connect("response", lambda *_args: self.window.destroy())
        content = self.window.get_content_area()
        content.set_spacing(owner.G.FORM_ROW_GAP)
        content.set_margin_top(owner.G.OUTER)
        content.set_margin_bottom(owner.G.OUTER)
        content.set_margin_start(owner.G.SETTINGS_MARGIN)
        content.set_margin_end(owner.G.SETTINGS_MARGIN)
        self.listbox = self.Gtk.ListBox()
        self.listbox.set_selection_mode(self.Gtk.SelectionMode.NONE)
        self.listbox.set_name("kobra-timelapse-list")
        scroll = self.Gtk.ScrolledWindow()
        scroll.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scroll.set_shadow_type(self.Gtk.ShadowType.NONE)
        scroll.set_min_content_height(220)
        scroll.add(self.listbox)
        content.pack_start(scroll, True, True, 0)
        self.refresh()
        self.window.show_all()

    def _closed(self, *_args: Any) -> None:
        if self.owner.timelapse_window is self.window:
            self.owner.timelapse_window = None

    def refresh(self) -> None:
        for row in self.listbox.get_children():
            self.listbox.remove(row)
            row.destroy()
        videos = self.manager.videos()
        if not videos:
            label = self.Gtk.Label(label=self.owner.labels["timelapse_library_empty"], xalign=0)
            label.set_line_wrap(True)
            label.get_style_context().add_class("kobra-muted")
            self.listbox.add(label)
        else:
            for video in videos:
                self.listbox.add(self._video_row(video))
        self.listbox.show_all()

    def _video_row(self, video: TimelapseVideo) -> Any:
        row = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.owner.G.CONTROL_GAP)
        row.get_style_context().add_class("kobra-card")
        row.set_margin_top(3)
        row.set_margin_bottom(3)
        row.set_margin_start(3)
        row.set_margin_end(3)
        details = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=2)
        details.set_hexpand(True)
        name = self.Gtk.Label(label=video.name, xalign=0)
        name.set_ellipsize(self.owner.Pango.EllipsizeMode.MIDDLE)
        name.set_selectable(True)
        name.get_style_context().add_class("kobra-form-label")
        modified = datetime.fromtimestamp(video.modified_at).strftime("%Y-%m-%d %H:%M")
        size_mb = video.size_bytes / (1024 * 1024)
        meta = self.Gtk.Label(label=f"{modified} · {size_mb:.1f} MB", xalign=0)
        meta.get_style_context().add_class("kobra-muted")
        details.pack_start(name, False, False, 0)
        details.pack_start(meta, False, False, 0)
        row.pack_start(details, True, True, 0)
        open_button = self.Gtk.Button(label=self.owner.labels["timelapse_library_open"])
        open_button.get_style_context().add_class("kobra-secondary")
        open_button.connect("clicked", self._open_video, video)
        row.pack_start(open_button, False, False, 0)
        delete_button = self.Gtk.Button(label=self.owner.labels["timelapse_library_delete"])
        delete_button.get_style_context().add_class("kobra-danger")
        delete_button.connect("clicked", self._delete_video, video)
        row.pack_start(delete_button, False, False, 0)
        return row

    def _open_video(self, _button: Any, video: TimelapseVideo) -> None:
        try:
            self.Gtk.show_uri_on_window(
                self.window,
                (self.manager.root / video.name).as_uri(),
                self.owner.Gdk.CURRENT_TIME,
            )
        except Exception:
            dialog = self.Gtk.MessageDialog(
                transient_for=self.window,
                modal=True,
                message_type=self.Gtk.MessageType.WARNING,
                buttons=self.Gtk.ButtonsType.OK,
                text=self.owner.labels["timelapse_library_open_error"],
            )
            dialog.run()
            dialog.destroy()

    def _delete_video(self, _button: Any, video: TimelapseVideo) -> None:
        confirm = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=self.Gtk.MessageType.WARNING,
            buttons=self.Gtk.ButtonsType.YES_NO,
            text=self.owner.labels["timelapse_library_delete_confirm"],
        )
        confirm.set_title(self.owner.labels["timelapse_library_delete_title"])
        response = confirm.run()
        confirm.destroy()
        if response == self.Gtk.ResponseType.YES:
            self.manager.delete_video(video.name)
            self.refresh()
