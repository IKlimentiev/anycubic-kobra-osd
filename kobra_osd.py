#!/usr/bin/env python3
"""Read-only compact OSD for Anycubic Kobra S1 LAN Mode."""

from __future__ import annotations

import argparse
import asyncio
import os
import queue
import subprocess
import threading
import tkinter as tk
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from anycubic_lan import AnycubicLanClient, handshake


@dataclass
class Snapshot:
    connected: bool = False
    status: str = "Подключение…"
    job: str = "—"
    progress: float | None = None
    remaining: str = "—"
    layers: str = "—"
    nozzle: str = "—"
    bed: str = "—"
    fan: str = "—"
    speed: str = "—"
    filament: str = "—"
    error: str = ""


def pick(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        value = obj
        for part in name.split("."):
            value = getattr(value, part, None)
            if value is None:
                break
        if value is not None:
            return value
    return default


def temp(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.0f}°C"
    except (TypeError, ValueError):
        return str(value)


def duration(value: Any) -> str:
    if value is None:
        return "—"
    try:
        # anycubic-lan exposes remain_time in minutes (the printer protocol's unit).
        seconds = max(0, int(float(value) * 60))
    except (TypeError, ValueError):
        return str(value)
    return str(timedelta(seconds=seconds)).replace(" days, ", "д ")


class Monitor:
    def __init__(self, ip: str, poll: int, publish: Callable[[Snapshot], None]):
        self.ip = ip
        self.poll = poll
        self.publish = publish

    async def run(self) -> None:
        while True:
            client = None
            try:
                async with __import__("aiohttp").ClientSession() as session:
                    info = await handshake(session, self.ip)
                client = AnycubicLanClient(info)

                def state_listener(state: Any) -> None:
                    job = pick(state, "job", "print")
                    progress = pick(job, "progress", "percent", default=pick(state, "progress"))
                    try:
                        progress = float(progress) if progress is not None else None
                        if progress is not None and progress <= 1:
                            progress *= 100
                    except (TypeError, ValueError):
                        progress = None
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
                    fan_value = pick(state, "fans.fan_speed_pct")
                    fan = f"{float(fan_value):.0f}%" if fan_value is not None else "—"
                    speed_mode = pick(state, "speed_mode")
                    speed = getattr(speed_mode, "name", None)
                    speed = {"SILENT": "Тихий", "STANDARD": "Стандарт", "SPORT": "Спорт"}.get(speed, "—")
                    filament = "—"
                    boxes = pick(state, "ace_boxes", default=()) or ()
                    if boxes:
                        box = boxes[0]
                        slot = pick(box, "loaded_slot")
                        try:
                            material = box.slots[slot].material if slot is not None else None
                        except (AttributeError, IndexError, TypeError):
                            material = None
                        filament = f"{material or '—'} / S{int(slot) + 1}" if slot is not None else str(material or "—")
                    self.publish(Snapshot(
                        connected=True,
                        status=status,
                        job=str(pick(job, "name", "file_name", "filename", default="—")),
                        progress=progress,
                        remaining=duration(pick(job, "remaining", "remain_time", "time_remaining")),
                        layers=f"{current_layer}/{total_layer}" if current_layer is not None and total_layer is not None else "—",
                        nozzle=temp(pick(state, "temperatures.nozzle", "nozzle_temperature", "nozzle")),
                        bed=temp(pick(state, "temperatures.bed", "bed_temperature", "bed")),
                        fan=fan,
                        speed=speed,
                        filament=filament,
                    ))

                client.add_state_listener(state_listener)
                client.add_connection_listener(lambda up: self.publish(Snapshot(connected=up, status="Онлайн" if up else "Связь потеряна")))
                await client.connect()
                while True:
                    await client.query_all()
                    await asyncio.sleep(self.poll)
            except Exception as exc:  # connection failures must not kill the OSD
                message = str(exc) or exc.__class__.__name__
                self.publish(Snapshot(status="Нет связи", error=message[:90]))
                await asyncio.sleep(5)
            finally:
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass


class CameraStream:
    """Decode the printer's local FLV camera stream into Tk-friendly PPM frames."""

    def __init__(self, url: str, publish: Callable[[bytes], None]):
        self.url = url
        self.publish = publish
        self.process: subprocess.Popen[bytes] | None = None

    def run(self) -> None:
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", self.url,
            "-vf", "fps=5,scale=460:259:force_original_aspect_ratio=decrease,pad=460:259:(ow-iw)/2:(oh-ih)/2:color=black",
            "-f", "image2pipe", "-vcodec", "ppm", "-",
        ]
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert self.process.stdout is not None
            while True:
                if self.process.stdout.readline().strip() != b"P6":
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
        except (OSError, ValueError):
            pass
        finally:
            if self.process is not None:
                self.process.kill()
                self.process = None

    def stop(self) -> None:
        if self.process is not None:
            self.process.kill()


