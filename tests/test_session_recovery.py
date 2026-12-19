from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from domain_models import Snapshot
from print_history import PrintHistoryStore, PrintHistoryTracker, summarize_history


SCOPE = "lan:192.168.1.50"
START = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def _snapshot(
    *,
    task_id: str = "42",
    job: str = "part.gcode.3mf",
    phase: str = "printing",
    raw_status: str | None = None,
    connected: bool = True,
    progress: float | None = 40,
    supplies_usage: str = "12 g",
    supplies_usage_unit: str = "g",
) -> Snapshot:
    active = phase in {"printing", "paused", "preheating"}
    status = "Печать" if active else "Готово"
    return Snapshot(
        connected=connected,
        status=status,
        phase=phase,
        raw_status=raw_status or phase,
        raw_phase=raw_status or phase,
        job=job,
        task_id=task_id,
        ip="192.168.1.50",
        printer_name="Kobra S1",
        model="Kobra S1",
        progress=progress,
        print_time="00:10:00",
        filament_material="PLA",
        supplies_usage=supplies_usage,
        supplies_usage_unit=supplies_usage_unit,
    )


def _persist_start(path: Path, *, task_id: str = "42") -> tuple[PrintHistoryStore, dict]:
    store = PrintHistoryStore(path=path, retention_days=0)
    tracker = PrintHistoryTracker(
        assignment_provider=lambda: {"ace:1:2": ("a" * 36, "PLA")},
    )
    snapshot = _snapshot(task_id=task_id)
    assert tracker.observe(snapshot, now=START, identity_scope=SCOPE) is None
    tracker.set_timeline_job_key("c" * 64)
    should_save, checkpoint = tracker.take_checkpoint_update(monotonic_now=0)
    assert should_save and checkpoint is not None
    store.save_session_update(None, checkpoint)
    return store, checkpoint


def test_restart_resumes_only_matching_stable_task_and_keeps_original_start(tmp_path: Path) -> None:
    path = tmp_path / "print-history.sqlite3"
    store, original = _persist_start(path)
    assert "192.168.1.50" not in str(original)
    assert '"42"' not in str(original)

    restored = PrintHistoryStore(path=path, retention_days=0)
    tracker = PrintHistoryTracker(checkpoint=restored.active_session_checkpoint())
    assert tracker.observe(_snapshot(connected=False, raw_status=""), identity_scope=SCOPE) is None
    assert tracker.take_checkpoint_update(monotonic_now=1) == (False, None)

    resumed = _snapshot(progress=57, supplies_usage="18 g")
    assert tracker.observe(resumed, now=START + timedelta(minutes=5), identity_scope=SCOPE) is None
    assert tracker.active_session_id == original["session_id"]
    assert tracker.take_timeline_recovery() == ("c" * 64, original["started_at"], True)
    should_save, checkpoint = tracker.take_checkpoint_update(monotonic_now=2)
    assert should_save and checkpoint is not None
    assert checkpoint["progress"] == 57

    terminal = _snapshot(
        phase="finished",
        raw_status="finished",
        progress=100,
        supplies_usage="20 g",
    )
    record = tracker.observe(terminal, now=START + timedelta(minutes=10), identity_scope=SCOPE)
    assert record is not None
    assert record.outcome == "completed"
    assert record.started_at == original["started_at"]
    assert record.material_usage == "20 g"
    assert record.feed_spool_ids == ()
    should_save, checkpoint = tracker.take_checkpoint_update(monotonic_now=3)
    assert should_save and checkpoint is None
    restored.save_session_update(record, checkpoint)
    assert restored.active_session_checkpoint() is None
    assert [item.record_id for item in restored.records] == [record.record_id]


def test_restart_to_idle_records_incomplete_without_final_usage_or_spool_link(tmp_path: Path) -> None:
    path = tmp_path / "print-history.sqlite3"
    store, original = _persist_start(path)
    tracker = PrintHistoryTracker(checkpoint=store.active_session_checkpoint())
    idle = Snapshot(
        connected=True,
        status="Готово",
        phase="idle",
        raw_status="ready",
        raw_phase="ready",
        job="part.gcode.3mf",
        ip="192.168.1.50",
        model="Kobra S1",
    )

    record = tracker.observe(idle, now=START + timedelta(hours=1), identity_scope=SCOPE)

    assert record is not None
    assert record.outcome == "interrupted"
    assert record.record_id == f"session-{original['session_id']}"
    assert record.started_at == original["started_at"]
    assert record.material_usage == "—"
    assert record.material_usage_unit == ""
    assert record.print_time == "—"
    assert record.feed_spool_ids == ()
    assert summarize_history((record,))["outcomes"]["interrupted"] == 1
    assert summarize_history((record,))["print_duration"]["known_records"] == 0

    should_save, checkpoint = tracker.take_checkpoint_update(monotonic_now=2)
    assert should_save and checkpoint is None
    store.save_session_update(record, checkpoint)
    assert store.active_session_checkpoint() is None
    assert store.records == (record,)


