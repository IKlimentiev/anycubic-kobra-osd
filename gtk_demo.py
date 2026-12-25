"""Isolated interactive demonstration using the production GtkOSD renderer."""

from __future__ import annotations

from argparse import Namespace
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from config import AppConfig
from demo_scenarios import DemoPlayback, SCENARIOS, demo_snapshot
from kobra_osd import GtkOSD


TEXT = {
    "ru": {
        "badge": "ДЕМОНСТРАЦИЯ",
        "hint": "Пример данных · без подключения к принтеру",
        "play": "Продолжить",
        "pause": "Пауза",
        "previous": "Предыдущее состояние",
        "next": "Следующее состояние",
        "speed": "Скорость",
        "sample": "Образец камеры",
        "keys": "← / → состояния · Пробел пауза · D подробности · Esc закрыть",
        "counter": "{index} из {total}",
        "sample_label": "ОБРАЗЕЦ · НЕ ПРЯМОЙ ЭФИР",
        "action_preview": "Демонстрация: команда не отправлена",
    },
    "en": {
        "badge": "DEMONSTRATION",
        "hint": "Sample data · no printer connection",
        "play": "Play",
        "pause": "Pause",
        "previous": "Previous state",
        "next": "Next state",
        "speed": "Speed",
        "sample": "Camera sample",
        "keys": "← / → states · Space pause · D details · Esc close",
        "counter": "{index} of {total}",
        "sample_label": "SAMPLE · NOT LIVE VIDEO",
        "action_preview": "Demo: no command was sent",
    },
}


