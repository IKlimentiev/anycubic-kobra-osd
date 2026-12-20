"""Owner-private snapshot IPC with a narrowly scoped camera request."""

from __future__ import annotations

import asyncio
from dataclasses import fields, is_dataclass
import errno
import json
import logging
import os
from pathlib import Path
import queue
import select
import socket
import threading
from typing import Any, Callable

from acepro import FilamentPath
from domain_models import (
    AceBoxDetail,
    AceSlotDetail,
    AceStatus,
    DeviceError,
    ReportFieldObservation,
    Snapshot,
    TelemetryEvent,
)

LOGGER = logging.getLogger(__name__)
IPC_VERSION = 1
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_CLIENTS = 8


def collector_socket_path(profile_id: str) -> Path:
    """Return a short socket path under this user's runtime directory."""
    import hashlib

    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        root = Path(runtime) / "kobra-osd"
    else:
        root = Path("/tmp") / f"kobra-osd-{getattr(os, 'getuid', lambda: 0)()}"
    digest = hashlib.sha256(str(profile_id).encode("utf-8")).hexdigest()[:16]
    path = root / f"collector-{digest}.sock"
    if len(os.fsencode(path)) >= 104 and runtime:
        path = Path(runtime) / f"kobra-{digest}.sock"
    return path


