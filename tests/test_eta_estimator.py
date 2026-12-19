"""Conservative observed-progress ETA and private timeline replay tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from eta_estimator import ProgressEtaEstimator, replay_completed_timelines
from telemetry_timeline import (
    TelemetryJob,
    TelemetrySample,
    TelemetryTimeline,
    TelemetryTimelineStore,
    TimelineFinish,
    TimelineUpdate,
    read_completed_timelines,
)


def _snapshot(
    progress: float,
    *,
    at_task: str = "task-one",
    phase: str = "printing",
    layers: str = "—",
) -> SimpleNamespace:
    return SimpleNamespace(
        connected=True,
        task_id=at_task,
        job="test-print.3mf",
        phase=phase,
        raw_phase=phase,
        status="Печать",
        progress=progress,
        layers=layers,
    )


def _observe(estimator: ProgressEtaEstimator, timestamp: float, progress: float, **values: object) -> None:
    snapshot = _snapshot(progress, **values)
    estimator.observe(snapshot, now=timestamp, fresh=True, poll_interval=15)


def _sample(job_key: str, at: datetime, progress: float) -> TelemetrySample:
    return TelemetrySample(
        job_key=job_key,
        job_name="private-name.gcode",
        observed_at=at.isoformat(timespec="seconds"),
        phase="printing",
        progress=progress,
        nozzle=None,
        nozzle_target=None,
        bed=None,
        bed_target=None,
        chamber=None,
        chamber_target=None,
        material_usage=None,
        material_usage_unit="",
        ace_conditions=(),
    )


def test_steady_progress_yields_a_range_only_after_enough_observations():
    estimator = ProgressEtaEstimator()
    for index, progress in enumerate((10, 11, 12, 13)):
        _observe(estimator, index * 30, progress)

    estimate = estimator.estimate(_snapshot(13), now=90, fresh=True, poll_interval=15)
    assert estimate.expected_seconds == 2610
    assert estimate.minimum_seconds < estimate.expected_seconds < estimate.maximum_seconds
    assert estimate.confidence == "low"

    warming = ProgressEtaEstimator().estimate(_snapshot(20), now=0, fresh=True)
    assert warming.expected_seconds is None
    assert warming.state == "warming_up"


def test_pause_keeps_a_wider_low_confidence_range_but_prep_has_no_numeric_eta():
    estimator = ProgressEtaEstimator()
    for index, progress in enumerate((10, 11, 12, 13)):
        _observe(estimator, index * 30, progress)
    _observe(estimator, 120, 13, phase="paused")
    paused = estimator.estimate(_snapshot(13, phase="paused"), now=120, fresh=True)
    assert paused.state == "paused"
    assert paused.confidence == "low"
    assert paused.expected_seconds is not None
    assert paused.maximum_seconds - paused.minimum_seconds > paused.expected_seconds * 0.5
    paused_later = estimator.estimate(_snapshot(13, phase="paused"), now=7200, fresh=True)
    assert paused_later.expected_seconds is not None
    assert paused_later.expected_seconds > paused.expected_seconds

    preparing = estimator.estimate(_snapshot(13, phase="preheating"), now=120, fresh=True)
    assert preparing.state == "preparing"
    assert preparing.expected_seconds is None


def test_layer_change_acceleration_long_gap_and_stalled_progress_suppress_estimate():
    layer_estimator = ProgressEtaEstimator()
    for index, progress in enumerate((10, 11, 12)):
        _observe(layer_estimator, index * 30, progress, layers="1/10")
    _observe(layer_estimator, 90, 13, layers="2/10")
    assert layer_estimator.estimate(_snapshot(13, layers="2/10"), now=90, fresh=True).state == "adjusting"
    _observe(layer_estimator, 120, 14, layers="2/10")
    assert layer_estimator.estimate(_snapshot(14, layers="2/10"), now=120, fresh=True).expected_seconds is None
    _observe(layer_estimator, 150, 15, layers="2/10")
    _observe(layer_estimator, 180, 16, layers="2/10")
    assert layer_estimator.estimate(_snapshot(16, layers="2/10"), now=180, fresh=True).expected_seconds is not None

    stalled = ProgressEtaEstimator()
    for index, progress in enumerate((10, 11, 12, 13)):
        _observe(stalled, index * 30, progress)
    assert stalled.estimate(_snapshot(13), now=181, fresh=True).state == "no_progress"

    accelerating = ProgressEtaEstimator()
    progress = 10.0
    for index in range(7):
        _observe(accelerating, index * 30, progress)
        progress += 0.6 if index < 3 else 5.0
    result = accelerating.estimate(_snapshot(progress), now=180, fresh=True)
    assert result.expected_seconds is None

    after_gap = ProgressEtaEstimator()
    for index, value in enumerate((10, 11, 12, 13)):
        _observe(after_gap, index * 30, value)
    _observe(after_gap, 300, 14)
    assert after_gap.estimate(_snapshot(14), now=300, fresh=True).expected_seconds is None


def test_task_change_and_progress_reset_require_a_new_rate_window():
    estimator = ProgressEtaEstimator()
    for index, progress in enumerate((10, 11, 12, 13)):
        _observe(estimator, index * 30, progress)
    _observe(estimator, 120, 4)
    assert estimator.estimate(_snapshot(4), now=120, fresh=True).expected_seconds is None
    _observe(estimator, 150, 5, at_task="task-two")
    assert estimator.estimate(_snapshot(5, at_task="task-two"), now=150, fresh=True).expected_seconds is None


def test_completed_timeline_replay_reports_coverage_and_error_without_job_identifiers():
    start = datetime(2026, 12, 19, 12, tzinfo=UTC)
    key = "a" * 64
    samples = tuple(_sample(key, start + timedelta(seconds=index * 30), float(index)) for index in range(101))
    timeline = TelemetryTimeline(
        TelemetryJob(
            key,
            "sensitive-job-name.3mf",
            start.isoformat(),
            (start + timedelta(seconds=3000)).isoformat(),
            (start + timedelta(seconds=3000)).isoformat(),
            "completed",
            "private-record-id",
        ),
        samples,
    )
    metrics = replay_completed_timelines((timeline,))
    assert metrics.completed_jobs == 1
    assert metrics.eligible_samples > 0
    assert metrics.estimated_samples == metrics.eligible_samples
    assert metrics.coverage_percent == 100.0
    assert metrics.mean_absolute_error_minutes == 0.0
    assert metrics.median_absolute_percentage_error == 0.0
    assert not {"job_name", "job_key", "record_id"}.intersection(metrics.as_dict())


def test_completed_timeline_reader_is_read_only_and_excludes_incomplete_jobs(tmp_path: Path):
    path = tmp_path / "timelines.sqlite3"
    store = TelemetryTimelineStore(path, retention_days=0, max_mb=8)
    start = datetime(2026, 12, 19, 12, tzinfo=UTC)
    completed_key = "b" * 64
    interrupted_key = "c" * 64
    store.save(TimelineUpdate(sample=_sample(completed_key, start, 1)))
    store.save(
        TimelineUpdate(
            finish=TimelineFinish(
                completed_key,
                (start + timedelta(hours=1)).isoformat(),
                "completed",
                "record-complete",
            )
        )
    )
    store.save(TimelineUpdate(sample=_sample(interrupted_key, start, 1)))
    store.save(
        TimelineUpdate(
            finish=TimelineFinish(
                interrupted_key,
                (start + timedelta(hours=1)).isoformat(),
                "interrupted",
                "record-incomplete",
            )
        )
    )
    before = path.read_bytes()
    timelines = read_completed_timelines(path)
    after = path.read_bytes()
    assert before == after
    assert len(timelines) == 1
    assert timelines[0].job.outcome == "completed"
    assert timelines[0].job.job_key == completed_key


def test_eta_replay_cli_prints_only_aggregate_metrics(monkeypatch, capsys):
    import kobra_osd

    monkeypatch.setattr(sys, "argv", ["kobra_osd.py", "--eta-replay"])
    monkeypatch.setattr(kobra_osd, "read_completed_timelines", lambda _path: ())
    kobra_osd.main()
    result = json.loads(capsys.readouterr().out)
    assert result["completed_jobs"] == 0
    assert result["coverage_percent"] is None
    assert "job_key" not in result
    assert "job_name" not in result
