"""LAN and Cloud telemetry adapters.

The transport layer intentionally knows nothing about the UI. The GTK
frontend registers the Snapshot normalizers once during application import;
this keeps the public helpers in ``kobra_osd`` while allowing network workers
to be tested and evolved independently.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from dataclasses import replace
from enum import StrEnum
import logging
import random
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

import aiohttp
from anycubic_lan import AnycubicLanClient, handshake, parse_message

from domain import ReportFieldObservation, TelemetryEvent, filament_color_group, report_event
from errors import AuthenticationError, DependencyError, KobraError, NetworkError, PayloadError, classify_error
from observability import RuntimeMetrics
from acepro import FilamentPath, parse_acepro_status


LOGGER = logging.getLogger(__name__)
__all__ = ["CloudMonitor", "Monitor", "ReconnectBackoff", "configure_runtime"]

_ORIGINAL_LAN_CLIENT = AnycubicLanClient

_Snapshot: type[Any] | None = None
_lan_snapshot: Callable[[Any], Any] | None = None
_cloud_snapshot: Callable[[Any], Any] | None = None
_redact_message: Callable[..., str] | None = None


class _VideoCommandKind(StrEnum):
    """LAN command kind not yet included in the public anycubic-lan enum."""

    VIDEO = "video"


class _ReportSchemaTracker:
    """Keep a bounded session-only count of field paths and value types."""

    MAX_FIELDS = 256

    def __init__(self) -> None:
        self._fields: dict[tuple[str, str, str, str], ReportFieldObservation] = {}

    @staticmethod
    def _label(value: str) -> str:
        value = value[:48]
        return value if value.isascii() and all(char.isalnum() or char in "_-" for char in value) else "unknown"

    def observe(self, event: TelemetryEvent) -> None:
        now = time.monotonic()
        for field, value_type in event.payload_schema:
            key = (self._label(event.kind), self._label(event.action), field[:180], value_type[:24])
            previous = self._fields.get(key)
            self._fields[key] = ReportFieldObservation(
                kind=key[0],
                action=key[1],
                field=key[2],
                value_type=key[3],
                count=(previous.count + 1) if previous is not None else 1,
                last_seen_at=now,
            )
        while len(self._fields) > self.MAX_FIELDS:
            oldest = min(self._fields, key=lambda key: self._fields[key].last_seen_at)
            del self._fields[oldest]

    def snapshot(self) -> tuple[ReportFieldObservation, ...]:
        return tuple(sorted(self._fields.values(), key=lambda item: item.last_seen_at, reverse=True))


class _ObservedLanClient(AnycubicLanClient):
    """Add report observation without changing anycubic-lan commands/state."""

    def __init__(self, *args: Any, report_listener: Callable[[Any], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._report_listener = report_listener

    def _handle_message(self, topic: str, payload: bytes) -> None:
        try:
            report = parse_message(payload, topic)
            if report is not None:
                self._report_listener(report)
        except Exception:
            LOGGER.debug("Could not observe LAN report", exc_info=True)
        super()._handle_message(topic, payload)


def configure_runtime(
    snapshot_type: type[Any],
    lan_snapshot: Callable[[Any], Any],
    cloud_snapshot: Callable[[Any], Any],
    redact_message: Callable[..., str],
) -> None:
    """Register application-domain adapters without importing the UI module."""
    global _Snapshot, _lan_snapshot, _cloud_snapshot, _redact_message
    _Snapshot = snapshot_type
    _lan_snapshot = lan_snapshot
    _cloud_snapshot = cloud_snapshot
    _redact_message = redact_message


def _snapshot(**values: Any) -> Any:
    if _Snapshot is None:
        raise RuntimeError("telemetry runtime is not configured")
    return _Snapshot(**values)


def _pick(obj: Any, *names: str, default: Any = None) -> Any:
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


def _task_id_key(value: Any) -> str | None:
    """Normalize a nonzero task id, including firmware's reusable ``-1`` id."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value) if value != 0 else None
    if isinstance(value, str):
        normalized = value.strip()
        if normalized.isdecimal() or (normalized.startswith("-") and normalized[1:].isdecimal()):
            numeric = int(normalized)
            return str(numeric) if numeric != 0 else None
    return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _ace_color_groups(report: Any) -> dict[tuple[int | None, int, int], tuple[tuple[int, int, int], ...]]:
    """Read slot palettes from the raw ACE payload before the LAN parser drops them."""
    data = _pick(report, "envelope.data")
    if isinstance(data, list):
        boxes = data
    elif isinstance(data, Mapping):
        boxes = data.get("multi_color_box")
        if isinstance(boxes, Mapping):
            boxes = [boxes]
        elif boxes is None and (data.get("id") is not None or data.get("box_id") is not None):
            boxes = [data]
    else:
        return {}
    if not isinstance(boxes, list):
        return {}

    result: dict[tuple[int | None, int, int], tuple[tuple[int, int, int], ...]] = {}
    for box_order, box in enumerate(boxes, start=1):
        if not isinstance(box, Mapping):
            continue
        box_id = _int_or_none(box.get("id", box.get("box_id")))
        slots = box.get("slots")
        if not isinstance(slots, list):
            continue
        for slot_order, slot in enumerate(slots):
            if not isinstance(slot, Mapping):
                continue
            slot_index = _int_or_none(slot.get("index", slot.get("slot_index", slot_order)))
            if slot_index is None:
                continue
            # Missing/None means that this report did not include a palette
            # update. Only an explicit empty list clears a cached gradient.
            raw_palette = slot.get("color_group")
            if not isinstance(raw_palette, (tuple, list)):
                continue
            palette = filament_color_group(raw_palette)
            if raw_palette and not palette:
                # Do not let a malformed non-empty payload erase the last
                # usable palette. An explicit [] remains the clear signal.
                continue
            if box_id is not None:
                # The physical box ID survives a changed list/order in partial reports.
                result[(box_id, 0, slot_index)] = palette
            else:
                # Order is the only available identity when both raw and
                # normalized LAN states omit the physical box ID.
                result[(None, box_order, slot_index)] = palette
    return result