class OSD:
    BG = "#080a0d"
    PANEL = "#14171c"
    CARD = "#1b1f25"
    TRACK = "#2a2e34"
    BORDER = "#343941"
    TEXT = "#e8e8e6"
    MUTED = "#96999d"
    ACCENT = "#aeb8c2"
    GREEN = "#aeb8c2"
    AMBER = "#b7aa8f"
    RED = "#b7959a"

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.root = tk.Tk()
        self.root.title("Kobra S1 OSD")
        self.root.configure(bg=self.BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", args.opacity)
        self.root.resizable(False, False)
        self.root.minsize(520, 600 if args.camera else 285)
        if args.fullscreen:
            self.root.attributes("-fullscreen", True)
        else:
            if args.camera:
                position = args.geometry[args.geometry.find("+"):] if "+" in args.geometry else "+20+20"
                self.root.geometry(f"520x600{position}")
            else:
                self.root.geometry(args.geometry)
        self.root.bind("<Escape>", lambda _event: self.root.destroy())
        self.root.bind("<ButtonPress-1>", self._drag_start)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.after(1500, self._keep_on_top)
        self._updates: queue.Queue[Snapshot] = queue.Queue()
        self._camera_frames: queue.Queue[bytes] = queue.Queue(maxsize=2)
        self._camera_photo: tk.PhotoImage | None = None
        self.root.after(100, self._drain_updates)

        self.canvas = tk.Canvas(self.root, width=520, height=600 if args.camera else 285, bg=self.BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self._draw_ui()
        threading.Thread(target=lambda: asyncio.run(Monitor(args.ip, args.poll, self.update).run()), daemon=True).start()
        self.camera: CameraStream | None = None
        if args.camera:
            self.camera = CameraStream(f"http://{args.ip}:18088/flv", self.update_camera)
            threading.Thread(target=self.camera.run, daemon=True).start()
            self.root.bind("<Key-v>", self._toggle_camera)
            self.root.bind("<Key-V>", self._toggle_camera)

    def _round_rect(self, x1: int, y1: int, x2: int, y2: int, radius: int, **kwargs: Any) -> int:
        points = [x1 + radius, y1, x2 - radius, y1, x2, y1 + radius, x2, y2 - radius, x2 - radius, y2, x1 + radius, y2, x1, y2 - radius, x1, y1 + radius]
        return self.canvas.create_polygon(points, smooth=True, splinesteps=24, **kwargs)

    def _draw_ui(self) -> None:
        # A deliberately plain HUD surface: no decorative blob shape and no
        # tightly packed cards. The rectangular layout stays legible at any
        # desktop scaling factor.
        self.canvas.create_rectangle(10, 10, 510, 320 if self.args.camera else 275, fill=self.PANEL, outline=self.BORDER, width=1)
        self.canvas.create_text(30, 31, text="KOBRA S1", anchor="w", fill=self.MUTED, font=("DejaVu Sans", 9, "bold"))
        self.canvas.create_text(487, 31, text="×", tags=("close",), anchor="center", fill=self.MUTED, font=("DejaVu Sans", 14))
        self.canvas.tag_bind("close", "<Button-1>", lambda _event: self.root.destroy())
        self.status_pill_bg = self.canvas.create_rectangle(391, 19, 472, 43, fill=self.CARD, outline=self.BORDER, width=1)
        self.status_item = self.canvas.create_text(431, 31, text="Подключение…", anchor="center", fill=self.TEXT, font=("DejaVu Sans", 8, "bold"))

        self.job_item = self.canvas.create_text(30, 60, text="—", anchor="nw", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))
        self.progress_item = self.canvas.create_text(30, 112, text="—", anchor="w", fill=self.ACCENT, font=("DejaVu Sans", 25, "bold"))
        self.canvas.create_rectangle(135, 108, 490, 118, fill=self.TRACK, outline="")
        self.bar_fill = self.canvas.create_rectangle(135, 108, 135, 118, fill=self.ACCENT, outline="")

        self.metric_items: list[tuple[int, int]] = []
        rows = (("ETA", 30, 94, 159), ("LAYER", 270, 350, 159), ("NOZZLE", 30, 112, 204), ("BED", 270, 350, 204))
        for caption, label_x, value_x, y in rows:
            self.canvas.create_text(label_x, y, text=caption, anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
            item = self.canvas.create_text(value_x, y, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 12, "bold"))
            self.metric_items.append((item, 0))
        self.canvas.create_line(30, 178, 490, 178, fill=self.BORDER)
        self.canvas.create_line(30, 223, 490, 223, fill=self.BORDER)
        self.canvas.create_text(30, 249, text="FAN", anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
        self.fan_item = self.canvas.create_text(70, 249, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))
        self.canvas.create_text(145, 249, text="SPEED", anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
        self.speed_item = self.canvas.create_text(205, 249, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))
        self.canvas.create_text(330, 249, text="ACE", anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
        self.filament_item = self.canvas.create_text(370, 249, text="—", anchor="w", fill=self.TEXT, font=("DejaVu Sans", 10, "bold"))

        self.error_item = self.canvas.create_text(30, 269, text="", anchor="nw", fill=self.RED, width=460, font=("DejaVu Sans", 8))
        self.camera_item = None
        if self.args.camera:
            self.canvas.create_line(30, 294, 490, 294, fill=self.BORDER)
            self.canvas.create_text(30, 312, text="CAMERA · V to hide", anchor="w", fill=self.MUTED, font=("DejaVu Sans", 8, "bold"))
            self.canvas.create_rectangle(30, 330, 490, 589, fill="#000000", outline=self.BORDER)
            self.camera_item = self.canvas.create_image(260, 459.5, anchor="center", state="normal")

    def _set_metric(self, index: int, value: str) -> None:
        self.canvas.itemconfigure(self.metric_items[index][0], text=value)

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
            self.canvas.itemconfigure(self.camera_item, state="hidden" if state == "normal" else "normal")

    def _apply(self, snapshot: Snapshot) -> None:
        progress_text = f"{snapshot.progress:.0f}%" if snapshot.progress is not None else "—"
        self.canvas.itemconfigure(self.status_item, text=snapshot.status)
        self.canvas.itemconfigure(self.job_item, text=self._fit_job(snapshot.job))
        self.canvas.itemconfigure(self.progress_item, text=progress_text)
        self._set_metric(0, snapshot.remaining)
        self._set_metric(1, snapshot.layers)
        self._set_metric(2, snapshot.nozzle)
        self._set_metric(3, snapshot.bed)
        self.canvas.itemconfigure(self.fan_item, text=snapshot.fan)
        self.canvas.itemconfigure(self.speed_item, text=snapshot.speed)
        self.canvas.itemconfigure(self.filament_item, text=snapshot.filament)
        self.canvas.itemconfigure(self.error_item, text=snapshot.error)
        progress = max(0, min(100, snapshot.progress or 0)) / 100
        self.canvas.coords(self.bar_fill, 135, 108, 135 + 355 * progress, 118)
        status = snapshot.status.lower()
        color = self.GREEN if "печать" in status or "онлайн" in status else self.AMBER if "пауз" in status or "занят" in status else self.RED if "связ" in status or "нет" in status else self.ACCENT
        self.canvas.itemconfigure(self.status_item, fill=color)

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
    parser.add_argument("--geometry", default="520x285+20+20")
    parser.add_argument("--opacity", type=float, default=0.84)
    parser.add_argument("--poll", type=int, default=15)
    parser.add_argument("--fullscreen", action="store_true")
    parser.add_argument("--camera", action="store_true", help="показать локальное превью камеры; нужен ffmpeg")
    args = parser.parse_args()
    if not 0.25 <= args.opacity <= 1:
        parser.error("--opacity должен быть от 0.25 до 1.0")
    OSD(args).root.mainloop()


if __name__ == "__main__":
    main()
