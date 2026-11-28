#!/usr/bin/env python3
"""Read-only compact OSD for Anycubic Kobra S1 LAN Mode."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import queue
import subprocess
import threading
import tkinter as tk
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

import aiohttp
from anycubic_lan import AnycubicLanClient, handshake


LOGGER = logging.getLogger(__name__)


UI_TEXT = {
    "ru": {
        "connecting": "ПОДКЛЮЧЕНИЕ",
        "online": "ОНЛАЙН",
        "no_connection": "НЕТ СВЯЗИ",
        "printing": "ПЕЧАТЬ",
        "finished": "ГОТОВО",
        "paused": "ПАУЗА",
        "busy": "ЗАНЯТ",
        "ready": "ГОТОВ",
        "eta": "ОСТ.",
        "layer": "СЛОЙ",
        "nozzle": "СОПЛО",
        "bed": "СТОЛ",
        "fan": "ВЕНТИЛЯТОР",
        "speed": "СКОРОСТЬ",
        "color": "ЦВЕТ",
        "material": "МАТ",
        "ace": "ACE",
        "print_time": "ВРЕМЯ ПЕЧАТИ",
        "remaining": "ОСТАЛОСЬ",
        "layers": "СЛОИ",
        "nozzle_label": "СОПЛО",
        "bed_label": "СТОЛ",
        "camera_connecting": "КАМЕРА · подключение…",
        "camera_hide": "КАМЕРА · V скрыть",
        "camera_show": "КАМЕРА · V показать",
        "connection_error": "Ошибка соединения",
        "silent": "Тихий",
        "standard": "Стандарт",
        "sport": "Спорт",
    },
    "en": {
        "connecting": "CONNECTING",
        "online": "ONLINE",
        "no_connection": "OFFLINE",
        "printing": "PRINTING",
        "finished": "DONE",
        "paused": "PAUSED",
        "busy": "BUSY",
        "ready": "READY",
        "eta": "LEFT",
        "layer": "LAYER",
        "nozzle": "NOZZLE",
        "bed": "BED",
        "fan": "FAN",
        "speed": "SPEED",
        "color": "COLOR",
        "material": "MAT",
        "ace": "ACE",
        "print_time": "PRINT TIME",
        "remaining": "LEFT",
        "layers": "LAYERS",
        "nozzle_label": "NOZZLE",
        "bed_label": "BED",
        "camera_connecting": "CAMERA · connecting…",
        "camera_hide": "CAMERA · V to hide",
        "camera_show": "CAMERA · V to show",
        "connection_error": "Connection error",
        "silent": "Silent",
        "standard": "Standard",
        "sport": "Sport",
    },
}


@dataclass
class Snapshot:
    connected: bool = False
    status: str = "Подключение…"
    job: str = "—"
    progress: float | None = None
    remaining: str = "—"
    layers: str = "—"
    nozzle: str = "—"
    nozzle_target: str = "—"
    bed: str = "—"
    bed_target: str = "—"
    print_time: str = "—"
    supplies_usage: str = "—"
    fan: str = "—"
    speed: str = "—"
    filament_color: tuple[int, int, int] | None = None
    ace_boxes: tuple[tuple[str, str, tuple[tuple[int, int, int] | None, ...], int | None], ...] = ()
    error: str = ""


def pick(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        value = obj
        for part in name.split("."):
            value = value.get(part) if isinstance(value, dict) else getattr(value, part, None)
            if value is None:
                break
        if value is not None:
            return value
    return default


def temp(value: Any) -> str:
    result = number(value)
    return f"{result:.0f}°C" if result is not None else "—"


def temp_pair(current: Any, target: Any) -> str:
    current_text = current if isinstance(current, str) else temp(current)
    target_text = target if isinstance(target, str) else temp(target)
    if current_text == "—":
        return "—"
    if target_text == "—" or target_text == current_text:
        return current_text
    return f"{current_text}/{target_text}"


def duration(value: Any) -> str:
    if value is None:
        return "—"
    try:
        # anycubic-lan exposes remain_time in minutes (the printer protocol's unit).
        seconds = max(0, int(float(value) * 60))
    except (TypeError, ValueError):
        return str(value)
    return str(timedelta(seconds=seconds)).replace(" days, ", "д ")


def number(value: Any, default: float | None = None) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result == result else default


def progress_value(value: Any) -> float | None:
    result = number(value)
    if result is None:
        return None
    if 0 <= result <= 1:
        result *= 100
    return max(0, min(100, result))


def fan_text(value: Any) -> str:
    result = number(value)
    if result is None:
        return "—"
    return f"{max(0, min(100, result)):.0f}%"


def filament_color(boxes: Any, channel_no: Any = None, channel_loaded_slots: Any = None) -> tuple[int, int, int] | None:
    """Return the RGB color of the filament currently feeding the printer."""
    candidates = list(boxes or ())
    if channel_no is not None and channel_loaded_slots:
        try:
            channel_slot = int(channel_no) - 1
            candidates = [
                box for box, loaded_slot in zip(candidates, channel_loaded_slots)
                if loaded_slot == channel_slot
            ] or candidates
        except (TypeError, ValueError):
            pass
    for box in candidates:
        slot = pick(box, "loaded_slot")
        if slot is None:
            continue
        try:
            selected = pick(box, "slots", default=())[slot]
            raw_color = pick(selected, "color")
            if isinstance(raw_color, (tuple, list)) and len(raw_color) == 3:
                values = tuple(int(channel) for channel in raw_color)
                if all(0 <= channel <= 255 for channel in values):
                    return values
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue
    return None


def ace_data(boxes: Any) -> tuple[tuple[str, str, tuple[tuple[int, int, int] | None, ...], int | None], ...]:
    """Return compact display data for up to two ACE boxes."""
    result = []
    for box_index, box in enumerate(list(boxes or ())[:2], start=1):
        slots = list(pick(box, "slots", default=()) or ())[:4]
        loaded_slot = pick(box, "loaded_slot")
        try:
            loaded_slot = int(loaded_slot) if loaded_slot is not None else None
        except (TypeError, ValueError):
            loaded_slot = None
        material = "—"
        if loaded_slot is not None and 0 <= loaded_slot < len(slots):
            material = str(pick(slots[loaded_slot], "material", "type", default="—") or "—")
        colors = []
        for slot in slots:
            raw_color = pick(slot, "color")
            if isinstance(raw_color, (tuple, list)) and len(raw_color) == 3:
                try:
                    values = tuple(int(channel) for channel in raw_color)
                    colors.append(values if all(0 <= channel <= 255 for channel in values) else None)
                except (TypeError, ValueError):
                    colors.append(None)
            else:
                colors.append(None)
        result.append((f"A{box_index}", material, tuple(colors), loaded_slot))
    return tuple(result)


class Monitor:
    def __init__(self, ip: str, poll: int, publish: Callable[[Snapshot], None], stop_event: threading.Event):
        self.ip = ip
        self.poll = poll
        self.publish = publish
        self.stop_event = stop_event

    async def _wait(self, seconds: float) -> None:
        await asyncio.to_thread(self.stop_event.wait, seconds)

    async def run(self) -> None:
        while not self.stop_event.is_set():
            client = None
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    info = await handshake(session, self.ip)
                client = AnycubicLanClient(info)

                def state_listener(state: Any) -> None:
                    job = pick(state, "job", "print")
                    progress = progress_value(pick(job, "progress", "percent", default=pick(state, "progress")))
                    current_layer = pick(job, "current_layer", "layer", default=pick(state, "current_layer"))
                    total_layer = pick(job, "total_layers", "layers", default=pick(state, "total_layers"))
                    raw_status = str(pick(job, "state", default=pick(state, "printer_state", "status", "state", default="Готов")))
                    status = {
                        "printing": "Печать",
                        "busy": "Занят",
                        "paused": "Пауза",
                        "finish": "Завершено",
                        "finished": "Завершено",
                        "idle": "Готов",
                    }.get(raw_status.lower(), raw_status)
                    fan = fan_text(pick(state, "fans.fan_speed_pct", "fan_speed_pct"))
                    speed_mode = pick(state, "speed_mode")
                    speed = pick(speed_mode, "name", default=None)
                    speed = speed.upper() if isinstance(speed, str) else None
                    self.publish(Snapshot(
                        connected=True,
                        status=status,
                        job=str(pick(job, "name", "file_name", "filename", default="—")),
                        progress=progress,
                        remaining=duration(pick(job, "remaining", "remain_time", "time_remaining")),
                        layers=f"{current_layer}/{total_layer}" if current_layer is not None and total_layer is not None else "—",
                        nozzle=temp(pick(state, "temperatures.nozzle", "nozzle_temperature", "nozzle")),
                        nozzle_target=temp(pick(state, "temperatures.nozzle_target", "nozzle_target_temperature")),
                        bed=temp(pick(state, "temperatures.bed", "bed_temperature", "bed")),
                        bed_target=temp(pick(state, "temperatures.bed_target", "bed_target_temperature")),
                        print_time=duration(pick(job, "print_time", "elapsed_time", "time_elapsed")),
                        supplies_usage=str(pick(job, "supplies_usage", "material_used", default="—")),
                        fan=fan,
                        speed=speed or "—",
                        filament_color=filament_color(
                            pick(state, "ace_boxes", default=()) or (),
                            pick(state, "channel_no"),
                            pick(state, "channel_loaded_slots"),
                        ),
                        ace_boxes=ace_data(pick(state, "ace_boxes", default=()) or ()),
                    ))

                client.add_state_listener(state_listener)
                client.add_connection_listener(lambda up: self.publish(Snapshot(connected=up, status="Онлайн" if up else "Связь потеряна")))
                await client.connect()
                while not self.stop_event.is_set():
                    await client.query_all()
                    await self._wait(self.poll)
            except Exception as exc:  # connection failures must not kill the OSD
                if self.stop_event.is_set():
                    break
                message = str(exc) or exc.__class__.__name__
                LOGGER.warning("Printer connection failed: %s", message)
                self.publish(Snapshot(status="Нет связи", error=message[:90]))
                await self._wait(5)
            finally:
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass


class CameraStream:
    """Decode the printer's local FLV camera stream into Tk-friendly PPM frames."""

    def __init__(self, url: str, publish: Callable[[bytes], None], stop_event: threading.Event):
        self.url = url
        self.publish = publish
        self.stop_event = stop_event
        self.process: subprocess.Popen[bytes] | None = None

    def run(self) -> None:
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", self.url,
            "-vf", "fps=5,scale=460:259:force_original_aspect_ratio=decrease,pad=460:259:(ow-iw)/2:(oh-ih)/2:color=black",
            "-f", "image2pipe", "-vcodec", "ppm", "-",
        ]
        while not self.stop_event.is_set():
            try:
                self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                assert self.process.stdout is not None
                while not self.stop_event.is_set():
                    if self.process.stdout.readline().strip() != b"P6":
                        if self.process.poll() is not None:
                            break
                        continue
                    dimensions = self.process.stdout.readline().split()
                    maximum = self.process.stdout.readline().strip()
                    if len(dimensions) != 2 or maximum != b"255":
                        continue
                    width, height = (int(value) for value in dimensions)
                    payload = self.process.stdout.read(width * height * 3)
                    if len(payload) != width * height * 3:
                        break
                    self.publish(b"P6\n" + b"%d %d\n255\n" % (width, height) + payload)
            except (OSError, ValueError) as exc:
                LOGGER.warning("Camera stream failed: %s", exc)
            finally:
                self._terminate_process()
            self.stop_event.wait(2)

    def _terminate_process(self) -> None:
        process = self.process
        self.process = None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()

    def stop(self) -> None:
        self.stop_event.set()
        self._terminate_process()