def _remember_ace_color_groups(
    cache: dict[tuple[int | None, int, int], tuple[tuple[int, int, int], ...]], report: Any
) -> None:
    updates = _ace_color_groups(report)
    if not updates:
        return
    # Reports may contain only one slot. Update only fields actually present;
    # clearing a whole box here drops palettes for untouched slots.
    cache.update(updates)


def _ace_feed_status_updates(report: Any) -> dict[int, tuple[str, int] | None]:
    """Extract explicit, per-box ACE feed/retract activity from raw reports.

    ``anycubic-lan`` currently drops the nested ``feed_status`` object while
    merging ``multiColorBox`` reports, so read only its documented box id,
    local slot and operation type before that merge. Type 3 is ACE Finish and
    is intentionally not presented as Extrude or Retract.
    """
    if _pick(report, "envelope.kind") != "multiColorBox":
        return {}
    data = _pick(report, "envelope.data")
    if isinstance(data, list):
        boxes = data
    elif isinstance(data, Mapping):
        boxes = data.get("multi_color_box")
        if isinstance(boxes, Mapping):
            boxes = [boxes]
        elif boxes is None and (data.get("id") is not None or data.get("box_id") is not None):
            boxes = [data]
    else:
        return {}
    if not isinstance(boxes, list):
        return {}

    updates: dict[int, tuple[str, int] | None] = {}
    for box in boxes:
        if not isinstance(box, Mapping) or "feed_status" not in box:
            continue
        box_id = _int_or_none(box.get("id", box.get("box_id")))
        if box_id is None:
            continue
        feed = box.get("feed_status")
        phase = ""
        slot = None
        if isinstance(feed, Mapping):
            raw_slot = feed.get("slot_index")
            raw_type = feed.get("type")
            raw_status = feed.get("current_status")
            if not any(isinstance(value, bool) for value in (raw_slot, raw_type, raw_status)):
                slot = _int_or_none(raw_slot)
                feed_type = _int_or_none(raw_type)
                current_status = _int_or_none(raw_status)
                if (
                    slot is not None
                    and 0 <= slot < 4
                    and feed_type in {1, 2}
                    # Some firmware reports carry only the requested slot and
                    # feed type. That is still explicit activity; reject only
                    # reports with a known terminal/error status.
                    and (current_status is None or current_status not in {-1, 10, 11})
                ):
                    phase = "feeding" if feed_type == 1 else "unfeeding"
        updates[box_id] = (phase, slot) if phase and slot is not None else None
    return updates


def _apply_ace_color_groups(snapshot: Any, cache: Mapping) -> Any:
    """Overlay raw slot palettes onto normalized snapshots without mutating state."""
    details = []
    changed = False
    for box_order, box in enumerate(getattr(snapshot, "ace_details", ()) or (), start=1):
        slots = []
        for slot_order, slot in enumerate(getattr(box, "slots", ()) or ()):
            slot_index = getattr(slot, "index", None)
            if slot_index is None:
                slot_index = slot_order
            box_id = getattr(box, "box_id", None)
            palette = cache.get((box_id, 0, slot_index)) if box_id is not None else None
            if palette is None:
                palette = cache.get((None, box_order, slot_index))
            if palette is not None:
                slot = replace(slot, color_group=palette)
                changed = True
            slots.append(slot)
        details.append(replace(box, slots=tuple(slots)))
    return replace(snapshot, ace_details=tuple(details)) if changed else snapshot


def _redact(message: Any, *secrets: str | None) -> str:
    if _redact_message is not None:
        return _redact_message(message, *secrets)
    result = str(message) or "Unknown error"
    for secret in secrets:
        if secret:
            result = result.replace(secret, "<redacted>")
    return result[:240]


