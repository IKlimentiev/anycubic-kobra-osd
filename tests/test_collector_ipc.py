from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path

from acepro import FilamentPath
from collector_ipc import (
    CollectorSnapshotMonitor,
    CollectorSnapshotServer,
    decode_snapshot_message,
    encode_printer_command_request,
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


def test_snapshot_monitor_routes_whitelisted_command_through_server(tmp_path: Path) -> None:
    path = tmp_path / "collector.sock"
    calls: list[tuple[str, dict[str, int]]] = []
    server = CollectorSnapshotServer(
        path, command_handler=lambda action, options: calls.append((action, options)) or "queued"
    )
    received: list[Snapshot] = []
    stop = threading.Event()
    server.start()
    server.publish(_snapshot())
    monitor = CollectorSnapshotMonitor(path, received.append, stop)

    async def consume_and_command() -> None:
        task = asyncio.create_task(monitor.run())
        try:
            for _ in range(40):
                if monitor.controls_available:
                    break
                await asyncio.sleep(0.025)
            else:
                raise AssertionError("collector did not advertise printer command support")
            result = await asyncio.to_thread(
                lambda: monitor.command("set_nozzle_temp", target_temp=215).result(timeout=2)
            )
            assert result == "queued"
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=1)

    try:
        asyncio.run(consume_and_command())
        assert received == [_snapshot()]
        assert calls == [("set_nozzle_temp", {"target_temp": 215})]
    finally:
        stop.set()
        server.close()


def test_printer_command_request_rejects_missing_or_unsafe_options() -> None:
    for action, options in (
        ("set_nozzle_temp", {}),
        ("pause", {"target_temp": 0}),
        ("stop", {"unsafe": 1}),
        ("set_bed_temp", {"target_temp": True}),
    ):
        try:
            encode_printer_command_request("0" * 32, action, options)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe {action} options were accepted")


def test_collector_command_request_id_executes_once_and_rejects_reuse() -> None:
    calls: list[tuple[str, dict[str, int]]] = []

    handler_started = threading.Event()
    release_handler = threading.Event()

    def command_handler(action: str, options: dict[str, int]) -> str:
        calls.append((action, options))
        handler_started.set()
        release_handler.wait(timeout=1)
        return "queued"

    server = CollectorSnapshotServer(
        Path("unused.sock"),
        command_handler=command_handler,
    )
    request_id = "a" * 32
    responses: list[bytes] = []
    first = threading.Thread(
        target=lambda: responses.append(
            server._command_request_response(request_id, "set_nozzle_temp", {"target_temp": 215})
        )
    )
    repeated = threading.Thread(
        target=lambda: responses.append(
            server._command_request_response(request_id, "set_nozzle_temp", {"target_temp": 215})
        )
    )
    first.start()
    assert handler_started.wait(timeout=1)
    repeated.start()
    release_handler.set()
    first.join(timeout=1)
    repeated.join(timeout=1)
    assert not first.is_alive() and not repeated.is_alive()
    reused = server._command_request_response(request_id, "set_nozzle_temp", {"target_temp": 220})

    assert len(responses) == 2 and responses[0] == responses[1]
    assert json.loads(responses[0])["accepted"] is True
    assert json.loads(reused)["error"] == "request_id_reused"
    assert calls == [("set_nozzle_temp", {"target_temp": 215})]


def test_decoder_rejects_unknown_protocol_version() -> None:
    try:
        decode_snapshot_message(b'{"version":2,"type":"snapshot","snapshot":{}}')
    except ValueError as exc:
        assert "unsupported" in str(exc)
    else:
        raise AssertionError("unknown protocol version was accepted")