class DemoOSD(GtkOSD):
    """Keep demo storage, actions, time, and lifecycle local to this window."""

    CONTROL_HEIGHT = 192

    def __init__(
        self,
        *,
        language: str = "ru",
        mode: str = "lan",
        geometry: str = "520x470+20+20",
        camera: bool = False,
        fleet_managed: bool = False,
    ):
        self.playback = DemoPlayback()
        self._demo_ready = False
        self._demo_source: int | None = None
        self._demo_storage = TemporaryDirectory(prefix="kobra-demo-")
        root = Path(self._demo_storage.name)
        self.demo_text = TEXT[language]
        args = Namespace(**asdict(AppConfig()))
        args.language, args.mode, args.geometry, args.opacity = language, mode, geometry, 1.0
        args.save_window_position = False
        args.notifications = False
        args.low_spool_alerts = False
        args.profile_name = self.demo_text["badge"]
        try:
            super().__init__(
                args,
                history_path=root / "history.sqlite3",
                telemetry_path=root / "timeline.sqlite3",
                annotation_path=root / "annotations.sqlite3",
                attachment_dir=root / "photos",
                timelapse_dir=root / "videos",
                launcher_progress=None,
                start_hidden=True,
                fleet_managed=fleet_managed,
            )
            self.window.set_title(f"Anycubic OSD · {self.demo_text['badge']}")
            self._xapp = None
            self._build_demo_controls(camera)
            self._demo_ready = True
            self._refresh_demo()
            self.window.show_all()
            # GtkOSD first creates the demo window hidden so its controls can
            # be assembled. Reapply the requested X11 position after mapping;
            # some window managers otherwise center this newly shown window.
            self.GLib.idle_add(self._apply_window_geometry)
            self._update_accessible_controls()
            self._schedule_demo()
        except Exception:
            if hasattr(self, "_closing") and hasattr(self, "area"):
                self.close()
            else:
                self._demo_storage.cleanup()
            raise

    def _clock(self) -> float:
        return self.playback.now

    def _build_demo_controls(self, camera: bool) -> None:
        Gtk = self.Gtk
        self.window.remove(self.content_scroll)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.get_style_context().add_class("kobra-window")
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.set_border_width(20)
        title_row = Gtk.Box(spacing=8)
        badge = Gtk.Label(label=self.demo_text["badge"], xalign=0)
        badge.get_style_context().add_class("kobra-section")
        title_row.pack_start(badge, True, True, 0)
        self._demo_counter = Gtk.Label()
        self._demo_counter.get_style_context().add_class("kobra-muted")
        title_row.pack_end(self._demo_counter, False, False, 0)
        panel.pack_start(title_row, False, False, 0)
        hint = Gtk.Label(label=self.demo_text["hint"], xalign=0)
        hint.get_style_context().add_class("kobra-muted")
        panel.pack_start(hint, False, False, 0)
        self._demo_selector = Gtk.ComboBoxText()
        self._demo_selector.set_name("kobra-demo-scenario")
        for scenario in SCENARIOS:
            self._demo_selector.append(scenario.key, scenario.title(self.language))
        self._demo_selector.set_active(self.playback.index)
        self._demo_selector.get_accessible().set_name(self.demo_text["next"])
        self._demo_selector.connect("changed", self._select_demo)
        panel.pack_start(self._demo_selector, False, False, 0)
        controls = Gtk.Box(spacing=8)
        for text, tooltip, direction in (("←", "previous", -1), ("→", "next", 1)):
            button = Gtk.Button(label=text)
            button.get_style_context().add_class("kobra-secondary")
            button.set_tooltip_text(self.demo_text[tooltip])
            button.get_accessible().set_name(self.demo_text[tooltip])
            button.connect("clicked", lambda _button, step=direction: self._step_demo(step))
            controls.pack_start(button, False, False, 0)
        self._demo_play = Gtk.Button()
        self._demo_play.get_style_context().add_class("kobra-primary")
        self._demo_play.connect("clicked", self._toggle_demo)
        controls.pack_start(self._demo_play, True, True, 0)
        self._demo_speed = Gtk.ComboBoxText()
        for speed in DemoPlayback.SPEEDS:
            self._demo_speed.append(str(speed), f"{speed:g}×")
        self._demo_speed.set_active_id("1.0")
        self._demo_speed.set_tooltip_text(self.demo_text["speed"])
        self._demo_speed.get_accessible().set_name(self.demo_text["speed"])
        self._demo_speed.connect("changed", self._speed_demo)
        controls.pack_start(self._demo_speed, False, False, 0)
        self._demo_camera = Gtk.CheckButton(label=self.demo_text["sample"])
        self._demo_camera.set_active(camera)
        self._demo_camera.connect("toggled", self._camera_demo)
        controls.pack_start(self._demo_camera, False, False, 0)
        panel.pack_start(controls, False, False, 0)
        keys = Gtk.Label(label=self.demo_text["keys"], xalign=0)
        keys.get_style_context().add_class("kobra-muted")
        keys.set_line_wrap(True)
        panel.pack_start(keys, False, False, 0)
        root.pack_start(panel, False, False, 0)
        root.pack_start(self.content_scroll, True, True, 0)
        self.window.add(root)
        self._camera_demo()

    def _refresh_demo(self) -> None:
        self.snapshot = demo_snapshot(
            self.playback.scenario.key,
            now=self._clock(),
            started_at=self.playback.started_at,
            language=self.language,
        )
        age = 90 if self.playback.scenario.key == "stale" else 0
        self._last_snapshot_at = self._clock() - age
        self._visual_phase_elapsed(self._fresh_visual_phase())
        if self.args.camera:
            self._camera_frame_times.clear()
            self._camera_frame_times.append(self._clock())
        self._sync_display_size()
        self._update_accessible_summary()
        self._update_accessible_controls()
        self.area.queue_draw()
        if not self._demo_ready:
            return
        if self._demo_selector.get_active() != self.playback.index:
            self._demo_selector.handler_block_by_func(self._select_demo)
            self._demo_selector.set_active(self.playback.index)
            self._demo_selector.handler_unblock_by_func(self._select_demo)
        self._demo_play.set_label(self.demo_text["pause" if self.playback.playing else "play"])
        self._demo_counter.set_text(
            self.demo_text["counter"].format(index=self.playback.index + 1, total=len(SCENARIOS))
        )

    def _schedule_demo(self) -> None:
        if self._demo_source is not None:
            self.GLib.source_remove(self._demo_source)
            self._demo_source = None
        if self.playback.playing and not self._closing:
            interval = self.ACTIVITY_FRAME_MS if self._animations_enabled() else 250
            self._demo_source = self.GLib.timeout_add(interval, self._demo_tick)

    def _demo_tick(self) -> bool:
        self._demo_source = None
        if self._closing:
            return False
        self.playback.tick()
        self._refresh_demo()
        self._schedule_demo()
        return False

    def _select_demo(self, *_args: Any) -> None:
        index = self._demo_selector.get_active()
        if index < 0:
            return
        self.playback.select(index)
        self._visual_phase_signature = None
        self._refresh_demo()

    def _step_demo(self, direction: int) -> None:
        self.playback.step(direction)
        self._visual_phase_signature = None
        self._refresh_demo()
        self._schedule_demo()

    def _toggle_demo(self, *_args: Any) -> None:
        self.playback.set_playing(not self.playback.playing)
        self._refresh_demo()
        self._schedule_demo()

    def _speed_demo(self, *_args: Any) -> None:
        self.playback.set_speed(float(self._demo_speed.get_active_id()))
        self._refresh_demo()

    def _camera_demo(self, *_args: Any) -> None:
        self.args.camera = self._demo_camera.get_active()
        if self.args.camera and self._camera_pixbuf is None:
            # A bundled vector illustration, decoded locally through GdkPixbuf.
            svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="460" height="259">
              <rect width="460" height="259" fill="#152330"/>
              <path d="M65 220 L140 140 L395 140 L350 220 Z" fill="#354454" stroke="#bdc7d3"/>
              <path d="M145 145 L145 90 L215 65 L280 90 L280 145 L215 175 Z" fill="#3f7883" stroke="#77cbd3"/>
              <path d="M145 90 L215 120 L280 90 M215 120 L215 175" fill="none" stroke="#77cbd3"/>
              <path d="M75 195 V40 H380 V195 M75 80 H380" fill="none" stroke="#bdc7d3" stroke-width="5"/>
              <text x="230" y="245" text-anchor="middle" fill="#f3f5f7" font-family="sans-serif" font-size="13">{self.demo_text["sample_label"]}</text>
            </svg>"""
            loader = self.GdkPixbuf.PixbufLoader.new_with_type("svg")
            loader.write(svg.encode("utf-8"))
            loader.close()
            self._camera_pixbuf = loader.get_pixbuf()
        # A sample is not a measured live stream: leave FPS/resolution badges unset.
        self._sync_display_size()
        self._update_accessible_controls()
        self.area.queue_draw()

    def _key_press(self, widget: Any, event: Any) -> bool:
        if event.keyval in (self.Gdk.KEY_Left, self.Gdk.KEY_Right):
            self._step_demo(-1 if event.keyval == self.Gdk.KEY_Left else 1)
            return True
        focus = self.window.get_focus()
        if event.keyval == self.Gdk.KEY_space and not isinstance(focus, (self.Gtk.Button, self.Gtk.ComboBox)):
            self._toggle_demo()
            return True
        if event.keyval in (self.Gdk.KEY_Tab, self.Gdk.KEY_ISO_Left_Tab):
            return False
        return super()._key_press(widget, event)

    def _workarea_height(self) -> int:
        return max(200, super()._workarea_height() - self.CONTROL_HEIGHT)

    def _sync_display_size(self) -> None:
        previous = (self._area_height, self._viewport_height)
        super()._sync_display_size()
        if self._demo_ready and previous != (self._area_height, self._viewport_height):
            self.window.resize(self.WIDTH, self._viewport_height + self.CONTROL_HEIGHT)

    def _update_accessible_controls(self) -> None:
        super()._update_accessible_controls()
        for key in ("settings", "history"):
            button = self._accessible_controls[key]
            button.set_no_show_all(True)
            button.hide()

    def _can_send_printer_command(self) -> bool:
        """Enable sample actions only for fresh connected demo snapshots."""
        return bool(self.snapshot.connected and self._snapshot_is_fresh())

    def _send_inline_command(self, _action: str, _options: dict[str, Any]) -> None:
        """Keep the demo interactive without ever sending printer commands."""
        self._set_inline_status(self.demo_text["action_preview"], "MUTED")
        self._inline_mode = None
        self._inline_confirmation = None
        self._inline_row_signature = None
        self._update_accessible_controls()
        self.area.queue_draw()

    def _start_workers(self) -> None:
        """Demo data is assigned locally; no PrinterSession or collector is opened."""

    def _install_timers(self) -> None:
        """Only the demo playback owns a timer, and only while playing."""

    def _sync_activity_animation(self) -> None:
        pass

    def _check_low_spool_notifications(self, *, force: bool = False) -> None:
        pass

    def update(self, snapshot: Any) -> None:
        """Ignore external updates; never run the production session recorder."""

    def open_settings(self, *_args: Any) -> None:
        pass

    def open_history(self, *_args: Any) -> None:
        pass

    def open_spools(self, *_args: Any) -> None:
        pass

    def _draw_history_icon(self, *_args: Any) -> None:
        pass

    def _draw_settings_icon(self, *_args: Any) -> None:
        pass

    def _draw_controls_icon(self, *_args: Any) -> None:
        pass

    def close(self) -> None:
        if self._demo_source is not None:
            self.GLib.source_remove(self._demo_source)
            self._demo_source = None
        super().close()
        self._demo_storage.cleanup()


def run_demo(args: Namespace) -> None:
    app = DemoOSD(language=args.language, mode=args.mode, geometry=args.geometry, camera=args.camera)
    try:
        app.Gtk.main()
    except KeyboardInterrupt:
        app.close()
