"""Focused safety checks for private-data archive creation and restore."""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
import sqlite3
import stat
import struct
import zipfile
import zlib

import pytest

from data_archive import (
    ArchiveError,
    ArchivePaths,
    _validate_spool_sqlite,
    create_archive,
    inspect_archive,
    restore_archive,
)
from local_store import read_document, write_document
from print_annotations import PrintAnnotationStore
from print_history import PrintHistoryStore, PrintRecord
from printer_profiles import load_saved_printer_profiles, save_named_printer_profile, save_saved_printer_profiles
from telemetry_timeline import TelemetrySample, TelemetryTimelineStore, TimelineFinish, TimelineUpdate


def _roots(tmp_path: Path) -> ArchivePaths:
    roots = ArchivePaths(tmp_path / "config" / "kobra-osd", tmp_path / "data" / "kobra-osd")
    roots.config_dir.mkdir(parents=True)
    roots.data_dir.mkdir(parents=True)
    return roots


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _record(record_id: str, job: str) -> PrintRecord:
    return PrintRecord(
        record_id=record_id,
        job=job,
        outcome="completed",
        completed_at="2026-12-19T10:00:00+00:00",
        print_time="1:00:00",
        material="PLA",
        material_usage="12.5",
        material_usage_unit="g",
        printer="Kobra S1",
    )


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", 2, 2, 8, 6, 0, 0, 0)
    raw = b"\x00\xff\x00\x00\xff\xff\x00\x00\xff\x00\xff\x00\x00\xff\xff\x00\x00\xff"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _usage_import(*, include_printer: bool = True) -> dict[str, str]:
    value = {
        "completed_at_utc": "2026-12-19T10:00:00+00:00",
        "job": "benchy.gcode",
        "material": "PLA",
        "usage": "12.5",
        "unit": "g",
        "source_type": "reported",
        "source": "legacy CSV",
    }
    if include_printer:
        value["printer"] = "Kobra S1"
    value["record_id"] = hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return value


def _write_current_data(roots: ArchivePaths) -> None:
    _write_json(
        roots.config_dir / "settings.json",
        {
            "version": 1,
            "mode": "lan",
            "ip": "192.168.1.20",
            "cloud_token": "must-not-be-exported",
            "ntfy_enabled": True,
            "ntfy_server_url": "https://ntfy.example.test",
            "ntfy_topic": "private_topic",
            "ntfy_token": "ntfy-secret-token",
            "ntfy_include_job_name": True,
            "ha_mqtt_enabled": True,
            "ha_mqtt_host": "private-broker.local",
            "ha_mqtt_port": 8883,
            "ha_mqtt_username": "private-user",
            "ha_mqtt_password": "ha-secret-token",
            "ha_mqtt_tls": True,
            "ha_energy_enabled": True,
            "ha_energy_url": "https://private-ha.local",
            "ha_energy_entity_id": "sensor.private_meter",
            "ha_energy_token": "private-energy-token",
            "ha_energy_rate": "0.42",
            "ha_energy_currency": "EUR",
            "camera_url": "rtsp://user:password@camera.local/stream",
        },
    )
    history = PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3")
    history.add(_record("record-one", "benchy.gcode"))
    history.save_session_update(
        None,
        {
            "version": 1,
            "session_id": "a" * 32,
            "identity_hash": "b" * 64,
            "timeline_job_key": "c" * 64,
            "job": "active-job.gcode",
            "printer": "Kobra S1",
            "started_at": "2026-12-19T10:00:00+00:00",
            "last_seen_at": "2026-12-19T10:00:30+00:00",
            "start_observed": True,
            "phase": "printing",
            "progress": 12.0,
            "print_time": "00:02:00",
            "material": "PLA",
            "feed_locations": [],
        },
    )
    timeline = TelemetryTimelineStore(path=roots.data_dir / "telemetry-timeline.sqlite3", max_mb=8)
    timeline.save(
        TimelineUpdate(
            sample=TelemetrySample(
                job_key="a" * 64,
                job_name="benchy.gcode",
                observed_at="2026-12-19T10:00:00+00:00",
                phase="printing",
                progress=50.0,
                nozzle=210.0,
                nozzle_target=220.0,
                bed=60.0,
                bed_target=60.0,
                chamber=None,
                chamber_target=None,
                material_usage=12.5,
                material_usage_unit="g",
                ace_conditions=(),
            )
        )
    )
    timeline.save(
        TimelineUpdate(
            finish=TimelineFinish(
                job_key="a" * 64,
                ended_at="2026-12-19T11:00:00+00:00",
                outcome="completed",
                record_id="record-one",
            )
        )
    )
    _write_json(
        roots.data_dir / "material-usage-imports.json",
        {"version": 1, "records": [_usage_import()]},
    )
    write_document(
        roots.data_dir / "spool-ledger.sqlite3",
        "inventory",
        {
            "version": 1,
            "slots": {"default:1:1": {"remaining_grams": 800.0, "baseline_at": "2026-12-19T10:00:00+00:00"}},
        },
    )
    write_document(
        roots.data_dir / "spool-ledger.sqlite3",
        "catalog",
        {"version": 1, "spools": {}, "assignments": {}, "events": []},
    )
    _write_json(
        roots.data_dir / "filament-drying-profiles.json",
        {"version": 1, "profiles": {"profile-one": {"material": "PLA"}}},
    )
    _write_json(roots.data_dir / "filament-drying-reminders.json", {"version": 1, "spools": {}})
    _write_json(roots.data_dir / "maintenance.json", {"version": 1, "printers": {"default": {"components": {}}}})