def _classify_adapter_error(error: BaseException, *, cloud: bool = False) -> KobraError:
    """Include aiohttp's transport exceptions in the network category."""
    if isinstance(error, aiohttp.ClientError):
        return NetworkError(str(error))
    return classify_error(error, cloud=cloud)


def _safe_adapter_error(error: BaseException, *secrets: str | None, cloud: bool = False) -> KobraError:
    """Return a categorized error whose text is safe for diagnostics."""
    classified = _classify_adapter_error(error, cloud=cloud)
    message = _redact(classified, *secrets)
    if message == str(classified):
        return classified
    return type(classified)(message)


@dataclass
class ReconnectBackoff:
    """Bounded exponential reconnect delay with a small random jitter."""

    base: float = 5.0
    maximum: float = 60.0
    attempts: int = 0

    def reset(self) -> None:
        self.attempts = 0

    def next_delay(self) -> float:
        delay = min(self.maximum, self.base * (2**self.attempts))
        self.attempts = min(self.attempts + 1, 8)
        return delay + random.uniform(0, min(1.0, delay * 0.1))


class Monitor:
    """Poll Anycubic LAN telemetry and publish normalized snapshots."""

    def __init__(
        self,
        ip: str,
        poll: int,
        publish: Callable[[Any], None],
        stop_event: threading.Event,
        metrics: RuntimeMetrics | None = None,
        *,
        start_camera: bool = False,
        camera_ready: threading.Event | None = None,
    ):
        self.ip = ip
        self.poll = poll
        self.publish = publish
        self.stop_event = stop_event
        self.metrics = metrics
        self.start_camera = start_camera
        self.camera_ready = camera_ready
        self.last_error: KobraError | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: Any | None = None

    async def _start_camera_capture(self, client: Any) -> None:
        """Ask the printer to start its LAN stream before opening the FLV URL."""
        try:
            await client.send_command(_VideoCommandKind.VIDEO, "startCapture", {})
        except Exception:
            if self.metrics is not None:
                self.metrics.record_error("camera start command failed")
                self.metrics.record_camera_error()
            LOGGER.warning("Could not start the printer camera capture")
        finally:
            if self.camera_ready is not None:
                self.camera_ready.set()

    def command(
        self,
        action: str,
        *,
        box_id: int | None = None,
        slot_index: int | None = None,
        target_temp: int | None = None,
        speed_mode: int | None = None,
    ) -> concurrent.futures.Future[str]:
        """Schedule a supported LAN control on the monitor's existing MQTT connection."""
        loop, client = self._loop, self._client
        if loop is None or client is None or not client.is_connected:
            future: concurrent.futures.Future[str] = concurrent.futures.Future()
            future.set_exception(RuntimeError("Printer is not connected in LAN mode"))
            return future

        async def send() -> str:
            if action in {"pause", "resume", "stop"}:
                return await getattr(client, action)()
            if action == "ace_finish":
                if box_id is None or slot_index is None:
                    raise ValueError("ACE box and loaded slot are required")
                from anycubic_lan import ReportKind

                return await client.send_command(
                    ReportKind.MULTI_COLOR_BOX,
                    "feedFilament",
                    {"multi_color_box": [{"id": box_id, "feed_status": {"slot_index": slot_index, "type": 3}}]},
                )
            if action in {"set_nozzle_temp", "set_bed_temp"}:
                if target_temp is None:
                    raise ValueError("A target temperature is required")
                if action == "set_nozzle_temp":
                    if not 0 <= target_temp <= 300:
                        raise ValueError("Nozzle target must be between 0 and 300 °C")
                    kind = 0
                    nozzle, bed = target_temp, 0
                else:
                    if not 0 <= target_temp <= 110:
                        raise ValueError("Bed target must be between 0 and 110 °C")
                    kind = 1
                    nozzle, bed = 0, target_temp
                from anycubic_lan import ReportKind

                return await client.send_command(
                    ReportKind.TEMPERATURE,
                    "set",
                    {"type": kind, "target_nozzle_temp": nozzle, "target_hotbed_temp": bed},
                )
            if action == "set_speed_mode":
                if speed_mode not in {1, 2, 3}:
                    raise ValueError("Speed mode must be 1 (silent), 2 (standard), or 3 (sport)")
                job = getattr(getattr(client, "state", None), "job", None)
                task_id = getattr(job, "task_id", None)
                if task_id is None:
                    raise RuntimeError("No active print job")
                from anycubic_lan import ReportKind

                return await client.send_command(
                    ReportKind.PRINT,
                    "update",
                    {"taskid": str(task_id), "settings": {"print_speed_mode": speed_mode}},
                )
            if action == "light_on":
                return await client.light_on()
            if action == "light_off":
                return await client.light_off()
            raise ValueError(f"Unsupported printer action: {action}")

        return asyncio.run_coroutine_threadsafe(send(), loop)

    def request_camera_start(self) -> bool:
        """Request the normal LAN camera activation on the monitor's loop."""
        loop = self._loop
        client = self._client
        if loop is None or client is None or self.stop_event.is_set():
            return False
        try:
            asyncio.run_coroutine_threadsafe(self._start_camera_capture(client), loop)
        except RuntimeError:
            return False
        return True

    async def _wait(self, seconds: float) -> None:
        # Do not use asyncio.to_thread here: asyncio.run() waits for its
        # default executor during shutdown, which can keep a worker alive
        # after the event has already been set. Short async sleeps provide the
        # same cancellation semantics without an executor thread leak.
        deadline = asyncio.get_running_loop().time() + max(0.0, seconds)
        while not self.stop_event.is_set():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.25, remaining))

    async def _acepro_path(self, session: aiohttp.ClientSession | None = None) -> FilamentPath:
        """Poll ACEPRO's read-only Moonraker status endpoint, if installed."""
        if session is None:
            timeout = aiohttp.ClientTimeout(total=3)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as temporary_session:
                    return await self._read_acepro_path(temporary_session)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                return FilamentPath()
        try:
            return await self._read_acepro_path(session)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return FilamentPath()

    async def _read_acepro_path(self, session: aiohttp.ClientSession) -> FilamentPath:
        async with session.get(f"http://{self.ip}:7125/server/ace/status") as response:
            if response.status != 200:
                return FilamentPath()
            return parse_acepro_status(await response.json(content_type=None))

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        backoff = ReconnectBackoff()
        while not self.stop_event.is_set():
            client = None
            acepro_session: aiohttp.ClientSession | None = None
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    info = await handshake(session, self.ip)
                events: deque[TelemetryEvent] = deque(maxlen=40)
                latest_event: list[TelemetryEvent | None] = [None]
                latest_path: list[FilamentPath] = [FilamentPath()]
                latest_speed_percent: list[tuple[str, float] | None] = [None]
                ace_palette_cache: dict[tuple[int | None, int, int], tuple[tuple[int, int, int], ...]] = {}
                ace_feed_activity: dict[int, tuple[str, int, float]] = {}
                report_received_at: dict[str, float] = {}
                report_schema = _ReportSchemaTracker()
                observation_lock = threading.RLock()

                def with_report_observations(snapshot: Any) -> Any:
                    with observation_lock:
                        current_time = time.monotonic()
                        details = []
                        for box in getattr(snapshot, "ace_details", ()) or ():
                            activity = ace_feed_activity.get(getattr(box, "box_id", None))
                            if activity is not None and current_time - activity[2] > 10.0:
                                ace_feed_activity.pop(getattr(box, "box_id", None), None)
                                activity = None
                            details.append(
                                replace(
                                    box,
                                    feed_phase=activity[0] if activity is not None else "",
                                    feed_slot=activity[1] if activity is not None else None,
                                    feed_activity_received_at=activity[2] if activity is not None else 0.0,
                                )
                            )
                        return replace(
                            snapshot,
                            ace_details=tuple(details),
                            report_received_at=tuple(report_received_at.items()),
                            report_fields=report_schema.snapshot(),
                        )

                def report_context() -> tuple[
                    TelemetryEvent | None,
                    tuple[TelemetryEvent, ...],
                    dict[tuple[int | None, int, int], tuple[tuple[int, int, int], ...]],
                ]:
                    with observation_lock:
                        return latest_event[0], tuple(events), dict(ace_palette_cache)

                def report_listener(report: Any) -> None:
                    received_at = time.monotonic()
                    event = replace(report_event(report), received_at=received_at)
                    feed_updates = _ace_feed_status_updates(report)
                    with observation_lock:
                        for box_id, activity in feed_updates.items():
                            if activity is None:
                                ace_feed_activity.pop(box_id, None)
                            else:
                                phase, slot = activity
                                ace_feed_activity[box_id] = (phase, slot, received_at)
                        if event.kind == "print" and event.action == "start":
                            latest_speed_percent[0] = None
                        if event.reported_speed_percent is not None:
                            task_key = event.job_task_id
                            if not task_key and event.action == "update":
                                current_job = _pick(getattr(client, "state", None), "job", "print")
                                current_id = _pick(current_job, "task_id", "job_id")
                                task_key = _task_id_key(current_id) or ""
                            if task_key:
                                latest_speed_percent[0] = (task_key, event.reported_speed_percent)
                        _remember_ace_color_groups(ace_palette_cache, report)
                        if event.kind:
                            report_kind = event.kind[:48]
                            if not report_kind.isascii() or not all(
                                char.isalnum() or char in "_-" for char in report_kind
                            ):
                                report_kind = "unknown"
                            if report_kind not in report_received_at and len(report_received_at) >= 24:
                                report_kind = "unknown"
                            report_received_at[report_kind] = time.monotonic()
                        report_schema.observe(event)
                        if event.meaningful:
                            events.append(event)
                            latest_event[0] = event

                def normalized_lan_snapshot(
                    state: Any,
                    event: TelemetryEvent | None,
                    event_history: tuple[TelemetryEvent, ...],
                    palette_cache: dict[tuple[int | None, int, int], tuple[tuple[int, int, int], ...]],
                ) -> Any:
                    snapshot = _apply_ace_color_groups(_lan_snapshot(state, event, event_history), palette_cache)
                    job = _pick(state, "job", "print")
                    task_key = _task_id_key(_pick(job, "task_id", "job_id")) if job is not None else None
                    job_finished = bool(_pick(job, "is_finished", default=False)) if job is not None else True
                    with observation_lock:
                        if job_finished:
                            latest_speed_percent[0] = None
                        elif latest_speed_percent[0] is not None and task_key is not None:
                            cached_task, _ = latest_speed_percent[0]
                            if cached_task != task_key:
                                latest_speed_percent[0] = None
                        cached_speed = latest_speed_percent[0]
                    if snapshot.speed_percent == "—" and cached_speed is not None and cached_speed[0] == task_key:
                        snapshot = replace(snapshot, speed_percent=f"{cached_speed[1]:g}%")
                    snapshot = with_report_observations(snapshot)
                    return replace(snapshot, filament_path=latest_path[0])

                if AnycubicLanClient is _ORIGINAL_LAN_CLIENT:
                    client = _ObservedLanClient(info, report_listener=report_listener)
                else:
                    # Test doubles and downstream integrations can continue
                    # replacing the public client class without implementing
                    # the optional raw-report hook.
                    client = AnycubicLanClient(info)

                def state_listener(state: Any) -> None:
                    if _lan_snapshot is None:
                        raise RuntimeError("LAN snapshot normalizer is not configured")
                    event, event_history, palette_cache = report_context()
                    snapshot = normalized_lan_snapshot(state, event, event_history, palette_cache)
                    # Keep protocol state words visible in DEBUG logs while
                    # the normalized UI remains fully localized. This makes
                    # firmware-specific phases discoverable without logging
                    # filenames, tokens or the complete payload.
                    LOGGER.debug(
                        "LAN states: printer=%r job=%r print_status=%r ace_drying=%r ace_feed=%r",
                        _pick(state, "printer_state"),
                        _pick(state, "job.state"),
                        _pick(state, "job.print_status_raw", "job.print_status"),
                        tuple(_pick(box, "drying.status") for box in (_pick(state, "ace_boxes", default=()) or ())),
                        tuple(_pick(box, "feed_status") for box in (_pick(state, "ace_boxes", default=()) or ())),
                    )
                    if event is not None:
                        LOGGER.debug(
                            "LAN event: kind=%r action=%r state=%r code=%r",
                            event.kind,
                            event.action,
                            event.state,
                            event.code,
                        )
                    self.publish(snapshot)

                client.add_state_listener(state_listener)

                def connection_listener(up: bool) -> None:
                    self.publish(_snapshot(connected=up, status="Онлайн" if up else "Связь потеряна"))
                    if up and self.start_camera:
                        asyncio.create_task(self._start_camera_capture(client))

                client.add_connection_listener(connection_listener)
                await client.connect()
                self._client = client
                backoff.reset()
                self.last_error = None
                acepro_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3))
                if self.start_camera:
                    await self._start_camera_capture(client)
                while not self.stop_event.is_set():
                    await client.query_all()
                    latest_path[0] = await self._acepro_path(acepro_session)
                    state = getattr(client, "state", None)
                    if state is not None and _lan_snapshot is not None:
                        event, event_history, palette_cache = report_context()
                        self.publish(normalized_lan_snapshot(state, event, event_history, palette_cache))
                    await self._wait(self.poll)
            except Exception as exc:  # connection failures must not kill the OSD
                if self.stop_event.is_set():
                    break
                error = _safe_adapter_error(exc)
                self.last_error = error
                message = str(error)
                if self.metrics is not None:
                    self.metrics.record_error(message)
                    self.metrics.record_reconnect()
                LOGGER.warning("Printer connection failed: %s", message)
                self.publish(_snapshot(status="Нет связи", error=message[:90]))
                await self._wait(backoff.next_delay())
            finally:
                if self._client is client:
                    self._client = None
                if acepro_session is not None:
                    await acepro_session.close()
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        LOGGER.debug("LAN client disconnect failed", exc_info=True)
        self._loop = None


