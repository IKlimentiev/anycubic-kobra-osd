from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path

from acepro import FilamentPath
from collector_ipc import (
    CollectorSnapshotMonitor,
    CollectorSnapshotServer,
    decode_snapshot_message,
    encode_snapshot,
)
from domain_models import AceBoxDetail, AceSlotDetail, AceStatus, Snapshot, TelemetryEvent


def _snapshot(**values: object) -> Snapshot:
    return Snapshot(
        connected=True,
        status="Печать",
        phase="printing",
        job="part.gcode.3mf",
        task_id="42",
        ip="192.0.2.10",
        progress=34.5,
        ace_details=(
            AceBoxDetail(
                box_id=3,
                loaded_slot=1,
                drying=AceStatus(state="drying", target="50°C"),
                slots=(AceSlotDetail(index=1, material="PLA", color=(12, 34, 56), color_group=((12, 34, 56),)),),
            ),
        ),
        filament_path=FilamentPath(position="hub", rdm=True, available=True),
        last_event=TelemetryEvent(source="lan", kind="print", phase="printing", payload_keys=("progress",)),
        collector_history_revision=7,
        **values,
    )


def test_snapshot_round_trip_keeps_normalized_nested_records_and_revision() -> None:
    snapshot = _snapshot()

    restored = decode_snapshot_message(encode_snapshot(snapshot))

    assert restored == snapshot
    assert restored.ace_details[0].slots[0].color == (12, 34, 56)
    assert restored.filament_path == FilamentPath(position="hub", rdm=True, available=True)
    assert restored.collector_history_revision == 7


def test_snapshot_server_broadcasts_snapshot_and_accepts_camera_start_request(tmp_path: Path) -> None:
    path = tmp_path / "collector.sock"
    requests: list[str] = []
    camera_ready = threading.Event()
    server = CollectorSnapshotServer(path, lambda action: requests.append(action) or True)
    received: list[Snapshot] = []
    stop = threading.Event()
    server.start()
    server.publish(_snapshot())
    monitor = CollectorSnapshotMonitor(path, received.append, stop, camera_enabled=True, camera_ready=camera_ready)

    async def consume() -> None:
        task = asyncio.create_task(monitor.run())
        try:
            for _ in range(20):
                if received and camera_ready.is_set():
                    return
                await asyncio.sleep(0.05)
            raise AssertionError("collector snapshot did not arrive")
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=1)

    try:
        asyncio.run(consume())
        assert received == [_snapshot()]
        assert requests == ["camera_start"]
        assert os.stat(path).st_mode & 0o777 == 0o600
    finally:
        stop.set()
        server.close()
    assert not path.exists()


def test_decoder_rejects_unknown_protocol_version() -> None:
    try:
        decode_snapshot_message(b'{"version":2,"type":"snapshot","snapshot":{}}')
    except ValueError as exc:
        assert "unsupported" in str(exc)
    else:
        raise AssertionError("unknown protocol version was accepted")
