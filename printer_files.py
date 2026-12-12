"""Read-only LAN file catalog and local 3MF preview extraction."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from anycubic_lan import AnycubicLanClient, handshake
from anycubic_lan.client import command_topic


MAX_FILE_RECORDS = 10_000
MAX_PREVIEW_BYTES = 8 * 1024 * 1024
THUMBNAIL_LINE = re.compile(rb"^; thumbnail begin \d+x\d+ \d+\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class PrinterFile:
    filename: str
    size_bytes: int | None = None
    timestamp_ms: int | None = None
    plate_number: int | None = None
    is_dir: bool = False


def _nonnegative_int(value: Any) -> int | None:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result >= 0 else None


def parse_file_records(payload: Any) -> tuple[PrinterFile, ...]:
    """Normalize a `file/listLocal` reply while bounding untrusted fields."""
    if not isinstance(payload, dict):
        return ()
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        return ()
    raw_records = data.get("records", ())
    if not isinstance(raw_records, list):
        return ()
    files: list[PrinterFile] = []
    for item in raw_records[:MAX_FILE_RECORDS]:
        if not isinstance(item, dict):
            continue
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            continue
        files.append(
            PrinterFile(
                filename=filename.strip()[:240],
                size_bytes=_nonnegative_int(item.get("size")),
                timestamp_ms=_nonnegative_int(item.get("timestamp")),
                plate_number=_nonnegative_int(item.get("plate_number")),
                is_dir=bool(item.get("is_dir", False)),
            )
        )
    return tuple(files)


async def list_printer_files(ip: str, *, search: str = "", timeout: float = 12.0) -> tuple[PrinterFile, ...]:
    """Query local storage metadata over an established LAN MQTT session.

    Only publishes the documented `file/listLocal` query. It never uploads,
    deletes, starts, pauses, or stops a print.
    """
    if not ip or timeout <= 0:
        raise ValueError("a printer IP and positive timeout are required")
    loop = asyncio.get_running_loop()
    result: asyncio.Future[tuple[PrinterFile, ...]] = loop.create_future()
    client: AnycubicLanClient | None = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            connection = await handshake(session, ip)
        client = AnycubicLanClient(connection)
        original_handler = client._handle_message

        def capture_file_reply(topic: str, raw: bytes) -> None:
            try:
                envelope = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                envelope = None
            if isinstance(envelope, dict) and envelope.get("type") == "file" and envelope.get("action") == "listLocal":
                state = str(envelope.get("state", "")).lower()
                code = _nonnegative_int(envelope.get("code"))
                if state in {"done", "success"} and code in {None, 0, 200}:
                    if not result.done():
                        result.set_result(parse_file_records(envelope))
                elif state in {"failed", "error"} and not result.done():
                    message = str(envelope.get("msg") or f"printer rejected file list ({code})")
                    result.set_exception(RuntimeError(message[:200]))
            original_handler(topic, raw)

        client._handle_message = capture_file_reply  # type: ignore[method-assign]
        await client.connect()
        mqtt_client = client._mqtt
        if mqtt_client is None:
            raise RuntimeError("LAN MQTT client disconnected before file query")
        topic = command_topic(connection.model_id, connection.device_id, "file")
        envelope = {
            "type": "file",
            "action": "listLocal",
            "timestamp": int(time.time() * 1000),
            "msgid": str(uuid.uuid4()),
            "data": {"path": "/", "keyword": search.strip()[:120], "page_num": 1, "page_size": 20},
        }
        published = mqtt_client.publish(topic, json.dumps(envelope, separators=(",", ":")), qos=0)
        if published.rc != 0:
            raise RuntimeError(f"file-list query publish failed ({published.rc})")
        return await asyncio.wait_for(result, timeout=timeout)
    finally:
        if client is not None:
            await client.disconnect()


def _preview_from_gcode(data: bytes) -> bytes | None:
    lines = data.splitlines()
    encoded: list[bytes] = []
    in_thumbnail = False
    for line in lines:
        if THUMBNAIL_LINE.match(line.strip()):
            in_thumbnail = True
            encoded.clear()
            continue
        if in_thumbnail and line.strip().lower() == b"; thumbnail end":
            try:
                decoded = base64.b64decode(b"".join(encoded), validate=True)
            except (binascii.Error, ValueError):
                return None
            return decoded if decoded.startswith(b"\x89PNG\r\n\x1a\n") and len(decoded) <= MAX_PREVIEW_BYTES else None
        if in_thumbnail:
            clean = line.strip()
            if not clean.startswith(b";"):
                return None
            encoded.append(clean[1:].strip())
            if sum(map(len, encoded)) > MAX_PREVIEW_BYTES * 2:
                return None
    return None


def extract_3mf_preview(source: Path, destination: Path) -> bool:
    """Extract a bounded PNG thumbnail from a local sliced 3MF archive."""
    preferred = (
        "Metadata/plate_1.png",
        "Metadata/thumbnail.png",
        "Metadata/model.png",
        "Metadata/plate_1.gcode",
    )
    try:
        with zipfile.ZipFile(source) as archive:
            names = archive.namelist()
            candidates = [name for name in preferred if name in names]
            candidates.extend(name for name in names if name.lower().endswith(".gcode") and name not in candidates)
            for name in candidates[:64]:
                info = archive.getinfo(name)
                if info.file_size > MAX_PREVIEW_BYTES * 2:
                    continue
                data = archive.read(name)
                if name.lower().endswith(".png") and data.startswith(b"\x89PNG\r\n\x1a\n"):
                    preview = data if len(data) <= MAX_PREVIEW_BYTES else None
                elif name.lower().endswith(".gcode"):
                    preview = _preview_from_gcode(data)
                else:
                    preview = None
                if preview is not None:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(preview)
                    try:
                        destination.chmod(0o600)
                    except OSError:
                        pass
                    return True
    except (OSError, zipfile.BadZipFile, KeyError, RuntimeError):
        return False
    return False


def format_file_catalog(files: tuple[PrinterFile, ...]) -> str:
    """Format the catalog as stable, UTF-8-friendly JSON for scripts."""
    return json.dumps([file.__dict__ for file in files], ensure_ascii=False, indent=2)


def filter_sort_file_records(
    files: tuple[PrinterFile, ...], *, search: str = "", sort_by: str = "name", descending: bool = False
) -> tuple[PrinterFile, ...]:
    """Search filenames and sort known values before unknown metadata."""
    if sort_by not in {"name", "size", "time", "plate"}:
        raise ValueError("sort_by must be name, size, time, or plate")
    query = search.strip().casefold()
    selected = tuple(file for file in files if query in file.filename.casefold())
    if sort_by == "name":
        return tuple(sorted(selected, key=lambda file: file.filename.casefold(), reverse=descending))
    field = {"size": "size_bytes", "time": "timestamp_ms", "plate": "plate_number"}[sort_by]
    known = [file for file in selected if getattr(file, field) is not None]
    unknown = [file for file in selected if getattr(file, field) is None]
    known.sort(key=lambda file: (getattr(file, field), file.filename.casefold()), reverse=descending)
    unknown.sort(key=lambda file: file.filename.casefold())
    return tuple((*known, *unknown))