class OSD:
    WIDTH = 520
    COMPACT_HEIGHT = 470
    CAMERA_HEIGHT = 780
    BG = "#080a0d"
    PANEL = "#14171c"
    CARD = "#1b1f25"
    TRACK = "#2a2e34"
    BORDER = "#343941"
    TEXT = "#e8e8e6"
    MUTED = "#96999d"
    ACCENT = "#aeb8c2"
    GREEN = "#9fd6aa"
    AMBER = "#d8b27c"
    RED = "#dc939d"
    PANEL_RADIUS = 10
    CARD_RADIUS = 7
    PILL_RADIUS = 7

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.language = args.language
        self.labels = UI_TEXT[self.language]
        self.root = tk.Tk()
        self.root.title("Kobra S1 OSD")
        self.root.configure(bg=self.BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", args.opacity)
        self.root.resizable(False, False)
        self.root.minsize(self.WIDTH, self.CAMERA_HEIGHT if args.camera else self.COMPACT_HEIGHT)
        self._stop_event = threading.Event()
        self._monitor: Monitor | None = None
        self._monitor_thread: threading.Thread | None = None
        self._camera_thread: threading.Thread | None = None
        self.camera: CameraStream | None = None
        if args.fullscreen:
            self.root.attributes("-fullscreen", True)
        else:
            if args.camera:
                position = args.geometry[args.geometry.find("+"):] if "+" in args.geometry else "+20+20"
                self.root.geometry(f"{self.WIDTH}x{self.CAMERA_HEIGHT}{position}")
            else:
                self.root.geometry(args.geometry)
        self.root.bind("<Escape>", lambda _event: self.close())
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<ButtonPress-1>", self._drag_start)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.after(1500, self._keep_on_top)
        self._updates: queue.Queue[Snapshot] = queue.Queue()
        self._camera_frames: queue.Queue[bytes] = queue.Queue(maxsize=2)
        self._camera_photo: tk.PhotoImage | None = None
        self.root.after(100, self._drain_updates)

        self.canvas = tk.Canvas(self.root, width=self.WIDTH, height=self.CAMERA_HEIGHT if args.camera else self.COMPACT_HEIGHT, bg=self.BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self._draw_ui()
        self._monitor = Monitor(args.ip, args.poll, self.update, self._stop_event)
        self._monitor_thread = threading.Thread(target=lambda: asyncio.run(self._monitor.run()), daemon=True)
        self._monitor_thread.start()
        if args.camera:
            self.camera = CameraStream(f"http://{args.ip}:18088/flv", self.update_camera, self._stop_event)
            self._camera_thread = threading.Thread(target=self.camera.run, daemon=True)
            self._camera_thread.start()
            self.root.bind("<Key-v>", self._toggle_camera)
            self.root.bind("<Key-V>", self._toggle_camera)

    def _draw_ui(self) -> None:
        # A deliberately plain HUD surface: no decorative blob shape and no
        # tightly packed cards. The rectangular layout stays legible at any
        # desktop scaling factor.
        self._rounded_box(10, 10, 510, 460, fill=self.PANEL, outline=self.BORDER, radius=self.PANEL_RADIUS)
        self._draw_brand_icon(31, 31)
        self.canvas.create_text(52, 31, text="KOBRA S1", anchor="w", fill=self.MUTED, font=("DejaVu Sans", 9, "bold"))
        self.canvas.create_text(487, 31, text="×", tags=("close",), anchor="center", fill=self.MUTED, font=("DejaVu Sans", 14))
        self.canvas.tag_bind("close", "<Button-1>", lambda _event: self.close())
        self.status_pill_bg = self._rounded_box(375, 19, 472, 43, fill=self.CARD, outline=self.BORDER, radius=self.PILL_RADIUS)
        self.status_item = self.canvas.create_text(423, 31, text=self.labels["connecting"], anchor="center", fill=self.TEXT, font=("DejaVu Sans", 8, "bold"))

        self.job_item = self.canvas.create_text(30, 61, text="—", anchor="nw", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))
        self.job_meta_item = self.canvas.create_text(30, 89, text="", anchor="nw", fill=self.MUTED, font=("DejaVu Sans", 8))
        self.progress_item = self.canvas.create_text(30, 130, text="—", anchor="w", fill=self.ACCENT, font=("DejaVu Sans", 25, "bold"))
        self.canvas.create_rectangle(135, 125, 490, 135, fill=self.TRACK, outline="")
        self.bar_fill = self.canvas.create_rectangle(135, 125, 135, 135, fill=self.ACCENT, outline="")

        self.metric_items: list[int] = []
        metric_cards = (
            (30, 158, 254, 208, self.labels["remaining"]),
            (266, 158, 490, 208, self.labels["layers"]),
            (30, 222, 254, 272, self.labels["nozzle_label"]),
            (266, 222, 490, 272, self.labels["bed_label"]),
        )
        for left, top, right, bottom, label in metric_cards:
            self._rounded_box(left, top, right, bottom, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS)
            self.canvas.create_text(left + 12, top + 13, text=label, anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
            item = self.canvas.create_text(left + 12, top + 34, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 12, "bold"))
            self.metric_items.append(item)
        bottom_cards = (
            (30, 290, 174, 338, self.labels["fan"]),
            (186, 290, 334, 338, self.labels["speed"]),
            (346, 290, 490, 338, self.labels["color"]),
        )
        for left, top, right, bottom, label in bottom_cards:
            if label == self.labels["color"]:
                self.color_card = self._rounded_box(left, top, right, bottom, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS)
                self.color_label_item = self.canvas.create_text(left + 12, top + 12, text=label, anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
            else:
                self._rounded_box(left, top, right, bottom, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS)
                self.canvas.create_text(left + 12, top + 12, text=label, anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
        self.fan_item = self.canvas.create_text(42, 322, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))
        self.speed_item = self.canvas.create_text(198, 322, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))

        self._rounded_box(30, 350, 490, 438, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS)
        self.canvas.create_text(42, 366, text=self.labels["ace"], anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
        self.ace_items: list[tuple[int, list[int], int]] = []
        for row in range(2):
            y = 395 + row * 30
            material_item = self.canvas.create_text(42, y, text="", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 9, "bold"), state="hidden")
            dots = []
            for slot in range(4):
                x = 145 + slot * 24
                dots.append(self.canvas.create_oval(x - 6, y - 6, x + 6, y + 6, fill=self.PANEL, outline=self.BORDER, width=1, state="hidden"))
            self.ace_items.append((material_item, dots, y))

        self.error_item = self.canvas.create_text(30, 447, text="", anchor="nw", fill=self.RED, width=460, font=("DejaVu Sans", 8))
        self.camera_item = None
        self.camera_frame = None
        self.camera_hint = None
        if self.args.camera:
            self.canvas.create_line(30, 464, 490, 464, fill=self.BORDER)
            self.camera_hint = self.canvas.create_text(30, 482, text=self.labels["camera_connecting"], anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
            self.camera_frame = self._rounded_box(30, 500, 490, 759, fill="#000000", outline=self.BORDER, radius=self.CARD_RADIUS)
            self.camera_item = self.canvas.create_image(260, 629.5, anchor="center", state="normal")

    def _rounded_box(self, left: int, top: int, right: int, bottom: int, *, fill: str, outline: str, radius: int, width: int = 1) -> list[int]:
        """Draw a consistently rounded Canvas box without a Tk extension."""
        radius = max(1, min(radius, (right - left) // 2, (bottom - top) // 2))
        items = [
            self.canvas.create_rectangle(left + radius, top, right - radius, bottom, fill=fill, outline=""),
            self.canvas.create_rectangle(left, top + radius, right, bottom - radius, fill=fill, outline=""),
            self.canvas.create_oval(left, top, left + 2 * radius, top + 2 * radius, fill=fill, outline=""),
            self.canvas.create_oval(right - 2 * radius, top, right, top + 2 * radius, fill=fill, outline=""),
            self.canvas.create_oval(left, bottom - 2 * radius, left + 2 * radius, bottom, fill=fill, outline=""),
            self.canvas.create_oval(right - 2 * radius, bottom - 2 * radius, right, bottom, fill=fill, outline=""),
        ]
        if outline:
            items.extend([
                self.canvas.create_line(left + radius, top, right - radius, top, fill=outline, width=width),
                self.canvas.create_line(right, top + radius, right, bottom - radius, fill=outline, width=width),
                self.canvas.create_line(right - radius, bottom, left + radius, bottom, fill=outline, width=width),
                self.canvas.create_line(left, bottom - radius, left, top + radius, fill=outline, width=width),
                self.canvas.create_arc(left, top, left + 2 * radius, top + 2 * radius, start=90, extent=90, style="arc", outline=outline, width=width),
                self.canvas.create_arc(right - 2 * radius, top, right, top + 2 * radius, start=0, extent=90, style="arc", outline=outline, width=width),
                self.canvas.create_arc(right - 2 * radius, bottom - 2 * radius, right, bottom, start=270, extent=90, style="arc", outline=outline, width=width),
                self.canvas.create_arc(left, bottom - 2 * radius, left + 2 * radius, bottom, start=180, extent=90, style="arc", outline=outline, width=width),
            ])
        return items

    def _update_rounded_box(self, items: list[int], *, fill: str, outline: str) -> None:
        for item in items[:6]:
            self.canvas.itemconfigure(item, fill=fill)
        for item in items[6:10]:
            self.canvas.itemconfigure(item, fill=outline)
        for item in items[10:]:
            self.canvas.itemconfigure(item, outline=outline)

    @staticmethod
    def _filament_surface(color: tuple[int, int, int] | None) -> str:
        if color is None:
            return OSD.CARD
        # Keep the actual hue visible while retaining enough dark contrast for
        # the compact HUD label and the border.
        mixed = tuple(round(channel * 0.62 + base * 0.38) for channel, base in zip(color, (27, 31, 37)))
        return "#%02x%02x%02x" % mixed

    @staticmethod
    def _surface_text(surface: str) -> str:
        red = int(surface[1:3], 16)
        green = int(surface[3:5], 16)
        blue = int(surface[5:7], 16)
        luminance = (0.299 * red) + (0.587 * green) + (0.114 * blue)
        return OSD.PANEL if luminance > 125 else OSD.TEXT

    def _draw_brand_icon(self, center_x: int, center_y: int) -> None:
        """Draw the small printer mark used in the OSD header."""
        self.canvas.create_oval(center_x - 10, center_y - 10, center_x + 10, center_y + 10, fill=self.CARD, outline=self.BORDER)
        self.canvas.create_rectangle(center_x - 6, center_y - 3, center_x + 6, center_y + 6, fill=self.ACCENT, outline="")
        self.canvas.create_rectangle(center_x - 4, center_y - 7, center_x + 4, center_y - 2, fill=self.PANEL, outline=self.ACCENT, width=1)
        self.canvas.create_line(center_x - 3, center_y + 2, center_x + 3, center_y + 2, fill=self.PANEL, width=1)
        self.canvas.create_oval(center_x + 3, center_y + 4, center_x + 5, center_y + 6, fill=self.GREEN, outline="")

    def _draw_fan_icon(self, center_x: int, center_y: int) -> None:
        radius = 11
        self.canvas.create_oval(center_x - radius, center_y - radius, center_x + radius, center_y + radius, outline=self.MUTED, width=1)
        for angle in (0, 120, 240):
            points = []
            for x, y in ((0, -2), (8, -5), (5, 2), (2, 5)):
                radians = math.radians(angle)
                points.extend((center_x + x * math.cos(radians) - y * math.sin(radians), center_y + x * math.sin(radians) + y * math.cos(radians)))
            self.canvas.create_polygon(points, fill=self.ACCENT, outline="")
        self.canvas.create_oval(center_x - 2, center_y - 2, center_x + 2, center_y + 2, fill=self.PANEL, outline=self.ACCENT, width=1)

    def _draw_speed_icon(self, center_x: int, center_y: int) -> None:
        self.canvas.create_arc(center_x - 12, center_y - 12, center_x + 12, center_y + 12, start=200, extent=140, style="arc", outline=self.MUTED, width=2)
        radians = math.radians(320)
        self.canvas.create_line(center_x, center_y, center_x + 9 * math.cos(radians), center_y + 9 * math.sin(radians), fill=self.ACCENT, width=2)
        self.canvas.create_oval(center_x - 2, center_y - 2, center_x + 2, center_y + 2, fill=self.ACCENT, outline="")

    def _draw_metric_icon(self, kind: str, center_x: int, center_y: int) -> None:
        if kind == "eta":
            self.canvas.create_oval(center_x - 10, center_y - 10, center_x + 10, center_y + 10, outline=self.MUTED, width=1)
            self.canvas.create_line(center_x, center_y, center_x, center_y - 6, fill=self.ACCENT, width=2)
            self.canvas.create_line(center_x, center_y, center_x + 5, center_y + 3, fill=self.ACCENT, width=2)
        elif kind == "layer":
            for offset in (-5, 0, 5):
                self.canvas.create_line(center_x - 10, center_y + offset, center_x + 10, center_y + offset, fill=self.ACCENT, width=2)
        elif kind == "nozzle":
            self.canvas.create_polygon(center_x - 7, center_y - 9, center_x + 7, center_y - 9, center_x + 4, center_y + 2, center_x + 1, center_y + 8, center_x - 1, center_y + 8, center_x - 4, center_y + 2, fill=self.ACCENT, outline=self.MUTED)
            self.canvas.create_line(center_x - 3, center_y - 5, center_x + 3, center_y - 5, fill=self.PANEL, width=1)
        elif kind == "bed":
            self.canvas.create_rectangle(center_x - 11, center_y + 3, center_x + 11, center_y + 7, fill=self.ACCENT, outline=self.MUTED)
            for x in (-6, 0, 6):
                self.canvas.create_arc(x + center_x - 3, center_y - 8, x + center_x + 3, center_y, start=180, extent=180, style="arc", outline=self.ACCENT, width=1)

    def _set_metric(self, index: int, value: str) -> None:
        self.canvas.itemconfigure(self.metric_items[index], text=value)

    def _drag_start(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def _drag_move(self, event: tk.Event) -> None:
        self.root.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _keep_on_top(self) -> None:
        """Reassert the WM hint so fullscreen games/video players do not lower the OSD."""
        try:
            self.root.attributes("-topmost", True)
            self.root.lift()
            self.root.after(1500, self._keep_on_top)
        except tk.TclError:
            pass

    def close(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if self.camera is not None:
            self.camera.stop()
        for thread in (self._monitor_thread, self._camera_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1)
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def update(self, snapshot: Snapshot) -> None:
        # MQTT callbacks run outside Tk's main thread.  Queue the snapshot and
        # let Tk consume it from its own event loop instead of calling Tk from
        # the worker thread.
        self._updates.put(snapshot)

    def _drain_updates(self) -> None:
        latest = None
        try:
            while True:
                latest = self._updates.get_nowait()
        except queue.Empty:
            pass
        if latest is not None:
            self._apply(latest)
        latest_frame = None
        try:
            while True:
                latest_frame = self._camera_frames.get_nowait()
        except queue.Empty:
            pass
        if latest_frame is not None and self.camera_item is not None:
            self._camera_photo = tk.PhotoImage(data=latest_frame, format="PPM")
            self.canvas.itemconfigure(self.camera_item, image=self._camera_photo, state="normal")
            if self.camera_hint is not None:
                self.canvas.itemconfigure(self.camera_hint, text=self.labels["camera_hide"])
        try:
            self.root.after(100, self._drain_updates)
        except tk.TclError:
            pass

    def update_camera(self, frame: bytes) -> None:
        try:
            self._camera_frames.put_nowait(frame)
        except queue.Full:
            try:
                self._camera_frames.get_nowait()
                self._camera_frames.put_nowait(frame)
            except queue.Empty:
                pass

    def _toggle_camera(self, _event: tk.Event) -> None:
        if self.camera_item is not None:
            state = self.canvas.itemcget(self.camera_item, "state")
            new_state = "hidden" if state == "normal" else "normal"
            self.canvas.itemconfigure(self.camera_item, state=new_state)
            if self.camera_frame is not None:
                for item in self.camera_frame:
                    self.canvas.itemconfigure(item, state=new_state)
            if self.camera_hint is not None:
                hint = "camera_show" if new_state == "hidden" else "camera_hide"
                self.canvas.itemconfigure(self.camera_hint, text=self.labels[hint])

    def _display_status(self, status: str) -> str:
        labels = {
            "Подключение…": "connecting",
            "Онлайн": "online",
            "Связь потеряна": "no_connection",
            "Нет связи": "no_connection",
            "Печать": "printing",
            "Завершено": "finished",
            "Пауза": "paused",
            "Занят": "busy",
            "Готов": "ready",
        }
        return self.labels[labels[status]] if status in labels else self.labels["busy"]

    def _display_speed(self, speed: str) -> str:
        labels = {"SILENT": "silent", "STANDARD": "standard", "SPORT": "sport"}
        return self.labels[labels[speed]] if speed in labels else "—"

    def _apply(self, snapshot: Snapshot) -> None:
        progress_text = f"{snapshot.progress:.0f}%" if snapshot.progress is not None else "—"
        self.canvas.itemconfigure(self.status_item, text=self._display_status(snapshot.status))
        self.canvas.itemconfigure(self.job_item, text=self._fit_job(snapshot.job))
        meta = ""
        if snapshot.print_time != "—":
            meta = f"{self.labels['print_time']}:  {snapshot.print_time}"
        self.canvas.itemconfigure(self.job_meta_item, text=meta)
        self.canvas.itemconfigure(self.progress_item, text=progress_text)
        self._set_metric(0, snapshot.remaining)
        self._set_metric(1, snapshot.layers)
        self._set_metric(2, temp_pair(snapshot.nozzle, snapshot.nozzle_target))
        self._set_metric(3, temp_pair(snapshot.bed, snapshot.bed_target))
        self.canvas.itemconfigure(self.fan_item, text=snapshot.fan)
        self.canvas.itemconfigure(self.speed_item, text=self._display_speed(snapshot.speed))
        color = snapshot.filament_color
        color_surface = self._filament_surface(color)
        self._update_rounded_box(self.color_card, fill=color_surface, outline=self.BORDER)
        self.canvas.itemconfigure(self.color_label_item, fill=self._surface_text(color_surface))
        for row, (material_item, dots, _y) in enumerate(self.ace_items):
            if row >= len(snapshot.ace_boxes):
                self.canvas.itemconfigure(material_item, state="hidden")
                for dot in dots:
                    self.canvas.itemconfigure(dot, state="hidden")
                continue
            box_name, material, colors, loaded_slot = snapshot.ace_boxes[row]
            self.canvas.itemconfigure(material_item, state="normal", text=f"{box_name}  {material}")
            for slot, dot in enumerate(dots):
                slot_color = colors[slot] if slot < len(colors) else None
                fill = "#%02x%02x%02x" % slot_color if slot_color is not None else self.PANEL
                outline = self.GREEN if slot == loaded_slot else self.BORDER
                self.canvas.itemconfigure(dot, state="normal", fill=fill, outline=outline, width=2 if slot == loaded_slot else 1)
        error = self.labels["connection_error"] if snapshot.status in ("Нет связи", "Связь потеряна") else ""
        self.canvas.itemconfigure(self.error_item, text=error)
        progress = max(0, min(100, snapshot.progress or 0)) / 100
        self.canvas.coords(self.bar_fill, 135, 125, 135 + 355 * progress, 135)
        status = snapshot.status.lower()
        color = self.GREEN if "печать" in status or "онлайн" in status else self.AMBER if "пауз" in status or "занят" in status else self.RED if "связ" in status or "нет" in status else self.ACCENT
        self.canvas.itemconfigure(self.status_item, fill=color)
        surface = self._status_surface(color)
        for item in self.status_pill_bg[:6]:
            self.canvas.itemconfigure(item, fill=surface)
        for item in self.status_pill_bg[6:10]:
            self.canvas.itemconfigure(item, fill=color)
        for item in self.status_pill_bg[10:]:
            self.canvas.itemconfigure(item, outline=color)

    @staticmethod
    def _status_surface(color: str) -> str:
        surfaces = {
            "#9fd6aa": "#1b3024",
            "#d8b27c": "#33291b",
            "#dc939d": "#351e25",
            "#aeb8c2": "#252b32",
        }
        return surfaces.get(color, "#252b32")

    @staticmethod
    def _fit_job(job: str) -> str:
        if len(job) <= 44:
            return job
        # Preserve the beginning and the extension-like ending while keeping
        # the title inside the fixed OSD height.
        return f"{job[:27]}…{job[-16:]}"

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", default=os.getenv("KOBRA_IP"), required=not os.getenv("KOBRA_IP"))
    parser.add_argument("--geometry", default="520x470+20+20")
    parser.add_argument("--opacity", type=float, default=0.84)
    parser.add_argument("--poll", type=int, default=15)
    parser.add_argument("--fullscreen", action="store_true")
    parser.add_argument("--camera", action="store_true", help="показать локальное превью камеры; нужен ffmpeg")
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    parser.add_argument("--language", choices=("ru", "en"), default=os.getenv("KOBRA_LANGUAGE", "ru"), help="язык интерфейса")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    if not 0.25 <= args.opacity <= 1:
        parser.error("--opacity должен быть от 0.25 до 1.0")
    if args.poll < 1:
        parser.error("--poll должен быть не меньше 1 секунды")
    OSD(args).root.mainloop()


if __name__ == "__main__":
    main()