def _wire(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if is_dataclass(value):
        return {field.name: _wire(getattr(value, field.name), depth=depth + 1) for field in fields(value)}
    if isinstance(value, (tuple, list)):
        return [_wire(item, depth=depth + 1) for item in value[:2048]]
    if isinstance(value, dict):
        return {
            str(key)[:180]: _wire(item, depth=depth + 1)
            for key, item in list(value.items())[:2048]
            if isinstance(key, (str, int))
        }
    return None


def encode_snapshot(snapshot: Snapshot) -> bytes:
    """Encode a normalized snapshot as a bounded versioned JSON line."""
    message = {"version": IPC_VERSION, "type": "snapshot", "snapshot": _wire(snapshot)}
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise ValueError("collector snapshot exceeds the local IPC limit")
    return encoded + b"\n"


def encode_camera_start_request() -> bytes:
    """Encode the sole camera activation request accepted from a local GUI."""
    return b'{"version":1,"type":"request","action":"camera_start"}\n'


def _encode_camera_start_ack(accepted: bool) -> bytes:
    return (
        json.dumps(
            {"version": IPC_VERSION, "type": "control_ack", "action": "camera_start", "accepted": accepted},
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )


def _tuple(value: Any) -> tuple[Any, ...]:
    return tuple(value) if isinstance(value, list) else ()


def _optional_tuple(value: Any) -> tuple[Any, ...] | None:
    return tuple(value) if isinstance(value, list) else None


def decode_snapshot_message(raw: bytes) -> Snapshot:
    """Decode the explicit shared domain records from one IPC message."""
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ValueError("collector snapshot exceeds the local IPC limit")
    try:
        message = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("collector sent invalid JSON") from exc
    if not isinstance(message, dict) or message.get("version") != IPC_VERSION or message.get("type") != "snapshot":
        raise ValueError("unsupported collector IPC message")
    values = message.get("snapshot")
    if not isinstance(values, dict):
        raise ValueError("collector snapshot is not an object")
    known = {field.name for field in fields(Snapshot)}
    values = {key: value for key, value in values.items() if key in known}

    for key in (
        "lights",
        "peripherals",
        "capabilities",
        "capability_flags",
        "channel_loaded_slots",
        "ace_temperatures",
        "external_filament_details",
    ):
        values[key] = _tuple(values.get(key))
    values["report_received_at"] = tuple(
        tuple(item) for item in values.get("report_received_at", ()) if isinstance(item, list)
    )
    values["ace_boxes"] = tuple(
        (
            str(item[0]),
            str(item[1]),
            tuple(tuple(color) if isinstance(color, list) else None for color in item[2]),
            item[3],
        )
        for item in values.get("ace_boxes", ())
        if isinstance(item, list) and len(item) == 4 and isinstance(item[2], list)
    )
    values["ace_statuses"] = tuple(
        AceStatus(**{key: value for key, value in item.items() if key in AceStatus.__dataclass_fields__})
        for item in values.get("ace_statuses", ())
        if isinstance(item, dict)
    )
    ace_details = []
    for item in values.get("ace_details", ()):
        if not isinstance(item, dict):
            continue
        drying = item.get("drying")
        slots = []
        for slot in item.get("slots", ()):
            if not isinstance(slot, dict):
                continue
            slot_values = {key: value for key, value in slot.items() if key in AceSlotDetail.__dataclass_fields__}
            if isinstance(slot_values.get("color"), list):
                slot_values["color"] = tuple(slot_values["color"])
            slot_values["color_group"] = tuple(tuple(color) for color in slot_values.get("color_group", ()))
            slots.append(AceSlotDetail(**slot_values))
        detail_values = {key: value for key, value in item.items() if key in AceBoxDetail.__dataclass_fields__}
        detail_values["slots"] = tuple(slots)
        if isinstance(drying, dict):
            detail_values["drying"] = AceStatus(
                **{key: value for key, value in drying.items() if key in AceStatus.__dataclass_fields__}
            )
        ace_details.append(AceBoxDetail(**detail_values))
    values["ace_details"] = tuple(ace_details)
    for key in ("filament_color",):
        if isinstance(values.get(key), list):
            values[key] = tuple(values[key])
    if isinstance(values.get("filament_path"), dict):
        path_values = values["filament_path"]
        values["filament_path"] = FilamentPath(
            **{key: value for key, value in path_values.items() if key in FilamentPath.__dataclass_fields__}
        )
    if isinstance(values.get("last_event"), dict):
        values["last_event"] = _decode_event(values["last_event"])
    values["event_history"] = tuple(
        _decode_event(item) for item in values.get("event_history", ()) if isinstance(item, dict)
    )
    values["device_errors"] = tuple(
        DeviceError(**{key: value for key, value in item.items() if key in DeviceError.__dataclass_fields__})
        for item in values.get("device_errors", ())
        if isinstance(item, dict)
    )
    values["report_fields"] = tuple(
        ReportFieldObservation(
            **{key: value for key, value in item.items() if key in ReportFieldObservation.__dataclass_fields__}
        )
        for item in values.get("report_fields", ())
        if isinstance(item, dict)
    )
    return Snapshot(**values)


def _decode_event(value: dict[str, Any]) -> TelemetryEvent:
    event = {key: item for key, item in value.items() if key in TelemetryEvent.__dataclass_fields__}
    event["payload_keys"] = _tuple(event.get("payload_keys"))
    event["payload_schema"] = tuple(
        tuple(item) for item in event.get("payload_schema", ()) if isinstance(item, list) and len(item) == 2
    )
    return TelemetryEvent(**event)


class CollectorSnapshotServer:
    """Broadcast latest snapshots over a private Unix-domain socket."""

    def __init__(self, path: Path, request_handler: Callable[[str], bool] | None = None):
        self.path = path
        self.request_handler = request_handler
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._clients: dict[socket.socket, queue.Queue[bytes]] = {}
        self._latest: bytes | None = None

    def start(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        if self.path.exists():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.25)
                probe.connect(str(self.path))
            except OSError as exc:
                if exc.errno not in {errno.ECONNREFUSED, errno.ENOENT}:
                    raise
                self.path.unlink(missing_ok=True)
            else:
                raise RuntimeError("collector socket is already active")
            finally:
                probe.close()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        self.path.chmod(0o600)
        listener.listen(MAX_CLIENTS)
        listener.settimeout(0.5)
        self._listener = listener
        self._stopping.clear()
        self._thread = threading.Thread(target=self._accept, name="kobra-collector-ipc", daemon=True)
        self._thread.start()

    def publish(self, snapshot: Snapshot) -> None:
        encoded = encode_snapshot(snapshot)
        with self._lock:
            self._latest = encoded
            clients = tuple(self._clients.values())
        for pending in clients:
            try:
                pending.put_nowait(encoded)
            except queue.Full:
                try:
                    pending.get_nowait()
                except queue.Empty:
                    pass
                try:
                    pending.put_nowait(encoded)
                except queue.Full:
                    pass

    def close(self) -> None:
        self._stopping.set()
        listener = self._listener
        self._listener = None
        if listener is not None:
            listener.close()
        with self._lock:
            clients = tuple(self._clients)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self.path.unlink(missing_ok=True)

    def _accept(self) -> None:
        listener = self._listener
        if listener is None:
            return
        while not self._stopping.is_set():
            try:
                connection, _address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                if len(self._clients) >= MAX_CLIENTS:
                    connection.close()
                    continue
                pending: queue.Queue[bytes] = queue.Queue(maxsize=1)
                if self._latest is not None:
                    pending.put_nowait(self._latest)
                self._clients[connection] = pending
            threading.Thread(
                target=self._serve_client,
                args=(connection, pending),
                name="kobra-collector-client",
                daemon=True,
            ).start()

    def _serve_client(self, connection: socket.socket, pending: queue.Queue[bytes]) -> None:
        request_buffer = bytearray()
        try:
            connection.settimeout(None)
            while not self._stopping.is_set():
                try:
                    message = pending.get(timeout=0.1)
                except queue.Empty:
                    pass
                else:
                    connection.sendall(message)
                readable, _writable, _exceptional = select.select([connection], [], [], 0.1)
                if not readable:
                    continue
                chunk = connection.recv(4096)
                if not chunk:
                    break
                request_buffer.extend(chunk)
                if len(request_buffer) > 4096:
                    break
                while b"\n" in request_buffer:
                    line, _, remaining = request_buffer.partition(b"\n")
                    request_buffer = bytearray(remaining)
                    if len(line) > 1024:
                        break
                    try:
                        request = json.loads(line)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if (
                        not isinstance(request, dict)
                        or request.get("version") != IPC_VERSION
                        or request.get("type") != "request"
                        or request.get("action") != "camera_start"
                    ):
                        continue
                    accepted = False
                    if self.request_handler is not None:
                        try:
                            accepted = bool(self.request_handler("camera_start"))
                        except Exception:
                            LOGGER.warning("Cannot handle local camera request", exc_info=True)
                    connection.sendall(_encode_camera_start_ack(accepted))
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                self._clients.pop(connection, None)
            try:
                connection.close()
            except OSError:
                pass


class CollectorSnapshotMonitor:
    """Monitor-compatible client for normalized snapshots and camera activation."""

    def __init__(
        self,
        path: Path,
        publish: Callable[[Snapshot], None],
        stop_event: threading.Event,
        *,
        camera_enabled: bool = False,
        camera_ready: threading.Event | None = None,
    ):
        self.path = path
        self.publish = publish
        self.stop_event = stop_event
        self.camera_enabled = camera_enabled
        self.camera_ready = camera_ready
        self.last_error: str | None = None

    async def run(self) -> None:
        while not self.stop_event.is_set():
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(self.path), limit=MAX_MESSAGE_BYTES + 1),
                    timeout=1.0,
                )
                self.last_error = None
                camera_start_requested = False
                while not self.stop_event.is_set():
                    try:
                        line = await asyncio.wait_for(reader.readline(), timeout=0.5)
                    except TimeoutError:
                        continue
                    if not line:
                        break
                    try:
                        message = json.loads(line)
                        if (
                            isinstance(message, dict)
                            and message.get("version") == IPC_VERSION
                            and message.get("type") == "control_ack"
                            and message.get("action") == "camera_start"
                        ):
                            accepted = message.get("accepted") is True
                            if accepted and self.camera_ready is not None:
                                self.camera_ready.set()
                            camera_start_requested = accepted
                            continue
                        snapshot = decode_snapshot_message(line)
                        self.publish(snapshot)
                        if self.camera_enabled and snapshot.connected and not camera_start_requested:
                            writer.write(encode_camera_start_request())
                            await writer.drain()
                            camera_start_requested = True
                    except (ValueError, TypeError, KeyError) as exc:
                        self.last_error = type(exc).__name__
                        LOGGER.warning("Ignoring invalid local collector update (%s)", type(exc).__name__)
            except (OSError, TimeoutError) as exc:
                self.last_error = type(exc).__name__
                await asyncio.sleep(0.5)
            finally:
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except OSError:
                        pass
