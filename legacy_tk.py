"""Legacy Tk frontend kept separate from the active GTK application.

This module is compatibility-only; new UI work belongs in the GTK frontend.
"""

from __future__ import annotations

import argparse
import logging
import queue
import re
import subprocess
import threading
import time
import webbrowser
from collections import deque
from typing import Any, Callable

try:
    import tkinter as tk
    from tkinter import font as tkfont
except ImportError:  # pragma: no cover - exercised only on Tk-less systems
    tk = None  # type: ignore[assignment]
    tkfont = None  # type: ignore[assignment]

from config import CONFIG_KEYS, normalize_settings, save_settings
from font_utils import parse_cinnamon_font_spec
from localization import UI_TEXT
from kobra_osd import (
    TOKEN_HELP_URL,
    CameraStream,
    CloudMonitor,
    Monitor,
    Snapshot,
    find_slicer_token,
    format_telemetry_details,
    put_latest,
    temp_pair,
)
from ui_tokens import OSD
from worker_runtime import WorkerController


LOGGER = logging.getLogger(__name__)


def resolve_ui_font(root: tk.Misc) -> tuple[str, int]:
    """Use the Cinnamon interface font with a Tk/fontconfig fallback."""
    default_font = tkfont.nametofont("TkDefaultFont", root=root)
    actual = default_font.actual()
    fallback_family = str(actual.get("family") or "sans-serif")
    fallback_size = max(6, abs(int(actual.get("size") or 10)))

    try:
        result = subprocess.run(
            ["gsettings", "get", "org.cinnamon.desktop.interface", "font-name"],
            check=True,
            capture_output=True,
            text=True,
            timeout=1,
        )
        parsed = parse_cinnamon_font_spec(result.stdout)
    except (OSError, subprocess.SubprocessError):
        parsed = None
    if parsed is None:
        return fallback_family, fallback_size

    family, size = parsed
    try:
        available = set(tkfont.families(root))
    except tk.TclError:
        available = set()
    if available and family not in available:
        LOGGER.warning("Cinnamon font %r is not available to Tk; using %r", family, fallback_family)
        return fallback_family, fallback_size
    return family, size


