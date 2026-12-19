"""Pure construction of isolated, per-printer runtime profiles."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from argparse import Namespace
from pathlib import Path
import re

from print_history import printer_history_path


@dataclass(frozen=True)
class RuntimePrinterProfile:
    """One independent GTK/session configuration for a selected printer."""

    profile_id: str
    name: str
    args: Namespace
    history_path: Path | None = None


def build_runtime_profiles(args: Namespace, additional_ips: tuple[str, ...] = ()) -> tuple[RuntimePrinterProfile, ...]:
    """Create fresh per-window argument objects without shared mutable config."""
    unique_ips = tuple(dict.fromkeys(ip.strip() for ip in additional_ips if ip and ip.strip()))
    base = copy.deepcopy(args)
    base.multi_printer = bool(unique_ips)
    profiles = [_profile(base, history_path=None)]

    geometry_match = re.fullmatch(r"(\d+x\d+)([+-]\d+)?([+-]\d+)?", getattr(args, "geometry", ""))
    dimensions = geometry_match.group(1) if geometry_match else "520x470"
    base_x = int(geometry_match.group(2) or "+20") if geometry_match else 20
    base_y = int(geometry_match.group(3) or "+20") if geometry_match else 20
    for index, ip in enumerate(unique_ips, start=1):
        device_args = copy.deepcopy(args)
        device_args.ip = ip
        device_args.multi_printer = True
        device_args.geometry = f"{dimensions}+{base_x + 540 * index}+{base_y + 24 * index}"
        profiles.append(_profile(device_args, history_path=printer_history_path(ip)))
    return tuple(profiles)


def _profile(args: Namespace, *, history_path: Path | None) -> RuntimePrinterProfile:
    mode = str(getattr(args, "mode", "lan"))
    if mode == "cloud":
        identity = getattr(args, "cloud_printer_id", None) or getattr(args, "cloud_printer_name", None)
        name = str(getattr(args, "cloud_printer_name", None) or identity or "Anycubic Cloud printer")
    else:
        identity = getattr(args, "ip", "")
        name = str(identity or "Anycubic printer")
    profile_id = f"{mode}:{identity or 'unselected'}"
    return RuntimePrinterProfile(profile_id, name, args, history_path)
