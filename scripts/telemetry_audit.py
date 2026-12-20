#!/usr/bin/env python3
"""Read-only audit of anycubic-lan state versus the OSD Snapshot.

The command performs the normal discovery/query flow, never sends printer
control commands, and emits only state fields plus a redacted value view. It
is intentionally independent of GTK so it can be used on a headless target.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import deque
from collections.abc import Mapping
from dataclasses import fields, is_dataclass, replace
from enum import Enum
from typing import Any

import aiohttp
from anycubic_lan import __version__ as LAN_VERSION, handshake

from domain import Snapshot, TelemetryEvent, lan_snapshot, report_event
from telemetry import _ObservedLanClient


SENSITIVE_FIELDS = frozenset({"token", "password", "file_upload_url", "fileUploadurl"})


def _safe(value: Any, field_name: str = "") -> Any:
    """Convert library objects to JSON without exposing handshake secrets."""
    if field_name in SENSITIVE_FIELDS or field_name.lower() in {name.lower() for name in SENSITIVE_FIELDS}:
        return "<redacted>"
    if isinstance(value, Enum):
        return value.name
    if is_dataclass(value):
        return {field.name: _safe(getattr(value, field.name), field.name) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _safe(item, str(key)) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _schema(value: Any) -> Any:
    """Return dataclass field names recursively, without runtime values."""
    if is_dataclass(value):
        return {field.name: _schema(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, (tuple, list)):
        return _schema(value[0]) if value else []
    if isinstance(value, Mapping):
        return {"<mapping>": "key -> value"}
    return type(value).__name__


def _state_score(state: Any) -> int:
    """Prefer the most complete merged state when replies arrive out of order."""
    score = 0
    for name, weight in (
        ("printer_state", 2),
        ("job", 3),
        ("temperatures", 2),
        ("fans", 1),
        ("features", 1),
        ("ace_boxes", 3),
        ("ai_settings", 1),
        ("peripherals", 1),
        ("position", 1),
        ("lights", 1),
        ("external_filament_box", 1),
    ):
        value = getattr(state, name, None)
        if value not in (None, (), {}, ""):
            score += weight
    return score


def _state_summary(state: Any) -> dict[str, Any]:
    return {
        "score": _state_score(state),
        "printer_state": getattr(state, "printer_state", None),
        "job": getattr(getattr(state, "job", None), "filename", None),
        "ace_boxes": len(getattr(state, "ace_boxes", ()) or ()),
        "has_ai_settings": getattr(state, "ai_settings", None) is not None,
        "has_peripherals": getattr(state, "peripherals", None) is not None,
        "has_position": getattr(state, "position", None) is not None,
        "light_count": len(getattr(state, "lights", ()) or ()),
        "has_external_filament": getattr(state, "external_filament_box", None) is not None,
    }


async def collect(ip: str, timeout: float) -> dict[str, Any]:
    state_holder: list[Any] = []
    observed_events: deque[TelemetryEvent] = deque(maxlen=64)
    ready = asyncio.Event()

    async with aiohttp.ClientSession() as session:
        connection = await handshake(session, ip, request_timeout=timeout)
        client = _ObservedLanClient(
            connection,
            report_listener=lambda report: observed_events.append(report_event(report)),
        )

        def on_state(state: Any) -> None:
            state_holder.append(state)
            if state.printer_state is not None and (
                state.job is not None or state.temperatures.nozzle is not None or state.ace_boxes
            ):
                ready.set()

        client.add_state_listener(on_state)
        await client.connect()
        try:
            await client.query_all()
            try:
                await asyncio.wait_for(ready.wait(), timeout=timeout)
            except TimeoutError:
                pass
            # query_all only publishes requests; reports arrive asynchronously.
            # Keep the socket open briefly after the first usable report so the
            # audit sees the merged ACE, AI, light and peripheral responses too.
            await asyncio.sleep(min(3.0, max(1.0, timeout / 2)))
        finally:
            await client.disconnect()

    if not state_holder:
        raise RuntimeError("anycubic-lan returned no PrinterState after query_all")
    state = max(enumerate(state_holder), key=lambda item: (_state_score(item[1]), item[0]))[1]
    snapshot: Snapshot = lan_snapshot(state)
    current_job = getattr(state, "job", None)
    task_id = getattr(current_job, "task_id", None)
    if current_job is not None and task_id not in (None, 0) and not getattr(current_job, "is_finished", False):
        cached_speed: tuple[str, float] | None = None
        for event in observed_events:
            if event.kind == "print" and event.action == "start":
                cached_speed = None
            if event.reported_speed_percent is not None and event.job_task_id:
                cached_speed = (event.job_task_id, event.reported_speed_percent)
        if cached_speed is not None and cached_speed[0] == str(task_id) and snapshot.speed_percent == "—":
            snapshot = replace(snapshot, speed_percent=f"{cached_speed[1]:g}%")
    return {
        "library": {"name": "anycubic-lan", "version": LAN_VERSION},
        "observed_state_updates": len(state_holder),
        "state_update_summaries": [_state_summary(item) for item in state_holder],
        "observed_print_speed_reports": [
            {"action": event.action, "speed_percent": event.reported_speed_percent}
            for event in observed_events
            if event.kind == "print" and event.reported_speed_percent is not None
        ],
        "state_schema": _schema(state),
        "observed_state": _safe(state),
        "snapshot": _safe(snapshot),
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--ip", required=True, help="Printer IP address")
    result.add_argument("--timeout", type=float, default=10.0, help="Handshake and initial query timeout")
    return result


def main() -> None:
    args = parser().parse_args()
    print(json.dumps(asyncio.run(collect(args.ip, args.timeout)), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