class SettingsDialog:
    """Small, self-contained editor for all persistent OSD connection options."""

    def __init__(self, owner: "OSD"):
        self.owner = owner
        self.window = tk.Toplevel(owner.root)
        owner.settings_window = self.window
        self.window.title("Настройки KOBRA S1")
        self.window.configure(bg=owner.BG)
        self.window.transient(owner.root)
        self.window.attributes("-topmost", True)
        self.window.overrideredirect(True)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self._dialog_width = 640
        self._dialog_heights = {"lan": {"closed": 480, "open": 600}, "cloud": 720}
        dialog_width = self._dialog_width
        dialog_height = 480 if owner.args.mode == "lan" else 720
        screen_width = self.window.winfo_screenwidth()
        screen_height = self.window.winfo_screenheight()
        preferred_x = owner.root.winfo_x() + owner.WIDTH + 20
        preferred_y = owner.root.winfo_y()
        dialog_x = max(20, min(preferred_x, screen_width - dialog_width - 20))
        dialog_y = max(20, min(preferred_y, screen_height - dialog_height - 20))
        self.window.geometry(f"{dialog_width}x{dialog_height}+{dialog_x}+{dialog_y}")
        # A grab is only valid for a viewable window.  Toplevel can still be
        # unmapped immediately after construction, especially when the OSD
        # itself was started without a printer configured.  Let Tk map and
        # lay out the dialog before turning it into a modal window.
        self.window.deiconify()
        self.window.update_idletasks()
        self.window.wait_visibility()
        owner.root.attributes("-topmost", False)
        self.window.grab_set()
        self.window.focus_force()

        self._font = owner._font(9)
        self._small_font = owner._font(8)
        self._bold_font = owner._font(9, "bold")
        self._vars: dict[str, tk.Variable] = {
            "mode": tk.StringVar(self.window, owner.args.mode),
            "ip": tk.StringVar(self.window, owner.args.ip or ""),
            "cloud_token": tk.StringVar(self.window, owner.args.cloud_token or ""),
            "cloud_auth_mode": tk.StringVar(self.window, owner.args.cloud_auth_mode),
            "cloud_region": tk.StringVar(self.window, owner.args.cloud_region),
            "cloud_printer_id": tk.StringVar(
                self.window, "" if owner.args.cloud_printer_id is None else str(owner.args.cloud_printer_id)
            ),
            "cloud_printer_name": tk.StringVar(self.window, owner.args.cloud_printer_name or ""),
            "geometry": tk.StringVar(self.window, owner.args.geometry),
            "opacity": tk.StringVar(self.window, str(owner.args.opacity)),
            "poll": tk.StringVar(self.window, str(owner.args.poll)),
            "language": tk.StringVar(self.window, owner.args.language),
            "log_level": tk.StringVar(self.window, owner.args.log_level),
            "fullscreen": tk.BooleanVar(self.window, bool(owner.args.fullscreen)),
            "camera": tk.BooleanVar(self.window, bool(owner.args.camera)),
            "show_token": tk.BooleanVar(self.window, False),
        }
        self._entries: dict[str, tk.Entry] = {}
        self._cloud_controls: list[tk.Widget] = []
        self._cloud_visibility: list[tk.Widget] = []
        self._lan_visibility: list[tk.Widget] = []
        self._advanced_visibility: list[tk.Widget] = []
        self._advanced_open = False
        self._mode_buttons: dict[str, tk.Button] = {}
        self._check_buttons: dict[str, tk.Button] = {}
        self._check_labels: dict[str, str] = {}
        self._show_token_button: tk.Button | None = None
        self._body_canvas: tk.Canvas | None = None
        self._body_scrollbar: tk.Scrollbar | None = None
        self._body_window: int | None = None
        self._build()
        self._vars["mode"].trace_add("write", lambda *_args: self._update_mode_state())
        self._set_advanced(False)
        self._update_mode_state()

    def _label(self, parent: tk.Misc, text: str, *, muted: bool = False) -> tk.Label:
        return tk.Label(
            parent,
            text=text,
            anchor="w",
            bg=self.owner.PANEL,
            fg=self.owner.MUTED if muted else self.owner.TEXT,
            font=self._small_font if muted else self._font,
        )

    def _entry(self, parent: tk.Misc, key: str, *, show: str | None = None) -> tk.Entry:
        entry = tk.Entry(
            parent,
            textvariable=self._vars[key],
            width=42,
            bg=self.owner.CARD,
            fg=self.owner.TEXT,
            disabledbackground=self.owner.PANEL,
            disabledforeground=self.owner.MUTED,
            insertbackground=self.owner.TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=self.owner.BORDER,
            highlightcolor=self.owner.ACCENT,
            font=self._font,
            show=show or "",
        )
        self._entries[key] = entry
        return entry

    def _option(
        self,
        parent: tk.Misc,
        key: str,
        values: tuple[str, ...],
        labels: dict[str, str] | None = None,
    ) -> tk.Button:
        display = tk.StringVar(self.window)

        def sync_display(*_args: Any) -> None:
            value = self._vars[key].get()
            display.set(f"{(labels or {}).get(value, value)}  ▾")

        self._vars[key].trace_add("write", sync_display)
        sync_display()
        menu = tk.Menu(
            self.window,
            tearoff=False,
            bg=self.owner.CARD,
            fg=self.owner.TEXT,
            activebackground=self.owner.ACCENT,
            activeforeground=self.owner.PANEL,
            relief="flat",
            bd=0,
            font=self._font,
        )
        for value in values:
            menu.add_command(
                label=(labels or {}).get(value, value),
                command=lambda selected=value: self._vars[key].set(selected),
            )

        def show_menu() -> None:
            try:
                menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
            finally:
                menu.grab_release()

        button = tk.Button(
            parent,
            textvariable=display,
            command=show_menu,
            width=16,
            anchor="w",
            bg=self.owner.CARD,
            fg=self.owner.TEXT,
            activebackground=self.owner.BORDER,
            activeforeground=self.owner.TEXT,
            highlightthickness=1,
            highlightbackground=self.owner.BORDER,
            highlightcolor=self.owner.ACCENT,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._font,
            cursor="hand2",
        )
        return button

    def _section(self, parent: tk.Misc, row: int, text: str) -> int:
        label = tk.Label(parent, text=text, anchor="w", bg=self.owner.PANEL, fg=self.owner.ACCENT, font=self._bold_font)
        label.grid(row=row, column=0, columnspan=3, sticky="w", pady=(12, 5))
        tk.Frame(parent, bg=self.owner.BORDER, height=1).grid(
            row=row + 1, column=0, columnspan=3, sticky="ew", pady=(0, 9)
        )
        return row + 2

    def _header_drag_start(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.window.winfo_x()
        self._drag_y = event.y_root - self.window.winfo_y()

    def _header_drag_move(self, event: tk.Event) -> None:
        self.window.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _resize_for_mode(self) -> None:
        width = self._dialog_width
        mode = self._vars["mode"].get()
        if mode == "cloud":
            height = self._dialog_heights["cloud"]
        else:
            height = self._dialog_heights["lan"]["open" if self._advanced_open else "closed"]
        screen_width = self.window.winfo_screenwidth()
        screen_height = self.window.winfo_screenheight()
        x = max(20, min(self.window.winfo_x(), screen_width - width - 20))
        y = max(20, min(self.window.winfo_y(), screen_height - height - 20))
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def _refresh_scroll_region(self, _event: tk.Event | None = None) -> None:
        if self._body_canvas is None:
            return
        self._body_canvas.configure(scrollregion=self._body_canvas.bbox("all"))

    def _update_scroll_state(self) -> None:
        if self._body_canvas is None or self._body_scrollbar is None:
            return
        cloud = self._vars["mode"].get() == "cloud"
        if cloud:
            self._body_scrollbar.pack(side="right", fill="y", padx=(8, 0))
        else:
            self._body_scrollbar.pack_forget()
            self._body_canvas.yview_moveto(0)
        self._body_canvas.after_idle(self._refresh_scroll_region)

    def _scroll_body(self, event: tk.Event) -> str:
        if self._vars["mode"].get() != "cloud" or self._body_canvas is None:
            return "break"
        if getattr(event, "num", None) == 4:
            delta = -1
        elif getattr(event, "num", None) == 5:
            delta = 1
        else:
            delta = -1 * int(getattr(event, "delta", 0) / 120)
        if delta:
            self._body_canvas.yview_scroll(delta, "units")
        return "break"

    def _set_advanced(self, open_state: bool) -> None:
        self._advanced_open = open_state
        for widget in self._advanced_visibility:
            if open_state:
                widget.grid()
            else:
                widget.grid_remove()
        if hasattr(self, "_advanced_toggle"):
            self._advanced_toggle.configure(text=f"РАСШИРЕННЫЕ НАСТРОЙКИ  {'▾' if open_state else '▸'}")
        if self._body_canvas is not None:
            self._body_canvas.after_idle(self._refresh_scroll_region)
        if hasattr(self, "_vars") and hasattr(self, "_advanced_toggle"):
            self._resize_for_mode()

    def _toggle_advanced(self) -> None:
        self._set_advanced(not self._advanced_open)

    def _toggle_button(self, parent: tk.Misc, key: str, text: str) -> tk.Button:
        self._check_labels[key] = text
        button = tk.Button(
            parent,
            command=lambda: self._toggle_flag(key),
            anchor="w",
            relief="flat",
            bd=0,
            padx=8,
            pady=4,
            highlightthickness=1,
            highlightbackground=self.owner.BORDER,
            highlightcolor=self.owner.ACCENT,
            activebackground=self.owner.CARD,
            activeforeground=self.owner.TEXT,
            font=self._font,
            cursor="hand2",
        )
        self._check_buttons[key] = button
        self._refresh_toggle_button(key)
        return button

    def _toggle_flag(self, key: str) -> None:
        self._vars[key].set(not bool(self._vars[key].get()))
        self._refresh_toggle_button(key)

    def _refresh_toggle_button(self, key: str) -> None:
        button = self._check_buttons.get(key)
        if button is None:
            return
        checked = bool(self._vars[key].get())
        button.configure(
            text=f"{'✓' if checked else '□'}  {self._check_labels[key]}",
            bg=self.owner.CARD if checked else self.owner.PANEL,
            fg=self.owner.TEXT,
        )

    def _build_header(self, parent: tk.Misc) -> None:
        header = tk.Frame(parent, bg=self.owner.PANEL, height=34)
        header.pack(fill="x", padx=18, pady=(10, 0))
        header.pack_propagate(False)

        icon = tk.Canvas(header, width=28, height=28, bg=self.owner.PANEL, highlightthickness=0)
        icon.pack(side="left", padx=(0, 4))
        icon.create_oval(4, 4, 24, 24, fill=self.owner.CARD, outline=self.owner.BORDER)
        icon.create_rectangle(8, 11, 20, 20, fill=self.owner.ACCENT, outline="")
        icon.create_rectangle(10, 7, 18, 12, fill=self.owner.PANEL, outline=self.owner.ACCENT, width=1)
        icon.create_line(11, 16, 17, 16, fill=self.owner.PANEL, width=1)
        icon.create_oval(17, 18, 19, 20, fill=self.owner.GREEN, outline="")

        brand = tk.Label(
            header,
            text="KOBRA S1",
            anchor="w",
            bg=self.owner.PANEL,
            fg=self.owner.MUTED,
            font=self.owner._font(9, "bold"),
        )
        brand.pack(side="left")
        tk.Label(
            header,
            text="НАСТРОЙКИ",
            anchor="e",
            bg=self.owner.PANEL,
            fg=self.owner.MUTED,
            font=self.owner._font(8, "bold"),
        ).pack(side="right", padx=(0, 30))
        close = tk.Button(
            header,
            text="×",
            command=self.close,
            bg=self.owner.PANEL,
            fg=self.owner.MUTED,
            activebackground=self.owner.PANEL,
            activeforeground=self.owner.TEXT,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=2,
            pady=0,
            font=self.owner._font(14),
        )
        close.pack(side="right", padx=(0, 2))

        for widget in (header, icon, brand):
            widget.bind("<ButtonPress-1>", self._header_drag_start)
            widget.bind("<B1-Motion>", self._header_drag_move)

    def _build(self) -> None:
        surface = tk.Frame(
            self.window,
            bg=self.owner.PANEL,
            highlightbackground=self.owner.BORDER,
            highlightthickness=1,
        )
        surface.pack(fill="both", expand=True, padx=10, pady=10)
        self._build_header(surface)
        body_view = tk.Frame(surface, bg=self.owner.PANEL)
        body_view.pack(fill="both", expand=True, padx=20, pady=(16, 8))
        self._body_canvas = tk.Canvas(body_view, bg=self.owner.PANEL, highlightthickness=0, bd=0)
        self._body_scrollbar = tk.Scrollbar(
            body_view,
            orient="vertical",
            command=self._body_canvas.yview,
            bg=self.owner.BORDER,
            troughcolor=self.owner.PANEL,
            activebackground=self.owner.ACCENT,
            highlightthickness=0,
            relief="flat",
            bd=0,
            width=10,
        )
        self._body_canvas.configure(yscrollcommand=self._body_scrollbar.set)
        self._body_canvas.pack(side="left", fill="both", expand=True)
        body = tk.Frame(self._body_canvas, bg=self.owner.PANEL)
        self._body_window = self._body_canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", self._refresh_scroll_region)
        self._body_canvas.bind(
            "<Configure>", lambda event: self._body_canvas.itemconfigure(self._body_window, width=event.width)
        )
        for widget in (self._body_canvas, body):
            widget.bind("<MouseWheel>", self._scroll_body)
            widget.bind("<Button-4>", self._scroll_body)
            widget.bind("<Button-5>", self._scroll_body)
        body.columnconfigure(0, minsize=180)
        body.columnconfigure(1, weight=1)

        tk.Label(
            body,
            text="Подключение принтера",
            anchor="w",
            bg=self.owner.PANEL,
            fg=self.owner.TEXT,
            font=self.owner._font(14, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        self._label(body, "Параметры сохраняются локально и применяются после сохранения.", muted=True).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(3, 5)
        )

        row = 2
        row = self._section(body, row, "ИСТОЧНИК ДАННЫХ")
        self._label(body, "Режим").grid(row=row, column=0, sticky="w", pady=(0, 8))
        mode_frame = tk.Frame(body, bg=self.owner.PANEL)
        mode_frame.grid(row=row, column=1, columnspan=2, sticky="w", pady=(0, 8))
        for value, text in (("lan", "LAN"), ("cloud", "Cloud")):
            button = tk.Button(
                mode_frame,
                text=text,
                command=lambda selected=value: self._vars["mode"].set(selected),
                width=8,
                padx=6,
                pady=4,
                bg=self.owner.PANEL,
                fg=self.owner.TEXT,
                activebackground=self.owner.PANEL,
                activeforeground=self.owner.TEXT,
                highlightthickness=1,
                highlightbackground=self.owner.BORDER,
                highlightcolor=self.owner.ACCENT,
                relief="flat",
                bd=0,
                font=self._font,
                cursor="hand2",
            )
            button.pack(side="left", padx=(0, 8))
            self._mode_buttons[value] = button
        row += 1

        ip_label = self._label(body, "IP-адрес принтера")
        ip_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        self._lan_visibility.append(ip_label)
        self._entries["ip"] = self._entry(body, "ip")
        self._entries["ip"].grid(row=row, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        self._lan_visibility.append(self._entries["ip"])
        row += 1

        token_label = self._label(body, "Токен Cloud")
        token_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(token_label)
        token_entry = self._entry(body, "cloud_token", show="*")
        token_entry.grid(row=row, column=1, sticky="ew", pady=(0, 8))
        self._cloud_visibility.append(token_entry)
        self._cloud_controls.append(token_entry)
        token_actions = tk.Frame(body, bg=self.owner.PANEL)
        token_actions.grid(row=row, column=2, sticky="w", padx=(8, 0), pady=(0, 8))
        self._cloud_visibility.append(token_actions)
        self._show_token_button = tk.Button(
            token_actions,
            text="показать",
            command=self._toggle_token,
            bg=self.owner.PANEL,
            fg=self.owner.MUTED,
            activebackground=self.owner.PANEL,
            activeforeground=self.owner.TEXT,
            highlightthickness=1,
            highlightbackground=self.owner.BORDER,
            highlightcolor=self.owner.ACCENT,
            relief="flat",
            bd=0,
            padx=6,
            pady=2,
            font=self._small_font,
            cursor="hand2",
        )
        self._show_token_button.pack(side="left", padx=(0, 6))
        tk.Button(
            token_actions,
            text="из Slicer",
            command=self._import_slicer_token,
            bg=self.owner.BORDER,
            fg=self.owner.TEXT,
            activebackground=self.owner.ACCENT,
            activeforeground=self.owner.PANEL,
            relief="flat",
            bd=0,
            padx=4,
            pady=1,
            font=self._small_font,
        ).pack(side="left")
        row += 1

        auth_label = self._label(body, "Тип токена")
        auth_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(auth_label)
        auth_menu = self._option(
            body,
            "cloud_auth_mode",
            ("web", "slicer", "android"),
            {"web": "Web", "slicer": "Slicer Next", "android": "Android"},
        )
        auth_menu.grid(row=row, column=1, columnspan=2, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(auth_menu)
        self._cloud_controls.append(auth_menu)
        row += 1

        region_label = self._label(body, "Регион Cloud")
        region_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(region_label)
        region_menu = self._option(
            body,
            "cloud_region",
            ("international", "china"),
            {"international": "International", "china": "Китай"},
        )
        region_menu.grid(row=row, column=1, columnspan=2, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(region_menu)
        self._cloud_controls.append(region_menu)
        row += 1

        printer_id_label = self._label(body, "ID принтера Cloud")
        printer_id_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(printer_id_label)
        printer_id = self._entry(body, "cloud_printer_id")
        printer_id.grid(row=row, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        self._cloud_visibility.append(printer_id)
        self._cloud_controls.append(printer_id)
        row += 1

        printer_name_label = self._label(body, "Имя принтера Cloud")
        printer_name_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        self._cloud_visibility.append(printer_name_label)
        printer_name = self._entry(body, "cloud_printer_name")
        printer_name.grid(row=row, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        self._cloud_visibility.append(printer_name)
        self._cloud_controls.append(printer_name)
        row += 1

        help_frame = tk.Frame(body, bg=self.owner.CARD, padx=10, pady=7)
        help_frame.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(2, 4))
        self._cloud_visibility.append(help_frame)
        help_frame.columnconfigure(0, weight=1)
        tk.Label(
            help_frame,
            text="Токен — это не пароль. Войдите в Anycubic Slicer Next → Settings → Account, затем скопируйте Cloud/Slicer token. Новые версии Slicer могут хранить его в зашифрованном виде.",
            justify="left",
            anchor="w",
            wraplength=350,
            bg=self.owner.CARD,
            fg=self.owner.MUTED,
            font=self._small_font,
        ).grid(row=0, column=0, sticky="ew")
        tk.Button(
            help_frame,
            text="Где взять токен",
            command=self._open_token_help,
            bg=self.owner.BORDER,
            fg=self.owner.TEXT,
            activebackground=self.owner.ACCENT,
            activeforeground=self.owner.PANEL,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._small_font,
        ).grid(row=0, column=1, padx=(10, 0), sticky="e")
        row += 1

        row = self._section(body, row, "ОТОБРАЖЕНИЕ И ОПРОС")
        self._label(body, "Интервал опроса, секунд").grid(row=row, column=0, sticky="w", pady=(0, 8))
        poll_entry = self._entry(body, "poll")
        poll_entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        row += 1

        self._label(body, "Прозрачность").grid(row=row, column=0, sticky="w", pady=(0, 8))
        opacity_entry = self._entry(body, "opacity")
        opacity_entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        row += 1

        self._advanced_toggle = tk.Button(
            body,
            text="РАСШИРЕННЫЕ НАСТРОЙКИ  ▸",
            command=self._toggle_advanced,
            anchor="w",
            bg=self.owner.PANEL,
            fg=self.owner.ACCENT,
            activebackground=self.owner.PANEL,
            activeforeground=self.owner.TEXT,
            highlightthickness=0,
            relief="flat",
            bd=0,
            padx=0,
            pady=4,
            font=self._bold_font,
            cursor="hand2",
        )
        self._advanced_toggle.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 8))
        row += 1

        geometry_label = self._label(body, "Геометрия окна")
        geometry_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        geometry_entry = self._entry(body, "geometry")
        geometry_entry.grid(row=row, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        self._advanced_visibility.extend((geometry_label, geometry_entry))
        row += 1

        language_label = self._label(body, "Язык")
        language_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        language_menu = self._option(body, "language", ("ru", "en"), {"ru": "Русский", "en": "English"})
        language_menu.grid(row=row, column=1, columnspan=2, sticky="w", pady=(0, 8))
        self._advanced_visibility.extend((language_label, language_menu))
        row += 1

        log_label = self._label(body, "Уровень лога")
        log_label.grid(row=row, column=0, sticky="w", pady=(0, 8))
        log_menu = self._option(
            body,
            "log_level",
            ("DEBUG", "INFO", "WARNING", "ERROR"),
            {"DEBUG": "Подробный", "INFO": "Обычный", "WARNING": "Предупреждения", "ERROR": "Только ошибки"},
        )
        log_menu.grid(row=row, column=1, columnspan=2, sticky="w", pady=(0, 8))
        self._advanced_visibility.extend((log_label, log_menu))
        row += 1

        checks = tk.Frame(body, bg=self.owner.PANEL)
        checks.grid(row=row, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self._toggle_button(checks, "fullscreen", "Полноэкранный режим").pack(anchor="w", pady=(0, 6))
        self._toggle_button(checks, "camera", "Превью локальной камеры (только LAN)").pack(anchor="w", pady=(0, 6))
        self._advanced_visibility.append(checks)

        buttons = tk.Frame(surface, bg=self.owner.PANEL)
        buttons.pack(fill="x", padx=20, pady=(0, 14))
        tk.Button(
            buttons,
            text="Сохранить и подключить",
            command=self._save,
            bg=self.owner.GREEN,
            fg=self.owner.PANEL,
            activebackground=self.owner.ACCENT,
            activeforeground=self.owner.PANEL,
            relief="flat",
            bd=0,
            padx=14,
            pady=7,
            font=self._bold_font,
        ).pack(side="right")
        tk.Button(
            buttons,
            text="Отмена",
            command=self.close,
            bg=self.owner.BORDER,
            fg=self.owner.TEXT,
            activebackground=self.owner.ACCENT,
            activeforeground=self.owner.PANEL,
            relief="flat",
            bd=0,
            padx=14,
            pady=7,
            font=self._bold_font,
        ).pack(side="right", padx=(0, 10))

    def _toggle_token(self) -> None:
        self._vars["show_token"].set(not bool(self._vars["show_token"].get()))
        shown = bool(self._vars["show_token"].get())
        self._entries["cloud_token"].configure(show="" if shown else "*")
        if self._show_token_button is not None:
            self._show_token_button.configure(text="скрыть" if shown else "показать")

    def _import_slicer_token(self) -> None:
        token = find_slicer_token()
        if not token:
            self._notice(
                "Токен не найден",
                "В логах Anycubic Slicer Next не найден JWT.\n\nВойдите в Slicer Next, дождитесь подключения к Cloud и повторите импорт.",
                tone="warning",
            )
            return
        self._vars["cloud_token"].set(token)
        self._vars["cloud_auth_mode"].set("slicer")
        self._vars["mode"].set("cloud")
        self._notice(
            "Токен найден",
            "Токен Slicer Next импортирован из локального лога.\n\nВыберите Cloud и нажмите «Сохранить и подключить».",
            tone="info",
        )

    def _update_mode_state(self) -> None:
        lan = self._vars["mode"].get() == "lan"
        for widget in self._lan_visibility + self._cloud_visibility:
            widget.grid_remove()
        for widget in self._lan_visibility if lan else self._cloud_visibility:
            widget.grid()
        self._entries["ip"].configure(state="normal" if lan else "disabled")
        state = "disabled" if lan else "normal"
        for widget in self._cloud_controls:
            widget.configure(state=state)
        for value, button in self._mode_buttons.items():
            selected = value == self._vars["mode"].get()
            button.configure(
                bg=self.owner.ACCENT if selected else self.owner.CARD,
                fg=self.owner.PANEL if selected else self.owner.TEXT,
                activebackground=self.owner.ACCENT if selected else self.owner.BORDER,
                activeforeground=self.owner.PANEL if selected else self.owner.TEXT,
            )
        camera_button = self._check_buttons.get("camera")
        if camera_button is not None:
            if not lan and self._vars["camera"].get():
                self._vars["camera"].set(False)
                self._refresh_toggle_button("camera")
            camera_button.configure(state="normal" if lan else "disabled")
        self._update_scroll_state()
        self._resize_for_mode()

    def _open_token_help(self) -> None:
        try:
            webbrowser.open(TOKEN_HELP_URL, new=2)
        except Exception as exc:
            LOGGER.warning("Cannot open token help URL: %s", exc)

    def _notice(self, title: str, text: str, *, tone: str = "info") -> None:
        dialog = tk.Toplevel(self.window)
        dialog.configure(bg=self.owner.BG)
        dialog.overrideredirect(True)
        dialog.transient(self.window)
        dialog.resizable(False, False)
        width, height = 460, 210
        x = self.window.winfo_x() + max(20, (self.window.winfo_width() - width) // 2)
        y = self.window.winfo_y() + max(20, (self.window.winfo_height() - height) // 2)
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        tone_color = {"error": self.owner.RED, "warning": self.owner.AMBER, "info": self.owner.ACCENT}.get(
            tone, self.owner.ACCENT
        )
        surface = tk.Frame(dialog, bg=self.owner.PANEL, highlightbackground=self.owner.BORDER, highlightthickness=1)
        surface.pack(fill="both", expand=True, padx=10, pady=10)
        tk.Label(
            surface,
            text=title,
            anchor="w",
            bg=self.owner.PANEL,
            fg=tone_color,
            font=self.owner._font(11, "bold"),
        ).pack(fill="x", padx=18, pady=(18, 8))
        tk.Label(
            surface,
            text=text,
            anchor="w",
            justify="left",
            wraplength=390,
            bg=self.owner.PANEL,
            fg=self.owner.TEXT,
            font=self._small_font,
        ).pack(fill="both", expand=True, padx=18)
        tk.Button(
            surface,
            text="Понятно",
            command=dialog.destroy,
            bg=self.owner.BORDER,
            fg=self.owner.TEXT,
            activebackground=self.owner.ACCENT,
            activeforeground=self.owner.PANEL,
            relief="flat",
            bd=0,
            padx=14,
            pady=5,
            font=self._bold_font,
            cursor="hand2",
        ).pack(side="right", padx=18, pady=(8, 14))
        dialog.deiconify()
        dialog.update_idletasks()
        dialog.wait_visibility()
        dialog.grab_set()
        dialog.focus_force()
        dialog.wait_window()
        try:
            self.window.grab_set()
        except tk.TclError:
            pass

    def _error(self, text: str) -> None:
        self._notice("Проверьте настройки", text, tone="error")

    def _save(self) -> None:
        mode = self._vars["mode"].get()
        ip = self._vars["ip"].get().strip()
        token = self._vars["cloud_token"].get().strip()
        if mode == "lan" and not ip:
            self._error("Для LAN-режима укажите IP-адрес принтера.")
            return
        if mode == "cloud" and not token:
            self._error("Для Cloud-режима вставьте токен Anycubic Cloud.")
            return
        try:
            printer_id_text = self._vars["cloud_printer_id"].get().strip()
            printer_id = int(printer_id_text) if printer_id_text else None
            if printer_id is not None and printer_id < 0:
                raise ValueError
            poll = int(self._vars["poll"].get())
            opacity = float(self._vars["opacity"].get().replace(",", "."))
        except ValueError:
            self._error("ID принтера, интервал и прозрачность должны быть числами.")
            return
        if poll < 1:
            self._error("Интервал опроса должен быть не меньше 1 секунды.")
            return
        if not 0.25 <= opacity <= 1:
            self._error("Прозрачность должна быть от 0.25 до 1.0.")
            return
        geometry = self._vars["geometry"].get().strip()
        if not re.fullmatch(r"\d+x\d+(?:[+-]\d+){0,2}", geometry):
            self._error("Геометрия должна выглядеть как 520x470+20+20.")
            return
        if mode == "cloud" and self._vars["camera"].get():
            self._error("Превью камеры доступно только в LAN-режиме.")
            return
        values = {
            "mode": mode,
            "ip": ip or None,
            "cloud_token": token,
            "cloud_auth_mode": self._vars["cloud_auth_mode"].get(),
            "cloud_region": self._vars["cloud_region"].get(),
            "cloud_printer_id": printer_id,
            "cloud_printer_name": self._vars["cloud_printer_name"].get().strip() or None,
            "geometry": geometry,
            "opacity": opacity,
            "poll": poll,
            "fullscreen": bool(self._vars["fullscreen"].get()),
            "camera": bool(self._vars["camera"].get()),
            "history_retention_days": getattr(self.owner.args, "history_retention_days", 180),
            "language": self._vars["language"].get(),
            "log_level": self._vars["log_level"].get(),
        }
        try:
            values = normalize_settings(values, strict=True)
        except ValueError as exc:
            self._error(str(exc))
            return
        self.owner.apply_settings(values)
        self.close()

    def close(self) -> None:
        try:
            self.window.grab_release()
            self.window.destroy()
        except tk.TclError:
            pass
        if self.owner.settings_window is self.window:
            self.owner.settings_window = None
            try:
                self.owner.root.attributes("-topmost", True)
                self.owner.root.lift()
            except tk.TclError:
                pass


class TkOSD(OSD):
    WIDTH = 520
    COMPACT_HEIGHT = 470
    CAMERA_HEIGHT = 780
    BG = "#0d1117"
    PANEL = "#171d25"
    CARD = "#202832"
    TRACK = "#303b47"
    BORDER = "#394654"
    TEXT = "#edf1f4"
    MUTED = "#b0bbc7"
    ACCENT = "#80c5d3"
    GREEN = "#94d3a9"
    AMBER = "#e8c083"
    RED = "#e698a1"
    PANEL_RADIUS = 14
    CARD_RADIUS = 10
    PILL_RADIUS = 10

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.language = args.language
        self.labels = UI_TEXT[self.language]
        self.root = tk.Tk()
        self.root.title("Kobra S1 OSD")
        self.root.configure(bg=self.BG)
        self.font_family, self.system_font_size = resolve_ui_font(self.root)
        LOGGER.info(
            "UI font: %s %spt; Tk scaling: %s",
            self.font_family,
            self.system_font_size,
            self.root.tk.call("tk", "scaling"),
        )
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", args.opacity)
        self.root.resizable(False, False)
        self.root.minsize(self.WIDTH, self.CAMERA_HEIGHT if args.camera else self.COMPACT_HEIGHT)
        self._stop_event = threading.Event()
        self._monitor: Monitor | CloudMonitor | None = None
        self._monitor_thread: threading.Thread | None = None
        self._camera_thread: threading.Thread | None = None
        self.camera: CameraStream | None = None
        self._workers: WorkerController | None = None
        self.settings_window: tk.Toplevel | None = None
        self.details_window: tk.Toplevel | None = None
        self.details_text: tk.Text | None = None
        self._closing = False
        if args.fullscreen:
            self.root.attributes("-fullscreen", True)
        else:
            self._apply_window_geometry()
        self.root.bind("<Escape>", lambda _event: self.close())
        self.root.bind("<Key-d>", self.open_details)
        self.root.bind("<Key-D>", self.open_details)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<ButtonPress-1>", self._drag_start)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.after(1500, self._keep_on_top)
        self._updates: queue.Queue[Snapshot] = queue.Queue(maxsize=1)
        self._camera_frames: queue.Queue[bytes] = queue.Queue(maxsize=2)
        self._camera_photo: tk.PhotoImage | None = None
        self._camera_frame_times: deque[float] = deque(maxlen=60)
        self._last_snapshot_at: float | None = None
        self.snapshot = Snapshot()
        self.root.after(100, self._drain_updates)

        self.canvas = tk.Canvas(
            self.root,
            width=self.WIDTH,
            height=self.CAMERA_HEIGHT if args.camera else self.COMPACT_HEIGHT,
            bg=self.BG,
            highlightthickness=0,
        )
        self.canvas.pack(fill="both", expand=True)
        self._draw_ui()
        self._start_workers()

    def _font(self, size: int, weight: str = "normal") -> tuple[str, int, str]:
        """Return a Canvas/Tk font tuple using the Cinnamon interface family."""
        return (self.font_family, size, weight)

    def _apply_window_geometry(self) -> None:
        if self.args.camera:
            position = self.args.geometry[self.args.geometry.find("+") :] if "+" in self.args.geometry else "+20+20"
            self.root.geometry(f"{self.WIDTH}x{self.CAMERA_HEIGHT}{position}")
        else:
            self.root.geometry(self.args.geometry)

    def _start_workers(self) -> None:
        self._camera_frame_times.clear()
        self._camera_photo = None
        while True:
            try:
                self._camera_frames.get_nowait()
            except queue.Empty:
                break

        def monitor_factory(stop_event: threading.Event, publish: Callable[[Snapshot], None]) -> Monitor | CloudMonitor:
            if self.args.mode == "cloud":
                return CloudMonitor(
                    token=self.args.cloud_token,
                    auth_mode=self.args.cloud_auth_mode,
                    region=self.args.cloud_region,
                    printer_id=self.args.cloud_printer_id,
                    printer_name=self.args.cloud_printer_name,
                    poll=self.args.poll,
                    publish=publish,
                    stop_event=stop_event,
                )
            return Monitor(self.args.ip, self.args.poll, publish, stop_event)

        def camera_factory(stop_event: threading.Event, publish: Callable[[bytes], None]) -> CameraStream:
            url = getattr(self.args, "camera_url", "") or f"http://{self.args.ip}:18088/flv"
            return CameraStream(url, publish, stop_event)

        self._workers = WorkerController(
            self.args,
            monitor_factory,
            camera_factory,
            self.update,
            self.update_camera,
            lambda error: Snapshot(status="Нет связи", error=error),
        )
        self._workers.start()
        self.camera = self._workers.camera
        if self.args.camera and self.args.mode == "lan" and self.camera is not None:
            self.root.bind("<Key-v>", self._toggle_camera)
            self.root.bind("<Key-V>", self._toggle_camera)

    def _draw_ui(self) -> None:
        # A deliberately plain HUD surface: no decorative blob shape and no
        # tightly packed cards. The rectangular layout stays legible at any
        # desktop scaling factor.
        self._rounded_box(10, 10, 510, 460, fill=self.PANEL, outline=self.BORDER, radius=self.PANEL_RADIUS)
        self._draw_brand_icon(31, 31)
        self.canvas.create_oval(334, 15, 366, 47, fill=self.PANEL, outline="", tags=("settings_hit",))
        self.canvas.create_text(52, 31, text="KOBRA S1", anchor="w", fill=self.MUTED, font=self._font(9, "bold"))
        self.canvas.create_text(
            350, 31, text="⚙", tags=("settings_icon",), anchor="center", fill=self.MUTED, font=self._font(12)
        )
        self.canvas.create_oval(472, 15, 504, 47, fill=self.PANEL, outline="", tags=("close_hit",))
        self.canvas.create_text(
            487, 31, text="×", tags=("close_icon",), anchor="center", fill=self.MUTED, font=self._font(14)
        )
        for hit_tag, icon_tag in (("settings_hit", "settings_icon"), ("close_hit", "close_icon")):
            for tag in (hit_tag, icon_tag):
                self.canvas.tag_bind(
                    tag, "<Enter>", lambda _event, h=hit_tag, i=icon_tag: self._set_icon_hover(h, i, True)
                )
                self.canvas.tag_bind(
                    tag, "<Leave>", lambda _event, h=hit_tag, i=icon_tag: self._set_icon_hover(h, i, False)
                )
        self.canvas.tag_bind("settings_hit", "<Button-1>", self.open_settings)
        self.canvas.tag_bind("settings_icon", "<Button-1>", self.open_settings)
        self.canvas.tag_bind("close_hit", "<Button-1>", lambda _event: self.close())
        self.canvas.tag_bind("close_icon", "<Button-1>", lambda _event: self.close())
        self.status_pill_bg = self._rounded_box(
            375, 19, 472, 43, fill=self.CARD, outline=self.BORDER, radius=self.PILL_RADIUS
        )
        self.status_item = self.canvas.create_text(
            423, 31, text=self.labels["connecting"], anchor="center", fill=self.TEXT, font=self._font(8, "bold")
        )
        for item in (*self.status_pill_bg, self.status_item):
            self.canvas.addtag_withtag("details_hit", item)
        self.canvas.tag_bind("details_hit", "<Button-1>", self.open_details)

        self.job_item = self.canvas.create_text(
            30, 61, text="—", anchor="nw", fill=self.TEXT, font=self._font(10, "bold")
        )
        self.job_meta_item = self.canvas.create_text(30, 89, text="", anchor="nw", fill=self.MUTED, font=self._font(8))
        self.freshness_item = self.canvas.create_text(
            490, 89, text=f"{self.labels['freshness']}: —", anchor="ne", fill=self.MUTED, font=self._font(8)
        )
        self.progress_item = self.canvas.create_text(
            30, 130, text="—", anchor="w", fill=self.ACCENT, font=self._font(25, "bold")
        )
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
            self.canvas.create_text(
                left + 12, top + 13, text=label, anchor="w", fill=self.MUTED, font=self._font(8, "bold")
            )
            item = self.canvas.create_text(
                left + 12, top + 34, text="—", anchor="w", fill=self.TEXT, font=self._font(12, "bold")
            )
            self.metric_items.append(item)
        bottom_cards = (
            (30, 286, 174, 334, self.labels["fan"]),
            (186, 286, 334, 334, self.labels["speed"]),
            (346, 286, 490, 334, self.labels["color"]),
        )
        for left, top, right, bottom, label in bottom_cards:
            if label == self.labels["color"]:
                self.color_card = self._rounded_box(
                    left, top, right, bottom, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS
                )
                self.color_label_item = self.canvas.create_text(
                    left + 12, top + 12, text=label, anchor="w", fill=self.MUTED, font=self._font(8, "bold")
                )
                self.material_item = self.canvas.create_text(
                    right - 12, bottom - 10, text="—", anchor="se", fill=self.TEXT, font=self._font(10, "bold")
                )
            else:
                self._rounded_box(
                    left, top, right, bottom, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS
                )
                self.canvas.create_text(
                    left + 12, top + 12, text=label, anchor="w", fill=self.MUTED, font=self._font(8, "bold")
                )
        self.fan_item = self.canvas.create_text(
            42, 318, text="—", anchor="w", fill=self.TEXT, font=self._font(10, "bold")
        )
        self.speed_item = self.canvas.create_text(
            198, 318, text="—", anchor="w", fill=self.TEXT, font=self._font(10, "bold")
        )

        self._rounded_box(30, 348, 490, 436, fill=self.CARD, outline=self.BORDER, radius=self.CARD_RADIUS)
        self.canvas.create_text(
            42, 364, text=self.labels["ace"], anchor="w", fill=self.MUTED, font=self._font(8, "bold")
        )
        self.ace_temp_item = self.canvas.create_text(
            478, 364, text="—", anchor="e", fill=self.MUTED, font=self._font(8)
        )
        self.ace_items: list[tuple[int, list[int], int]] = []
        self.ace_status_items: list[int] = []
        for row in range(2):
            y = 393 + row * 30
            material_item = self.canvas.create_text(
                42, y, text="", anchor="w", fill=self.TEXT, font=self._font(9, "bold"), state="hidden"
            )
            dots = []
            for slot in range(4):
                x = 145 + slot * 24
                if row == 0:
                    self.canvas.create_text(
                        x, 379, text=str(slot + 1), anchor="center", fill=self.MUTED, font=self._font(7, "bold")
                    )
                dots.append(
                    self.canvas.create_oval(
                        x - 6, y - 6, x + 6, y + 6, fill=self.PANEL, outline=self.BORDER, width=1, state="hidden"
                    )
                )
            self.ace_items.append((material_item, dots, y))
            self.ace_status_items.append(
                self.canvas.create_text(
                    478,
                    y,
                    text="",
                    anchor="e",
                    fill=self.MUTED,
                    font=self._font(8, "bold"),
                )
            )

        self.error_item = self.canvas.create_text(
            30, 447, text="", anchor="nw", fill=self.RED, width=460, font=self._font(8)
        )
        self.camera_item = None
        self.camera_frame = None
        self.camera_hint = None
        if self.args.camera:
            self.canvas.create_line(30, 464, 490, 464, fill=self.BORDER)
            self.camera_hint = self.canvas.create_text(
                30, 482, text=self.labels["camera_connecting"], anchor="w", fill=self.MUTED, font=self._font(8, "bold")
            )
            self.camera_frame = self._rounded_box(
                30, 500, 490, 759, fill="#000000", outline=self.BORDER, radius=self.CARD_RADIUS
            )
            self.camera_item = self.canvas.create_image(260, 629.5, anchor="center", state="normal")

    def _rounded_box(
        self, left: int, top: int, right: int, bottom: int, *, fill: str, outline: str, radius: int, width: int = 1
    ) -> list[int]:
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
            items.extend(
                [
                    self.canvas.create_line(left + radius, top, right - radius, top, fill=outline, width=width),
                    self.canvas.create_line(right, top + radius, right, bottom - radius, fill=outline, width=width),
                    self.canvas.create_line(right - radius, bottom, left + radius, bottom, fill=outline, width=width),
                    self.canvas.create_line(left, bottom - radius, left, top + radius, fill=outline, width=width),
                    self.canvas.create_arc(
                        left,
                        top,
                        left + 2 * radius,
                        top + 2 * radius,
                        start=90,
                        extent=90,
                        style="arc",
                        outline=outline,
                        width=width,
                    ),
                    self.canvas.create_arc(
                        right - 2 * radius,
                        top,
                        right,
                        top + 2 * radius,
                        start=0,
                        extent=90,
                        style="arc",
                        outline=outline,
                        width=width,
                    ),
                    self.canvas.create_arc(
                        right - 2 * radius,
                        bottom - 2 * radius,
                        right,
                        bottom,
                        start=270,
                        extent=90,
                        style="arc",
                        outline=outline,
                        width=width,
                    ),
                    self.canvas.create_arc(
                        left,
                        bottom - 2 * radius,
                        left + 2 * radius,
                        bottom,
                        start=180,
                        extent=90,
                        style="arc",
                        outline=outline,
                        width=width,
                    ),
                ]
            )
        return items

    def _set_icon_hover(self, hit_tag: str, icon_tag: str, active: bool) -> None:
        try:
            self.canvas.itemconfigure(hit_tag, fill=self.CARD if active else self.PANEL)
            self.canvas.itemconfigure(icon_tag, fill=self.TEXT if active else self.MUTED)
            self.canvas.configure(cursor="hand2" if active else "")
        except tk.TclError:
            pass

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
        return "#%02x%02x%02x" % color

    @staticmethod
    def _surface_text(surface: str) -> str:
        red = int(surface[1:3], 16)
        green = int(surface[3:5], 16)
        blue = int(surface[5:7], 16)
        luminance = (0.299 * red) + (0.587 * green) + (0.114 * blue)
        return OSD.PANEL if luminance > 125 else OSD.TEXT

    @staticmethod
    def _slot_outline(color: tuple[int, int, int] | None) -> str:
        if color is None:
            return OSD.BORDER
        luminance = (0.299 * color[0]) + (0.587 * color[1]) + (0.114 * color[2])
        if luminance >= 80:
            return OSD.BORDER
        # A muted, color-tinted edge keeps very dark filaments visible without
        # introducing the bright white contour that clashes with the HUD.
        mixed = tuple(round(channel * 0.35 + base * 0.65) for channel, base in zip(color, (95, 105, 100)))
        return "#%02x%02x%02x" % mixed

    def _draw_brand_icon(self, center_x: int, center_y: int) -> None:
        """Draw the small printer mark used in the OSD header."""
        self.canvas.create_oval(
            center_x - 10, center_y - 10, center_x + 10, center_y + 10, fill=self.CARD, outline=self.BORDER
        )
        self.canvas.create_rectangle(
            center_x - 6, center_y - 3, center_x + 6, center_y + 6, fill=self.ACCENT, outline=""
        )
        self.canvas.create_rectangle(
            center_x - 4, center_y - 7, center_x + 4, center_y - 2, fill=self.PANEL, outline=self.ACCENT, width=1
        )
        self.canvas.create_line(center_x - 3, center_y + 2, center_x + 3, center_y + 2, fill=self.PANEL, width=1)
        self.canvas.create_oval(center_x + 3, center_y + 4, center_x + 5, center_y + 6, fill=self.GREEN, outline="")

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
            if self.settings_window is not None:
                self.root.attributes("-topmost", False)
                self.settings_window.attributes("-topmost", True)
                self.settings_window.lift()
            else:
                self.root.attributes("-topmost", True)
                self.root.lift()
            self.root.after(1500, self._keep_on_top)
        except tk.TclError:
            pass

    def open_settings(self, _event: tk.Event | None = None) -> None:
        if self.settings_window is not None:
            try:
                self.settings_window.deiconify()
                self.settings_window.lift()
                self.settings_window.focus_force()
                return
            except tk.TclError:
                self.settings_window = None
        SettingsDialog(self)

    def _stop_workers(self) -> None:
        if self._workers is not None:
            self._workers.stop()
            self._workers = None
        self.camera = None
        try:
            self.root.unbind("<Key-v>")
            self.root.unbind("<Key-V>")
        except tk.TclError:
            pass

    def apply_settings(self, values: dict[str, Any]) -> None:
        self._stop_workers()
        for key, value in values.items():
            setattr(self.args, key, value)
        self.language = self.args.language
        self.labels = UI_TEXT[self.language]
        logging.getLogger().setLevel(getattr(logging, self.args.log_level))
        save_settings({key: getattr(self.args, key, None) for key in CONFIG_KEYS})
        self.root.attributes("-alpha", self.args.opacity)
        self.root.attributes("-fullscreen", bool(self.args.fullscreen))
        self.root.minsize(self.WIDTH, self.CAMERA_HEIGHT if self.args.camera else self.COMPACT_HEIGHT)
        if not self.args.fullscreen:
            self._apply_window_geometry()
        self.canvas.destroy()
        self.canvas = tk.Canvas(
            self.root,
            width=self.WIDTH,
            height=self.CAMERA_HEIGHT if self.args.camera else self.COMPACT_HEIGHT,
            bg=self.BG,
            highlightthickness=0,
        )
        self.canvas.pack(fill="both", expand=True)
        self._last_snapshot_at = None
        self._draw_ui()
        self._start_workers()

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._stop_workers()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def update(self, snapshot: Snapshot) -> None:
        # MQTT callbacks run outside Tk's main thread.  Queue the snapshot and
        # let Tk consume it from its own event loop instead of calling Tk from
        # the worker thread.
        put_latest(self._updates, snapshot)

    def _drain_updates(self) -> None:
        latest = None
        try:
            while True:
                latest = self._updates.get_nowait()
        except queue.Empty:
            pass
        if latest is not None:
            self._apply(latest)
            self._refresh_details()
        self._update_freshness()
        latest_frame = None
        try:
            while True:
                latest_frame = self._camera_frames.get_nowait()
        except queue.Empty:
            pass
        if latest_frame is not None and self.camera_item is not None:
            try:
                self._camera_photo = tk.PhotoImage(data=latest_frame, format="PPM")
                self.canvas.itemconfigure(self.camera_item, image=self._camera_photo, state="normal")
                self._camera_frame_times.append(time.monotonic())
                if self.camera_hint is not None:
                    self.canvas.itemconfigure(self.camera_hint, text=self.labels["camera_hide"])
            except tk.TclError:
                if self._workers is not None:
                    self._workers.metrics.record_camera_error()
        try:
            self.root.after(100, self._drain_updates)
        except tk.TclError:
            pass

    def _update_freshness(self) -> None:
        if self._last_snapshot_at is None:
            text = f"{self.labels['freshness']}: —"
            color = self.MUTED
        else:
            age = max(0, int(time.monotonic() - self._last_snapshot_at))
            text = (
                f"{self.labels['freshness']}: {age}с"
                if self.language == "ru"
                else f"{self.labels['freshness']}: {age}s"
            )
            fresh_limit = max(5, self.args.poll)
            stale_limit = max(10, self.args.poll * 2)
            color = self.GREEN if age <= fresh_limit else self.AMBER if age <= stale_limit else self.RED
        self.canvas.itemconfigure(self.freshness_item, text=text, fill=color)

    def update_camera(self, frame: bytes) -> None:
        try:
            self._camera_frames.put_nowait(frame)
        except queue.Full:
            if self._workers is not None:
                self._workers.metrics.record_camera_drop()
            try:
                self._camera_frames.get_nowait()
                self._camera_frames.put_nowait(frame)
            except queue.Empty:
                pass

    def _camera_diagnostics_text(self) -> str:
        if not self.args.camera:
            return ""
        metrics = self._workers.metrics.snapshot() if self._workers is not None else None
        queued_frames = metrics.camera_frames if metrics is not None else 0
        queue_replacements = metrics.dropped_camera_frames if metrics is not None else 0
        reconnects = getattr(metrics, "camera_reconnects", 0) if metrics is not None else 0
        camera_errors = getattr(metrics, "camera_errors", 0) if metrics is not None else 0
        seconds = self.labels.get("seconds_short", "s")
        if not self._camera_frame_times:
            frame_state = self.labels["camera_no_frame"]
        else:
            age = max(0, int(time.monotonic() - self._camera_frame_times[-1]))
            key = "camera_frame_stale" if age > 3 else "camera_frame_recent"
            frame_state = self.labels[key].format(age=age, seconds=seconds)
        resolution = "—"
        if self._camera_photo is not None:
            resolution = f"{self._camera_photo.width()}×{self._camera_photo.height()}"
        recent = [sample for sample in self._camera_frame_times if time.monotonic() - sample <= 1.5]
        fps = round((len(recent) - 1) / (recent[-1] - recent[0])) if len(recent) > 1 and recent[-1] > recent[0] else "—"
        values = (
            self.labels["camera_stat_resolution"].format(value=resolution),
            self.labels["camera_stat_fps"].format(value=fps),
            self.labels["camera_stat_frame_age"].format(value=frame_state),
            self.labels["camera_stat_frames"].format(value=queued_frames),
            self.labels["camera_stat_queue_replacements"].format(value=queue_replacements),
            self.labels["camera_stat_reconnects"].format(value=reconnects),
            self.labels["camera_stat_errors"].format(value=camera_errors),
            self.labels["camera_stat_latency_unknown"],
        )
        return "\n".join(values)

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

    def open_details(self, _event: tk.Event | None = None) -> None:
        if self.details_window is not None:
            try:
                self.details_window.deiconify()
                self.details_window.lift()
                self.details_window.focus_force()
                self._refresh_details()
                return
            except tk.TclError:
                self.details_window = None
        window = tk.Toplevel(self.root)
        self.details_window = window
        window.title(self.labels["details_title"])
        window.configure(bg=self.PANEL)
        window.geometry("560x650")
        window.minsize(420, 420)
        window.protocol("WM_DELETE_WINDOW", self._close_details)
        text = tk.Text(
            window,
            bg=self.PANEL,
            fg=self.TEXT,
            insertbackground=self.TEXT,
            relief="flat",
            borderwidth=0,
            padx=16,
            pady=16,
            wrap="word",
            font=self._font(10),
        )
        text.pack(fill="both", expand=True)
        self.details_text = text
        self._refresh_details()

    def _refresh_details(self) -> None:
        if self.details_text is None or self.details_window is None:
            return
        try:
            content = format_telemetry_details(
                getattr(self, "snapshot", Snapshot()),
                self.labels,
                status_text=self._display_status(getattr(self, "snapshot", Snapshot()).status),
                phase_text=self._display_phase(getattr(self, "snapshot", Snapshot()).phase),
                duration_formatter=self._display_duration,
                report_interval_seconds=self.args.poll,
                camera_diagnostics=self._camera_diagnostics_text(),
            )
            self.details_text.configure(state="normal")
            self.details_text.delete("1.0", "end")
            self.details_text.insert("1.0", content)
            self.details_text.configure(state="disabled")
        except tk.TclError:
            self._close_details()

    def _close_details(self) -> None:
        if self.details_window is not None:
            try:
                self.details_window.destroy()
            except tk.TclError:
                pass
        self.details_window = None
        self.details_text = None

    def _display_status(self, status: str) -> str:
        labels = {
            "Подключение…": "connecting",
            "Онлайн": "online",
            "Связь потеряна": "no_connection",
            "Нет связи": "no_connection",
            "Печать": "printing",
            "Завершено": "finished",
            "Отменено": "cancelled",
            "Пауза": "paused",
            "Занят": "busy",
            "Ошибка": "error",
            "Офлайн": "offline",
            "Готов": "ready",
        }
        return self.labels[labels[status]] if status in labels else self.labels["busy"]

    def _display_duration(self, value: str) -> str:
        if self.language == "en":
            return value.replace("д ", "d ").replace(" days, ", "d ")
        return value.replace(" days, ", "д ")

    def _display_phase(self, phase: str) -> str:
        return self.labels.get(f"phase_{phase}", "") if phase else ""

    def _display_ace_status(self, status: Any) -> str:
        state = getattr(status, "state", "ready")
        label = self.labels.get(f"ace_{state}", self.labels.get(f"phase_{state}", ""))
        if not label:
            return ""
        if state == "ready":
            return label
        parts = [label]
        target = getattr(status, "target", "—")
        remaining = getattr(status, "remaining", "—")
        humidity = getattr(status, "humidity", "—")
        if target != "—":
            parts.append(target)
        if remaining != "—":
            parts.append(self._display_duration(remaining))
        if state == "drying" and humidity != "—":
            parts.append(humidity)
        return " · ".join(parts)

    def _display_speed(self, speed: str) -> str:
        labels = {"SILENT": "silent", "STANDARD": "standard", "SPORT": "sport"}
        return self.labels[labels[speed]] if speed in labels else "—"

    def _apply(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        if snapshot.connected and (
            snapshot.job != "—" or snapshot.nozzle != "—" or snapshot.bed != "—" or snapshot.ace_boxes
        ):
            self._last_snapshot_at = time.monotonic()
        show_progress = snapshot.status in ("Печать", "Пауза", "Занят", "Завершено", "Отменено")
        progress_text = f"{snapshot.progress:.0f}%" if show_progress and snapshot.progress is not None else "—"
        self.canvas.itemconfigure(self.status_item, text=self._display_status(snapshot.status))
        self.canvas.itemconfigure(self.job_item, text=self._fit_job(snapshot.job))
        meta_parts = []
        phase_text = self._display_phase(snapshot.phase)
        if phase_text:
            meta_parts.append(phase_text)
        if snapshot.print_time != "—":
            meta_parts.append(f"{self.labels['print_time']}:  {self._display_duration(snapshot.print_time)}")
        meta = " · ".join(meta_parts)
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
        color_text = self._surface_text(color_surface)
        self.canvas.itemconfigure(self.color_label_item, fill=color_text)
        self.canvas.itemconfigure(self.material_item, text=snapshot.filament_material, fill=color_text)
        ace_temp_text = (
            " · ".join(f"A{index} {value}" for index, value in enumerate(snapshot.ace_temperatures, 1)) or "—"
        )
        self.canvas.itemconfigure(self.ace_temp_item, text=ace_temp_text)
        for row, (box_item, dots, _y) in enumerate(self.ace_items):
            if row >= len(snapshot.ace_boxes):
                self.canvas.itemconfigure(box_item, state="hidden")
                self.canvas.itemconfigure(self.ace_status_items[row], state="hidden")
                for dot in dots:
                    self.canvas.itemconfigure(dot, state="hidden")
                continue
            box_name, material, colors, loaded_slot = snapshot.ace_boxes[row]
            self.canvas.itemconfigure(box_item, state="normal", text=box_name)
            ace_status_text = (
                self._display_ace_status(snapshot.ace_statuses[row]) if row < len(snapshot.ace_statuses) else ""
            )
            self.canvas.itemconfigure(
                self.ace_status_items[row],
                state="normal" if ace_status_text else "hidden",
                text=ace_status_text,
                fill=self.AMBER
                if row < len(snapshot.ace_statuses) and snapshot.ace_statuses[row].state != "ready"
                else self.MUTED,
            )
            for slot, dot in enumerate(dots):
                slot_color = colors[slot] if slot < len(colors) else None
                fill = "#%02x%02x%02x" % slot_color if slot_color is not None else self.PANEL
                outline = self.GREEN if slot == loaded_slot else self._slot_outline(slot_color)
                self.canvas.itemconfigure(
                    dot, state="normal", fill=fill, outline=outline, width=2 if slot == loaded_slot else 1
                )
        error = ""
        if snapshot.status in ("Нет связи", "Связь потеряна"):
            error = snapshot.error or self.labels["connection_error"]
        elif snapshot.error_message or snapshot.error_code is not None:
            code = f" [{snapshot.error_code}]" if snapshot.error_code is not None else ""
            error = f"{self.labels['error']}{code}: {snapshot.error_message or '—'}"
        self.canvas.itemconfigure(self.error_item, text=error)
        progress = max(0, min(100, snapshot.progress or 0)) / 100 if show_progress else 0
        self.canvas.coords(self.bar_fill, 135, 125, 135 + 355 * progress, 135)
        status = snapshot.status.lower()
        color = (
            self.GREEN
            if "печать" in status or "онлайн" in status or "готов" in status
            else self.AMBER
            if "пауз" in status or "занят" in status
            else self.RED
            if "связ" in status or "нет" in status or "офлайн" in status or "ошиб" in status or "отмен" in status
            else self.ACCENT
        )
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
            "#94d3a9": "#22332a",
            "#e8c083": "#372f22",
            "#e698a1": "#38242a",
            "#80c5d3": "#203239",
        }
        return surfaces.get(color, "#203239")

    @staticmethod
    def _fit_job(job: str) -> str:
        if len(job) <= 44:
            return job
        # Preserve the beginning and the extension-like ending while keeping
        # the title inside the fixed OSD height.
        return f"{job[:27]}…{job[-16:]}"


# Preserve the name used by the original monolithic frontend.
LegacyTkOSD = TkOSD
