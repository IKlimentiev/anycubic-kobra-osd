from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from domain_models import Snapshot
from print_history import PrintHistoryStore, PrintHistoryTracker
from print_session_recorder import PrintSessionRecorder
from telemetry_timeline import TelemetryTimelineStore, TelemetryTimelineTracker


def _snapshot(*, phase: str, progress: float | None = 10) -> Snapshot:
    return Snapshot(
        connected=True,
        status="Печать" if phase == "printing" else "Готово",
        phase=phase,
        raw_status=phase,
        job="sample.gcode.3mf",
        task_id="task-42",
        ip="192.0.2.12",
        printer_name="Kobra S1",
        progress=progress,
        nozzle="215°C",
        nozzle_target="220°C",
        bed="60°C",
        bed_target="60°C",
        supplies_usage="8.5",
        supplies_usage_unit="mm",
    )


def test_shared_recorder_returns_checkpoint_samples_and_terminal_link(tmp_path: Path) -> None:
    history = PrintHistoryStore(path=tmp_path / "print-history.sqlite3", retention_days=0)
    timeline = TelemetryTimelineStore(path=tmp_path / "telemetry-timeline.sqlite3", retention_days=0)
    recorder = PrintSessionRecorder(PrintHistoryTracker(), TelemetryTimelineTracker())
    started_at = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)

    first = recorder.observe(
        _snapshot(phase="printing"),
        usage_source="lan",
        identity_scope="lan:192.0.2.12",
        printer_scope="lan:192.0.2.12",
        now=started_at,
    )
    assert first.completed_record is None
    assert first.checkpoint_update and first.checkpoint is not None
    assert len(first.timeline_updates) == 1 and first.timeline_updates[0].sample is not None
    history.save_session_update(None, first.checkpoint)
    timeline.save(first.timeline_updates[0])

    second = recorder.observe(
        _snapshot(phase="printing", progress=50),
        usage_source="lan",
        identity_scope="lan:192.0.2.12",
        printer_scope="lan:192.0.2.12",
        now=started_at + timedelta(seconds=31),
    )
    assert second.timeline_updates[0].sample is not None
    timeline.save(second.timeline_updates[0])

    terminal = recorder.observe(
        _snapshot(phase="finished", progress=100),
        usage_source="lan",
        identity_scope="lan:192.0.2.12",
        printer_scope="lan:192.0.2.12",
        now=started_at + timedelta(minutes=5),
    )
    assert terminal.completed_record is not None
    assert terminal.completed_record.outcome == "completed"
    assert terminal.checkpoint_update and terminal.checkpoint is None
    assert terminal.timeline_updates and terminal.timeline_updates[-1].finish is not None
    history.save_session_update(terminal.completed_record, terminal.checkpoint)
    timeline.save(terminal.timeline_updates[-1])

    assert history.records[0].record_id == terminal.completed_record.record_id
    assert history.active_session_checkpoint() is None
    assert datetime.fromisoformat(history.records[0].started_at) >= started_at
