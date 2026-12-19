"""Sparse telemetry sampling, privacy, retention, and bounded storage checks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from telemetry_timeline import (
    TelemetrySample,
    TelemetryTimeline,
    TelemetryTimelineStore,
    TelemetryTimelineTracker,
    TelemetryJob,
    TimelineUpdate,
    split_series,
    timeline_statistics,
    validate_timeline_database,
)
from print_history import PrintRecord


def _snapshot(**values: object) -> SimpleNamespace:
    fields = {
        "connected": True,
        "job": "benchy.gcode",
        "task_id": "task-private-id",
        "phase": "printing",
        "status": "Печать",
        "progress": 12.5,
        "nozzle": "215°C",
        "nozzle_target": "220°C",
        "bed": "60°C",
        "bed_target": "60°C",
        "chamber": "—",
        "chamber_target": "—",
        "supplies_usage": "8,5",
        "supplies_usage_unit": "g",
        "ip": "192.168.10.23",
        "printer_name": "Test printer",
        "model": "Kobra S1",
        "ace_details": (),
    }
    fields.update(values)
    return SimpleNamespace(**fields)


def _record(record_id: str = "record-1") -> PrintRecord:
    return PrintRecord(
        record_id=record_id,
        job="benchy.gcode",
        outcome="completed",
        completed_at="2026-12-19T13:00:00+00:00",
        started_at="2026-12-19T12:00:00+00:00",
        print_time="1:00:00",
        material="PLA",
        material_usage="8.5",
        material_usage_unit="g",
        printer="Kobra S1",
    )


def _sample(job_key: str, moment: datetime, **values: object) -> TelemetrySample:
    fields = {
        "job_key": job_key,
        "job_name": "benchy.gcode",
        "observed_at": moment.isoformat(timespec="seconds"),
        "phase": "printing",
        "progress": 20.0,
        "nozzle": 210.0,
        "nozzle_target": 220.0,
        "bed": 60.0,
        "bed_target": 60.0,
        "chamber": None,
        "chamber_target": None,
        "material_usage": 10.0,
        "material_usage_unit": "mm",
        "ace_conditions": (),
    }
    fields.update(values)
    return TelemetrySample(**fields)


def test_tracker_samples_immediately_then_at_interval_and_preserves_unknowns():
    tracker = TelemetryTimelineTracker()
    start = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)
    first = tracker.observe(_snapshot(chamber="—", progress=None), printer_scope="lan:192.168.10.23", now=start)
    assert first is not None and first.sample is not None
    assert first.sample.observed_at == "2026-12-19T17:00:00+00:00"
    assert first.sample.nozzle == 215
    assert first.sample.material_usage == 8.5
    assert first.sample.material_usage_unit == "g"
    assert first.sample.chamber is None
    assert first.sample.progress is None
    assert tracker.observe(_snapshot(), printer_scope="lan:192.168.10.23", now=start + timedelta(seconds=29)) is None
    next_sample = tracker.observe(
        _snapshot(nozzle="—", supplies_usage="unknown"),
        printer_scope="lan:192.168.10.23",
        now=start + timedelta(seconds=30),
    )
    assert next_sample is not None and next_sample.sample is not None
    assert next_sample.sample.nozzle is None
    assert next_sample.sample.material_usage is None


def test_completion_links_samples_by_hashed_printer_and_task_identity(tmp_path: Path):
    tracker = TelemetryTimelineTracker()
    store = TelemetryTimelineStore(tmp_path / "timeline.sqlite3", retention_days=0, max_mb=8)
    moment = datetime(2026, 12, 19, 12, tzinfo=UTC)
    first = tracker.observe(_snapshot(), printer_scope="lan:192.168.10.23", now=moment)
    assert first is not None
    store.save(first)
    terminal = _snapshot(phase="", raw_phase="finished", status="Завершено", progress=100)
    finished = tracker.observe(
        terminal,
        printer_scope="lan:192.168.10.23",
        now=moment + timedelta(hours=1),
        completed_record=_record(),
    )
    assert finished is not None and finished.finish is not None
    store.save(finished)

    timeline = store.for_record("record-1")
    assert timeline is not None
    assert timeline.job.job_name == "benchy.gcode"
    assert timeline.job.outcome == "completed"
    assert timeline.job.record_id == "record-1"
    assert len(timeline.samples) == 1
    assert store.sampled_record_ids(["record-1", "missing"]) == {"record-1"}
    raw = (tmp_path / "timeline.sqlite3").read_bytes()
    assert b"192.168.10.23" not in raw
    assert b"task-private-id" not in raw
    assert hashlib.sha256(b"192.168.10.23").hexdigest().encode() not in raw
    validate_timeline_database(tmp_path / "timeline.sqlite3")


def test_restart_resumes_existing_timeline_and_links_interrupted_record(tmp_path: Path):
    scope = "lan:192.168.10.23"
    start = datetime(2026, 12, 19, 12, tzinfo=UTC)
    original = TelemetryTimelineTracker()
    store = TelemetryTimelineStore(tmp_path / "timeline.sqlite3", retention_days=0, max_mb=8)
    first = original.observe(_snapshot(), printer_scope=scope, now=start)
    assert first is not None and first.sample is not None
    store.save(first)

    restored = TelemetryTimelineTracker()
    assert restored.restore_active(
        _snapshot(progress=45),
        printer_scope=scope,
        job_key=original.job_key,
        started_at=start.isoformat(),
    )
    resumed_sample = restored.observe(
        _snapshot(progress=45),
        printer_scope=scope,
        now=start + timedelta(seconds=30),
    )
    assert resumed_sample is not None and resumed_sample.sample is not None
    assert resumed_sample.sample.job_key == original.job_key
    store.save(resumed_sample)

    interrupted = PrintRecord(
        record_id="session-" + "d" * 32,
        job="benchy.gcode",
        outcome="interrupted",
        completed_at=(start + timedelta(minutes=5)).isoformat(),
        started_at=start.isoformat(),
        printer="Kobra S1",
        material_usage="—",
    )
    finish = restored.finish_record(interrupted)
    assert finish is not None and finish.finish is not None
    store.save(finish)
    timeline = store.for_record(interrupted.record_id)
    assert timeline is not None
    assert timeline.job.outcome == "interrupted"
    assert timeline.job.record_id == interrupted.record_id
    assert len(timeline.samples) == 2


def test_series_normalizes_offsets_and_breaks_on_missing_values_and_long_gaps():
    key = "a" * 64
    origin = datetime.fromisoformat("2026-12-19T15:00:00+03:00")
    samples = (
        _sample(key, origin, nozzle=200.0),
        _sample(key, origin + timedelta(seconds=30), nozzle=None, phase="paused"),
        _sample(key, origin + timedelta(seconds=60), nozzle=210.0, phase="paused"),
        _sample(key, origin + timedelta(seconds=150), nozzle=220.0),
    )
    segments = split_series(samples, "nozzle")
    assert tuple(len(segment) for segment in segments) == (1, 1, 1)
    assert segments[0][0][0].isoformat() == "2026-12-19T12:00:00+00:00"
    assert segments[-1][0][1] == 220.0
    timeline = TelemetryTimeline(
        TelemetryJob(key, "benchy.gcode", origin.isoformat(), origin.isoformat(), None, None, None), samples
    )
    stats = timeline_statistics(timeline)
    assert stats["gap_count"] == 1
    assert stats["paused_samples"] == 2
    assert stats["observed_pause_seconds"] == 30


def test_retention_and_configured_size_limit_prune_old_data_and_cap_file(tmp_path: Path):
    path = tmp_path / "timeline.sqlite3"
    store = TelemetryTimelineStore(path, retention_days=0, max_mb=8)
    key = "b" * 64
    base = datetime(2026, 12, 19, tzinfo=UTC)
    store.save(TimelineUpdate(sample=_sample(key, base - timedelta(days=60))))
    store.save(TimelineUpdate(sample=_sample(key, base)))
    store.set_limits(retention_days=7, max_mb=1)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0] == 1
        assert connection.execute("SELECT observed_at FROM telemetry_samples").fetchone()[0].startswith("2026-12-19")

    # Simulate a database created under a larger previous cap, then reduce it.
    with sqlite3.connect(path) as connection:
        job_key = key
        connection.executemany(
            "INSERT OR IGNORE INTO telemetry_samples(job_key, observed_at, phase, progress, nozzle, nozzle_target, "
            "bed, bed_target, chamber, chamber_target, material_usage, material_usage_unit, ace_conditions_json) "
            "VALUES(?, ?, 'printing', 20, 210, 220, 60, 60, NULL, NULL, 10, 'mm', NULL)",
            ((job_key, (base + timedelta(days=index)).isoformat(timespec="seconds")) for index in range(1, 12_000)),
        )
    store.set_limits(retention_days=0, max_mb=1)
    assert path.stat().st_size <= 1024 * 1024
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0] < 12_000
    validate_timeline_database(path)