def test_recovery_record_id_is_stable_if_process_stops_before_saving(tmp_path: Path) -> None:
    store, original = _persist_start(tmp_path / "print-history.sqlite3")
    idle = Snapshot(
        connected=True,
        status="Готово",
        phase="idle",
        raw_status="ready",
        raw_phase="ready",
        job="part.gcode.3mf",
        ip="192.168.1.50",
        model="Kobra S1",
    )
    first_tracker = PrintHistoryTracker(checkpoint=store.active_session_checkpoint())
    first = first_tracker.observe(idle, now=START + timedelta(minutes=1), identity_scope=SCOPE)
    second_tracker = PrintHistoryTracker(checkpoint=store.active_session_checkpoint())
    second = second_tracker.observe(idle, now=START + timedelta(minutes=2), identity_scope=SCOPE)

    assert first is not None and second is not None
    assert first.record_id == second.record_id == f"session-{original['session_id']}"
    store.save_session_update(second, None)
    assert len(PrintHistoryStore(path=store.path, retention_days=0).records) == 1


def test_filename_alone_does_not_resume_a_session_without_stable_task_id(tmp_path: Path) -> None:
    store, original = _persist_start(tmp_path / "print-history.sqlite3", task_id="—")
    tracker = PrintHistoryTracker(checkpoint=store.active_session_checkpoint())

    record = tracker.observe(_snapshot(task_id="—"), now=START + timedelta(minutes=2), identity_scope=SCOPE)

    assert record is not None
    assert record.outcome == "interrupted"
    assert record.record_id == f"session-{original['session_id']}"
    assert tracker.active_session_id != original["session_id"]
    should_save, checkpoint = tracker.take_checkpoint_update(monotonic_now=2)
    assert should_save and checkpoint is not None
    assert checkpoint["job"] == "part.gcode.3mf"
    assert checkpoint["identity_hash"] == ""


def test_live_job_switch_marks_old_session_incomplete_and_checkpoints_new_job() -> None:
    tracker = PrintHistoryTracker()
    assert tracker.observe(_snapshot(task_id="old"), now=START, identity_scope=SCOPE) is None
    old_session = tracker.active_session_id

    record = tracker.observe(
        _snapshot(task_id="new", job="replacement.3mf"),
        now=START + timedelta(minutes=1),
        identity_scope=SCOPE,
    )

    assert record is not None and record.outcome == "interrupted"
    assert record.record_id == f"session-{old_session}"
    assert record.job == "part.gcode.3mf"
    assert record.material_usage == "—"
    assert tracker.active_session_id != old_session
    should_save, checkpoint = tracker.take_checkpoint_update(monotonic_now=0)
    assert should_save and checkpoint is not None
    assert checkpoint["job"] == "replacement.3mf"


def test_terminal_for_a_different_task_cannot_complete_current_observation() -> None:
    tracker = PrintHistoryTracker()
    tracker.observe(_snapshot(task_id="old"), now=START, identity_scope=SCOPE)

    record = tracker.observe(
        _snapshot(task_id="new", phase="finished", raw_status="finished", progress=100),
        now=START + timedelta(minutes=2),
        identity_scope=SCOPE,
    )

    assert record is not None and record.outcome == "interrupted"
    assert record.job == "part.gcode.3mf"
    assert record.feed_spool_ids == ()


def test_checkpoint_writes_are_throttled_and_records_round_trip(tmp_path: Path) -> None:
    tracker = PrintHistoryTracker()
    tracker.observe(_snapshot(), now=START, identity_scope=SCOPE)
    first, checkpoint = tracker.take_checkpoint_update(monotonic_now=10)
    assert first and checkpoint is not None
    assert tracker.take_checkpoint_update(monotonic_now=39) == (False, None)
    assert tracker.take_checkpoint_update(monotonic_now=40)[0]

    store = PrintHistoryStore(path=tmp_path / "print-history.sqlite3", retention_days=0)
    interrupted = tracker._record_from_checkpoint(
        checkpoint,
        outcome="interrupted",
        now=START + timedelta(minutes=1),
    )
    store.save_session_update(interrupted, None)
    reloaded = PrintHistoryStore(path=store.path, retention_days=0).records[0]
    assert reloaded == interrupted
    assert reloaded.outcome == "interrupted"
    assert asdict(reloaded)["material_usage"] == "—"