class CloudMonitor:
    """Poll Anycubic Cloud and publish the same snapshots as the LAN monitor."""

    def __init__(
        self,
        token: str,
        auth_mode: str,
        region: str,
        printer_id: int | None,
        printer_name: str | None,
        poll: int,
        publish: Callable[[Any], None],
        stop_event: threading.Event,
        metrics: RuntimeMetrics | None = None,
    ):
        self.token = token.strip()
        self.auth_mode = auth_mode
        self.region = region
        self.printer_id = printer_id
        self.printer_name = printer_name.strip().lower() if printer_name else None
        self.poll = poll
        self.publish = publish
        self.stop_event = stop_event
        self.metrics = metrics
        self.last_error: KobraError | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._api: Any | None = None
        self._printer: Any | None = None
        self._latest_snapshot: Any | None = None
        self._last_status_received_at = 0.0

    @property
    def controls_available(self) -> bool:
        """Whether a recent Cloud snapshot and a live session can accept commands."""
        return bool(
            self._api is not None
            and self._printer is not None
            and self._loop is not None
            and self._loop.is_running()
            and not self.stop_event.is_set()
            and self._latest_snapshot is not None
            and time.monotonic() - self._last_status_received_at <= max(15.0, float(self.poll) * 2)
        )

    def command(
        self,
        action: str,
        *,
        box_id: int | None = None,
        slot_index: int | None = None,
        target_temp: int | None = None,
        speed_mode: int | None = None,
    ) -> concurrent.futures.Future[str]:
        """Schedule an explicit Cloud control on the monitor's existing session."""
        loop = self._loop
        if not self.controls_available or loop is None:
            future: concurrent.futures.Future[str] = concurrent.futures.Future()
            future.set_exception(RuntimeError("Cloud status is disconnected or stale"))
            return future
        return asyncio.run_coroutine_threadsafe(
            self._send_command(
                action,
                box_id=box_id,
                slot_index=slot_index,
                target_temp=target_temp,
                speed_mode=speed_mode,
            ),
            loop,
        )

    def supports_speed_mode(self, speed_mode: int) -> bool:
        """Return true only when the selected Cloud project advertises this mode."""
        if not self.controls_available:
            return False
        project = _pick(self._printer, "latest_project")
        modes = _pick(project, "available_print_speed_modes")
        if not isinstance(modes, (tuple, list)):
            return False
        return any(_int_or_none(_pick(mode, "mode", default=mode)) == speed_mode for mode in modes)

    def request_camera_credentials(
        self,
        stop_event: threading.Event,
        *,
        timeout: float = 60.0,
    ) -> Any | None:
        """Open the Cloud camera on the monitor's existing authenticated session.

        The user opted into camera preview before this method is called. Keeping
        the order on the monitor loop avoids a second Cloud login and its
        session displacement/rate-limit side effects.
        """
        deadline = time.monotonic() + max(0.1, timeout)
        while not stop_event.is_set() and not self.stop_event.is_set():
            loop = self._loop
            if loop is not None and loop.is_running() and self.controls_available:
                future = asyncio.run_coroutine_threadsafe(self._open_camera_credentials(), loop)
                while not stop_event.is_set() and not self.stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        future.cancel()
                        raise TimeoutError("Cloud camera credentials request timed out")
                    try:
                        return future.result(timeout=min(0.2, remaining))
                    except concurrent.futures.TimeoutError:
                        continue
                future.cancel()
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Cloud monitor did not become ready for the camera")
            stop_event.wait(min(0.2, remaining))
        return None

    async def _open_camera_credentials(self) -> Any | None:
        """Issue one explicitly requested camera-open order on the Cloud loop."""
        if not self.controls_available:
            raise RuntimeError("Cloud status is disconnected or stale")
        api, printer = self._api, self._printer
        if api is None or printer is None:
            return None
        return await api.send_anycubic_camera_open_order(printer)

    async def _send_command(
        self,
        action: str,
        *,
        box_id: int | None,
        slot_index: int | None,
        target_temp: int | None,
        speed_mode: int | None,
    ) -> str:
        if not self.controls_available:
            raise RuntimeError("Cloud status is disconnected or stale")
        api, printer = self._api, self._printer
        project = _pick(printer, "latest_project")
        in_progress = bool(_pick(project, "print_in_progress", default=False))
        paused = bool(_pick(project, "print_is_paused", default=False))
        try:
            if action == "pause":
                if not in_progress or paused:
                    raise RuntimeError("Cloud printer is not actively printing")
                result = await api.pause_print(printer, project=project)
            elif action == "resume":
                if not in_progress or not paused:
                    raise RuntimeError("Cloud printer is not paused")
                result = await api.resume_print(printer, project=project)
            elif action == "stop":
                if not in_progress:
                    raise RuntimeError("Cloud printer has no active print to stop")
                result = await api.cancel_print(printer, project=project)
            elif action in {"light_on", "light_off"}:
                result = await printer.set_light(action == "light_on")
            elif action in {"set_nozzle_temp", "set_bed_temp"}:
                if target_temp is None:
                    raise ValueError("A target temperature is required")
                limit = 300 if action == "set_nozzle_temp" else 110
                if not 0 <= target_temp <= limit:
                    raise ValueError(f"Temperature must be between 0 and {limit} °C")
                result = await printer.set_target_temperature(
                    target_nozzle_temp=target_temp if action == "set_nozzle_temp" else None,
                    target_hotbed_temp=target_temp if action == "set_bed_temp" else None,
                )
            elif action == "set_speed_mode":
                if speed_mode not in {1, 2, 3}:
                    raise ValueError("Speed mode must be 1 (silent), 2 (standard), or 3 (sport)")
                if not in_progress:
                    raise RuntimeError("Cloud printer has no active print")
                if not self.supports_speed_mode(speed_mode):
                    raise RuntimeError("Cloud project does not report support for this speed mode")
                result = await printer.change_print_setting_speed_mode(speed_mode)
            elif action == "ace_finish":
                if box_id is None or slot_index is None:
                    raise ValueError("ACE box and loaded slot are required")
                boxes = _pick(self._latest_snapshot, "ace_details", default=()) or ()
                matching_box = next(
                    (box for box in boxes if _int_or_none(_pick(box, "box_id")) == box_id),
                    None,
                )
                if matching_box is None or _int_or_none(_pick(matching_box, "loaded_slot")) != slot_index:
                    raise RuntimeError("Requested ACE slot is not the currently loaded slot")
                result = await printer.multi_color_box_feed_filament(
                    slot_index=slot_index,
                    box_id=box_id,
                    finish=True,
                )
            else:
                raise ValueError(f"Unsupported Cloud action: {action}")
        except Exception as exc:
            error = _safe_adapter_error(exc, self.token, cloud=True)
            raise RuntimeError(str(error)) from None
        return str(result or "Cloud command accepted")

    async def _wait(self, seconds: float) -> None:
        deadline = asyncio.get_running_loop().time() + max(0.0, seconds)
        while not self.stop_event.is_set():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.25, remaining))

    def _select_printer(self, printers: Any) -> Any:
        candidates = [
            printer
            for printer in list(printers or ())
            if printer is not None and not _pick(printer, "initialisation_error", default=False)
        ]
        if self.printer_id is not None:
            candidates = [printer for printer in candidates if str(_pick(printer, "id")) == str(self.printer_id)]
        elif self.printer_name:
            candidates = [
                printer
                for printer in candidates
                if str(_pick(printer, "name", default="") or "").strip().lower() == self.printer_name
            ]
        if not candidates:
            selector = self.printer_id if self.printer_id is not None else self.printer_name or "первый принтер"
            raise PayloadError(f"Облачный принтер не найден: {selector}")
        return candidates[0]

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            from anycubic_cloud_api import AnycubicAuthMode, AnycubicMQTTAPI
        except ImportError as exc:
            error = DependencyError("Установите Cloud extra: pip install 'kobra-s1-osd[cloud]'")
            self.last_error = error
            self.publish(_snapshot(status="Нет связи", error=str(error)))
            LOGGER.error("Cloud mode dependency is unavailable: %s", exc)
            if self.metrics is not None:
                self.metrics.record_error(error)
            return

        auth_modes = {
            "web": AnycubicAuthMode.WEB,
            "slicer": AnycubicAuthMode.SLICER,
            "android": AnycubicAuthMode.ANDROID,
        }
        auth_mode = auth_modes[self.auth_mode]
        backoff = ReconnectBackoff()
        while not self.stop_event.is_set():
            self._api = None
            self._printer = None
            self._latest_snapshot = None
            self._last_status_received_at = 0.0
            try:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    loop = asyncio.get_running_loop()
                    mqtt_updates = asyncio.Event()
                    mqtt_subscribed = asyncio.Event()

                    def signal(event: asyncio.Event) -> None:
                        try:
                            loop.call_soon_threadsafe(event.set)
                        except RuntimeError:
                            LOGGER.debug("Cloud MQTT callback arrived after monitor shutdown")

                    api = AnycubicMQTTAPI(
                        session=session,
                        cookie_jar=aiohttp.CookieJar(),
                        auth_token=self.token,
                        auth_mode=auth_mode,
                        region=self.region,
                        mqtt_callback_printer_update=lambda: signal(mqtt_updates),
                        mqtt_callback_subscribed=lambda: signal(mqtt_subscribed),
                    )
                    if not await api.check_api_tokens():
                        raise AuthenticationError("Облачный токен недействителен или истёк")
                    printer = self._select_printer(await api.list_my_printers(ignore_init_errors=True))
                    self._api = api
                    self._printer = printer
                    backoff.reset()
                    self.last_error = None
                    if _cloud_snapshot is None:
                        raise RuntimeError("Cloud snapshot normalizer is not configured")

                    def publish_current_printer() -> None:
                        snapshot = replace(
                            _cloud_snapshot(printer),
                            report_received_at=(("cloud", time.monotonic()),),
                        )
                        raw_boxes = _pick(printer, "multi_color_box", default=()) or ()
                        raw_box_count = (
                            len(raw_boxes)
                            if isinstance(raw_boxes, (list, tuple))
                            else int(isinstance(raw_boxes, Mapping))
                        )
                        firmware = _pick(printer, "multi_color_box_fw_version", default=()) or ()
                        firmware_count = len(firmware) if isinstance(firmware, (list, tuple)) else 0
                        LOGGER.debug(
                            "Cloud ACE state: SDK units=%d, firmware entries=%d, snapshot units=%d",
                            raw_box_count,
                            firmware_count,
                            len(snapshot.ace_details or ()),
                        )
                        self._latest_snapshot = snapshot
                        self._last_status_received_at = time.monotonic()
                        self.publish(snapshot)

                    mqtt_supported = bool(getattr(getattr(api, "anycubic_auth", None), "supports_mqtt_login", False))
                    mqtt_task: asyncio.Task[None] | None = None
                    mqtt_retry_at = 0.0
                    ace_info_requested = False
                    refresh_due = loop.time()
                    try:
                        await printer.update_info_from_api(with_project=True)
                        publish_current_printer()
                        while not self.stop_event.is_set():
                            now = loop.time()
                            if mqtt_supported and mqtt_task is None and now >= mqtt_retry_at:
                                try:
                                    api.mqtt_add_subscribed_printer(printer)
                                    mqtt_task = asyncio.create_task(asyncio.to_thread(api.connect_mqtt))
                                except Exception as mqtt_exc:
                                    mqtt_error = _safe_adapter_error(mqtt_exc, self.token, cloud=True)
                                    LOGGER.info(
                                        "Cloud MQTT setup failed; polling fallback remains active: %s", mqtt_error
                                    )
                                    mqtt_retry_at = now + max(15.0, float(self.poll))
                                    if self.metrics is not None:
                                        self.metrics.record_error(mqtt_error)
                            if mqtt_task is not None and mqtt_task.done():
                                try:
                                    mqtt_task.result()
                                except Exception as mqtt_exc:
                                    mqtt_error = _safe_adapter_error(mqtt_exc, self.token, cloud=True)
                                    LOGGER.info("Cloud MQTT stopped; polling fallback remains active: %s", mqtt_error)
                                    if self.metrics is not None:
                                        self.metrics.record_error(mqtt_error)
                                mqtt_task = None
                                mqtt_subscribed.clear()
                                mqtt_retry_at = now + max(15.0, float(self.poll))

                            realtime = mqtt_task is not None and mqtt_subscribed.is_set()
                            if realtime and not ace_info_requested:
                                raw_boxes = _pick(printer, "multi_color_box", default=()) or ()
                                box_count = (
                                    len(raw_boxes)
                                    if isinstance(raw_boxes, (list, tuple))
                                    else int(isinstance(raw_boxes, Mapping))
                                )
                                firmware = _pick(printer, "multi_color_box_fw_version", default=()) or ()
                                firmware_count = len(firmware) if isinstance(firmware, (list, tuple)) else 0
                                if firmware_count > box_count:
                                    ace_info_requested = True
                                    try:
                                        await printer.multi_color_box_get_info()
                                        LOGGER.info(
                                            "Requested read-only ACE slot details over Cloud MQTT "
                                            "(SDK units=%d, firmware entries=%d)",
                                            box_count,
                                            firmware_count,
                                        )
                                    except Exception as ace_exc:
                                        ace_error = _safe_adapter_error(ace_exc, self.token, cloud=True)
                                        LOGGER.info("Cloud ACE detail request failed: %s", ace_error)
                                        if self.metrics is not None:
                                            self.metrics.record_error(ace_error)
                            if not realtime or now >= refresh_due:
                                await printer.update_info_from_api(with_project=True)
                                publish_current_printer()
                                refresh_due = now + max(float(self.poll), 60.0 if realtime else float(self.poll))

                            wait_for = (
                                min(float(self.poll), max(0.0, refresh_due - loop.time()))
                                if realtime
                                else float(self.poll)
                            )
                            try:
                                await asyncio.wait_for(mqtt_updates.wait(), timeout=wait_for)
                            except TimeoutError:
                                continue
                            mqtt_updates.clear()
                            publish_current_printer()
                    finally:
                        if mqtt_task is not None and not mqtt_task.done():
                            try:
                                await asyncio.to_thread(api.disconnect_mqtt)
                                await asyncio.wait_for(mqtt_task, timeout=3.0)
                            except (Exception, TimeoutError):
                                LOGGER.debug("Cloud MQTT shutdown did not finish cleanly", exc_info=True)
                    self._api = None
                    self._printer = None
                    self._latest_snapshot = None
                    self._last_status_received_at = 0.0
            except Exception as exc:  # cloud failures must not kill the OSD
                if self.stop_event.is_set():
                    self._api = None
                    self._printer = None
                    self._latest_snapshot = None
                    break
                self._api = None
                self._printer = None
                self._latest_snapshot = None
                self._last_status_received_at = 0.0
                error = _safe_adapter_error(exc, self.token, cloud=True)
                self.last_error = error
                message = str(error)
                if self.metrics is not None:
                    self.metrics.record_error(message)
                    self.metrics.record_reconnect()
                LOGGER.warning("Cloud connection failed: %s", message)
                self.publish(_snapshot(status="Нет связи", error=message[:90]))
                await self._wait(backoff.next_delay())