def test_archive_round_trip_is_private_and_excludes_secrets(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    _write_current_data(roots)
    archive_path = create_archive(tmp_path / "personal-data.zip", paths=roots)

    assert stat.S_IMODE(archive_path.stat().st_mode) == 0o600
    with zipfile.ZipFile(archive_path) as archive:
        settings = json.loads(archive.read("settings/settings.json"))
        assert "cloud_token" not in settings
        assert not any(key.startswith("ntfy_") for key in settings)
        assert not any(key.startswith("ha_mqtt_") for key in settings)
        assert not any(key.startswith("ha_energy_") for key in settings)
        assert b"private_topic" not in archive.read("settings/settings.json")
        assert b"ntfy-secret-token" not in archive.read("settings/settings.json")
        assert b"private-broker.local" not in archive.read("settings/settings.json")
        assert b"ha-secret-token" not in archive.read("settings/settings.json")
        assert b"private-ha.local" not in archive.read("settings/settings.json")
        assert b"private-energy-token" not in archive.read("settings/settings.json")
        assert settings["camera_url"] == ""

    _write_json(roots.config_dir / "settings.json", {"version": 1, "mode": "cloud", "cloud_printer_name": "other"})
    PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3").add(_record("record-two", "new-job.gcode"))
    write_document(roots.data_dir / "spool-ledger.sqlite3", "inventory", {"version": 1, "slots": {}})

    inspection = inspect_archive(archive_path, paths=roots)
    assert set(inspection.component_keys) == {
        "settings",
        "history",
        "spool_ledger",
        "drying_profiles",
        "drying_reminders",
        "maintenance",
    }
    result = restore_archive(archive_path, paths=roots)

    restored_settings = json.loads((roots.config_dir / "settings.json").read_text(encoding="utf-8"))
    assert restored_settings["mode"] == "lan"
    assert "cloud_token" not in restored_settings
    assert PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3").records[0].job == "benchy.gcode"
    restored_history = PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3")
    assert restored_history.active_session_checkpoint()["session_id"] == "a" * 32
    restored_timeline = TelemetryTimelineStore(path=roots.data_dir / "telemetry-timeline.sqlite3", max_mb=8)
    assert restored_timeline.for_record("record-one") is not None
    restored_usage = json.loads((roots.data_dir / "material-usage-imports.json").read_text(encoding="utf-8"))
    assert restored_usage["records"][0]["source"] == "legacy CSV"
    assert restored_usage["records"][0]["printer"] == "Kobra S1"
    assert (
        read_document(roots.data_dir / "spool-ledger.sqlite3", "inventory")["slots"]["default:1:1"]["remaining_grams"]
        == 800.0
    )
    assert json.loads((roots.data_dir / "filament-drying-profiles.json").read_text(encoding="utf-8"))["profiles"]
    assert result.rollback_snapshot.is_dir()
    assert stat.S_IMODE(roots.config_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(roots.data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(result.rollback_snapshot.stat().st_mode) == 0o700
    assert all(
        stat.S_IMODE(path.stat().st_mode) == 0o600 for path in result.rollback_snapshot.rglob("*") if path.is_file()
    )


def test_settings_backup_includes_private_token_free_named_printer_profiles(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    profiles = save_named_printer_profile(
        (),
        "Cloud workshop",
        {"mode": "cloud", "cloud_printer_id": 42, "cloud_printer_name": "Workshop", "poll": 20},
    )
    save_saved_printer_profiles(profiles, roots.config_dir / "printer-profiles.json")
    archive_path = create_archive(tmp_path / "profiles.zip", paths=roots)

    with zipfile.ZipFile(archive_path) as archive:
        payload = archive.read("settings/printer-profiles.json")
        assert b"cloud_token" not in payload
        assert b"private-token" not in payload

    save_saved_printer_profiles(
        save_named_printer_profile((), "Different printer", {"mode": "lan", "ip": "192.0.2.10"}),
        roots.config_dir / "printer-profiles.json",
    )
    inspection = inspect_archive(archive_path, paths=roots)
    settings_component = next(item for item in inspection.components if item.key == "settings")
    assert settings_component.file_count == 2
    assert b"private-token" not in inspection.files["settings/printer-profiles.json"]

    restore_archive(archive_path, components=("settings",), paths=roots)

    assert load_saved_printer_profiles(roots.config_dir / "printer-profiles.json") == profiles


def test_job_annotations_are_exported_only_when_selected_and_restore_separately(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    history = PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3")
    history.add(_record("cloud-project-1", "gear-cover.gcode"))
    photo = tmp_path / "result.png"
    photo.write_bytes(_png())
    annotations = PrintAnnotationStore(
        "cloud:42",
        path=roots.data_dir / "print-annotations.sqlite3",
        photos_dir=roots.data_dir / "print-attachments",
    )
    annotations.update("cloud-project-1", note="Clean top surface", tags="PLA, repeatable", add_photos=(photo,))

    standard_archive = create_archive(tmp_path / "standard.zip", paths=roots)
    assert "annotations" not in inspect_archive(standard_archive, paths=roots).component_keys
    with zipfile.ZipFile(standard_archive) as archive:
        assert not any(name.startswith("annotations/") for name in archive.namelist())

    selected_archive = create_archive(tmp_path / "with-journal.zip", paths=roots, include_annotations=True)
    inspection = inspect_archive(selected_archive, paths=roots)
    assert "annotations" in inspection.component_keys
    assert len([name for name in inspection.files if name.startswith("annotations/")]) == 2
    annotations.update("cloud-project-1", note="Changed", tags=())
    restored = restore_archive(selected_archive, components=("annotations",), paths=roots)
    restored_annotation = annotations.get("cloud-project-1")

    assert restored.components == ("annotations",)
    assert restored_annotation.note == "Clean top surface"
    assert restored_annotation.tags == ("PLA", "repeatable")
    assert len(restored_annotation.photos) == 1
    restored_photo = roots.data_dir / "print-attachments" / restored_annotation.photos[0].relative_path
    assert restored_photo.read_bytes() == _png()
    assert not restored_photo.samefile(photo)


def test_legacy_json_archive_is_normalized_and_cloud_secrets_are_dropped(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    legacy = tmp_path / "legacy.zip"
    old_settings = {
        "mode": "lan",
        "ip": "192.168.1.45",
        "cloud_token": "old-cloud-secret",
        "ntfy_enabled": True,
        "ntfy_topic": "legacy-private-topic",
        "ntfy_token": "legacy-ntfy-token",
        "camera_url": "rtsp://viewer:secret@camera.local/stream?token=hidden",
    }
    old_history = {"records": [_record("legacy-record", "old-benchy.gcode").__dict__]}
    old_inventory = {
        "version": 1,
        "slots": {"default:2:1": {"remaining_grams": 450.0, "baseline_at": "2026-12-19T10:00:00+00:00"}},
    }
    with zipfile.ZipFile(legacy, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("settings.json", json.dumps(old_settings))
        archive.writestr("print-history.json", json.dumps(old_history))
        archive.writestr(
            "material-usage-imports.json",
            json.dumps({"records": [_usage_import(include_printer=False)]}),
        )
        archive.writestr("spool-inventory.json", json.dumps(old_inventory))

    inspection = inspect_archive(legacy, paths=roots)
    assert inspection.format_version == 0
    assert set(inspection.component_keys) == {"settings", "history", "spool_ledger"}
    restore_archive(legacy, paths=roots)

    settings = json.loads((roots.config_dir / "settings.json").read_text(encoding="utf-8"))
    assert "cloud_token" not in settings
    assert not any(key.startswith("ntfy_") for key in settings)
    assert settings["camera_url"] == ""
    assert PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3").records[0].job == "old-benchy.gcode"
    inventory = read_document(roots.data_dir / "spool-ledger.sqlite3", "inventory")
    assert inventory["slots"]["default:2:1"]["remaining_grams"] == 450.0
    imported_usage = json.loads((roots.data_dir / "material-usage-imports.json").read_text(encoding="utf-8"))
    assert imported_usage["version"] == 1
    assert imported_usage["records"][0]["printer"] == ""


def test_restore_can_replace_only_selected_components(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    _write_current_data(roots)
    archive_path = create_archive(tmp_path / "selected.zip", paths=roots)
    _write_json(roots.config_dir / "settings.json", {"version": 1, "mode": "cloud"})
    history = PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3")
    history.add(_record("record-two", "keep-this-job.gcode"))

    result = restore_archive(archive_path, components=("settings",), paths=roots)

    settings = json.loads((roots.config_dir / "settings.json").read_text(encoding="utf-8"))
    records = PrintHistoryStore(path=roots.data_dir / "print-history.sqlite3").records
    assert settings["mode"] == "lan"
    assert {record.job for record in records} == {"keep-this-job.gcode", "benchy.gcode"}
    assert result.components == ("settings",)


def test_corrupt_archive_is_rejected_before_any_target_changes(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    _write_current_data(roots)
    valid_archive = create_archive(tmp_path / "valid.zip", paths=roots)
    corrupted_archive = tmp_path / "corrupted.zip"
    with zipfile.ZipFile(valid_archive) as source, zipfile.ZipFile(corrupted_archive, "w") as target:
        for info in source.infolist():
            contents = source.read(info.filename)
            if info.filename == "settings/settings.json":
                contents = b"not the bytes recorded in the manifest"
            target.writestr(info.filename, contents)

    settings_path = roots.config_dir / "settings.json"
    history_path = roots.data_dir / "print-history.sqlite3"
    settings_before = settings_path.read_bytes()
    history_before = history_path.read_bytes()
    with pytest.raises(ArchiveError):
        restore_archive(corrupted_archive, paths=roots)
    assert settings_path.read_bytes() == settings_before
    assert history_path.read_bytes() == history_before
    assert not (roots.data_dir / "restore-rollbacks").exists()


def test_previous_document_table_spool_database_remains_a_valid_restore_source(tmp_path: Path) -> None:
    path = tmp_path / "legacy-spool-ledger.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE documents (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO documents(key, payload) VALUES(?, ?)",
            (
                ("inventory", json.dumps({"version": 1, "slots": {}})),
                ("catalog", json.dumps({"version": 1, "spools": {}, "assignments": {}, "events": []})),
            ),
        )

    _validate_spool_sqlite(path)
