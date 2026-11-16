#!/usr/bin/env python3
"""Read-only compact OSD for Anycubic Kobra S1 LAN Mode."""

from __future__ import annotations

import argparse
import asyncio
import os
import threading
import tkinter as tk
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from anycubic_lan import AnycubicLanClient, AnycubicLanError, handshake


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
        seconds = max(0, int(float(value)))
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
                    status = str(pick(state, "status", "state", default="Готов"))
                    self.publish(Snapshot(
                        connected=True,
                        status=status,
                        job=str(pick(job, "name", "file_name", "filename", default="—")),
                        progress=progress,
                        remaining=duration(pick(job, "remaining", "remain_time", "time_remaining")),
                        layers=f"{current_layer}/{total_layer}" if current_layer is not None and total_layer is not None else "—",
                        nozzle=temp(pick(state, "temperatures.nozzle", "nozzle_temperature", "nozzle")),
                        bed=temp(pick(state, "temperatures.bed", "bed_temperature", "bed")),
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


class OSD:
    def __init__(self, args: argparse.Namespace):
        self.root = tk.Tk()
        self.root.title("Kobra S1 OSD")
        self.root.configure(bg="#101319")
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", args.opacity)
        self.root.resizable(False, False)
        if args.fullscreen:
            self.root.attributes("-fullscreen", True)
        else:
            self.root.geometry(args.geometry)
        self.root.bind("<Escape>", lambda _event: self.root.destroy())

        self.status = tk.StringVar(value="Подключение…")
        self.job = tk.StringVar(value="—")
        self.progress = tk.StringVar(value="—")
        self.details = tk.StringVar(value="ETA —   Layers —   Nozzle —   Bed —")
        self.error = tk.StringVar(value="")
        frame = tk.Frame(self.root, bg="#101319", padx=18, pady=14)
        frame.pack(fill="both", expand=True)
        tk.Label(frame, text="KOBRA S1", fg="#8be9fd", bg="#101319", font=("DejaVu Sans", 10, "bold")).pack(anchor="w")
        tk.Label(frame, textvariable=self.status, fg="#f8f8f2", bg="#101319", font=("DejaVu Sans", 18, "bold")).pack(anchor="w", pady=(2, 2))
        tk.Label(frame, textvariable=self.job, fg="#d7dae0", bg="#101319", font=("DejaVu Sans", 10), wraplength=380).pack(anchor="w")
        tk.Label(frame, textvariable=self.progress, fg="#50fa7b", bg="#101319", font=("DejaVu Sans", 26, "bold")).pack(anchor="w", pady=(7, 0))
        tk.Label(frame, textvariable=self.details, fg="#bdc2cc", bg="#101319", font=("DejaVu Sans", 9)).pack(anchor="w")
        tk.Label(frame, textvariable=self.error, fg="#ff6e6e", bg="#101319", font=("DejaVu Sans", 8), wraplength=380).pack(anchor="w", pady=(5, 0))

        threading.Thread(target=lambda: asyncio.run(Monitor(args.ip, args.poll, self.update).run()), daemon=True).start()

    def update(self, snapshot: Snapshot) -> None:
        self.root.after(0, self._apply, snapshot)

    def _apply(self, snapshot: Snapshot) -> None:
        self.status.set(snapshot.status)
        self.job.set(snapshot.job)
        self.progress.set(f"{snapshot.progress:.0f}%" if snapshot.progress is not None else "—")
        self.details.set(f"ETA {snapshot.remaining}   Layers {snapshot.layers}   Nozzle {snapshot.nozzle}   Bed {snapshot.bed}")
        self.error.set(snapshot.error)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", default=os.getenv("KOBRA_IP"), required=not os.getenv("KOBRA_IP"))
    parser.add_argument("--geometry", default="420x210+20+20")
    parser.add_argument("--opacity", type=float, default=0.92)
    parser.add_argument("--poll", type=int, default=15)
    parser.add_argument("--fullscreen", action="store_true")
    args = parser.parse_args()
    if not 0.25 <= args.opacity <= 1:
        parser.error("--opacity должен быть от 0.25 до 1.0")
    OSD(args).root.mainloop()


if __name__ == "__main__":
    main()

