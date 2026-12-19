"""Conservative, local-only remaining-time estimates from observed progress."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
import math
import re
from statistics import median
from typing import Any, Iterable

from domain import progress_value


_MISSING = {"", "—", "-", "none", "null", "n/a"}
_LAYER = re.compile(r"^\s*(\d+)(?:\s*/\s*\d+)?")
_PREPARING_PHASES = {
    "bed_leveling",
    "calibrating",
    "checking",
    "downloading",
    "flow_calibration",
    "heating",
    "homing",
    "preheating",
    "preparing",
    "slicing",
}
_TERMINAL_PHASES = {"cancelled", "canceled", "failed", "finished", "completed", "stopped"}


@dataclass(frozen=True)
class EtaEstimate:
    """One visible ETA state; numeric values are absent when evidence is weak."""

    state: str = "unavailable"
    expected_seconds: int | None = None
    minimum_seconds: int | None = None
    maximum_seconds: int | None = None
    confidence: str = "none"


@dataclass(frozen=True)
class EtaReplayMetrics:
    completed_jobs: int
    eligible_samples: int
    estimated_samples: int
    coverage_percent: float | None
    mean_absolute_error_minutes: float | None
    median_absolute_percentage_error: float | None

    def as_dict(self) -> dict[str, int | float | None]:
        return {
            "completed_jobs": self.completed_jobs,
            "eligible_samples": self.eligible_samples,
            "estimated_samples": self.estimated_samples,
            "coverage_percent": self.coverage_percent,
            "mean_absolute_error_minutes": self.mean_absolute_error_minutes,
            "median_absolute_percentage_error": self.median_absolute_percentage_error,
        }


@dataclass(frozen=True)
class _ProgressPoint:
    at: float
    progress: float
    phase: str
    layer: int | None


@dataclass(frozen=True)
class _ReplaySnapshot:
    connected: bool
    task_id: str
    job: str
    phase: str
    progress: float | None
    layers: str = "—"


def _text(snapshot: Any, name: str) -> str:
    value = getattr(snapshot, name, "")
    if not isinstance(value, (str, int, float)):
        return ""
    result = " ".join(str(value).split())
    return "" if result.casefold() in _MISSING else result


def _phase(snapshot: Any) -> str:
    value = _text(snapshot, "phase") or _text(snapshot, "raw_phase")
    if not value:
        status = _text(snapshot, "status").casefold()
        value = {
            "печать": "printing",
            "printing": "printing",
            "пауза": "paused",
            "pause": "paused",
            "paused": "paused",
        }.get(status, "")
    normalized = value.casefold().replace("-", "_").replace(" ", "_")
    return {
        "print": "printing",
        "resumed": "printing",
        "resuming": "printing",
        "pause": "paused",
    }.get(normalized, normalized)


def _layer(snapshot: Any) -> int | None:
    match = _LAYER.match(_text(snapshot, "layers"))
    return int(match.group(1)) if match is not None else None


def _signature(snapshot: Any) -> str:
    task_id = _text(snapshot, "task_id")
    job = _text(snapshot, "job")
    if task_id:
        return f"task:{task_id}"
    return f"job:{job}" if job else ""


class ProgressEtaEstimator:
    """Estimate remaining print time without treating pauses as print speed."""

    MIN_SEGMENTS = 3
    MIN_PROGRESS_SPAN = 1.0
    MIN_PRINT_SECONDS = 45.0
    MAX_POINTS = 360

    def __init__(self) -> None:
        self._points: deque[_ProgressPoint] = deque(maxlen=self.MAX_POINTS)
        self._signature = ""
        self._last_advance_at: float | None = None
        self._layer: int | None = None
        self._layer_changed_at: float | None = None
        self._pause_started_at: float | None = None

    def reset(self) -> None:
        self._points.clear()
        self._signature = ""
        self._last_advance_at = None
        self._layer = None
        self._layer_changed_at = None
        self._pause_started_at = None

    def observe(self, snapshot: Any, *, now: float, fresh: bool, poll_interval: float = 15.0) -> None:
        """Add a fresh normalized snapshot; repeated or stale progress is ignored."""
        if snapshot is None or not bool(getattr(snapshot, "connected", False)):
            return
        phase = _phase(snapshot)
        if phase in _TERMINAL_PHASES:
            self.reset()
            return
        if not fresh:
            return
        signature = _signature(snapshot)
        progress = progress_value(getattr(snapshot, "progress", None))
        if not signature or progress is None:
            return
        if self._signature and signature != self._signature:
            self.reset()
        self._signature = signature

        layer = _layer(snapshot)
        if self._layer is not None and layer is not None and layer != self._layer:
            self._layer_changed_at = now
        if layer is not None:
            self._layer = layer

        if self._points and now - self._points[-1].at > max(120.0, poll_interval * 4.0):
            self._points.clear()
            self._last_advance_at = None

        if self._points and progress < self._points[-1].progress - 2.0:
            self._points.clear()
            self._last_advance_at = None
        previous = self._points[-1] if self._points else None
        minimum_interval = max(3.0, min(10.0, poll_interval * 0.5))
        phase_changed = previous is not None and previous.phase != phase
        if previous is not None and now - previous.at < minimum_interval and not phase_changed:
            return
        if previous is not None and now <= previous.at:
            return
        if phase == "paused":
            if previous is None or previous.phase != "paused":
                self._pause_started_at = now
        else:
            self._pause_started_at = None
        if phase == "printing" and (previous is None or progress - previous.progress > 0.02):
            self._last_advance_at = now
        elif self._last_advance_at is None:
            self._last_advance_at = now
        self._points.append(_ProgressPoint(now, progress, phase, layer))

    def estimate(
        self,
        snapshot: Any,
        *,
        now: float,
        fresh: bool,
        poll_interval: float = 15.0,
    ) -> EtaEstimate:
        """Return a range only while recent progress supports a useful rate."""
        if snapshot is None or not bool(getattr(snapshot, "connected", False)) or not fresh:
            return EtaEstimate()
        phase = _phase(snapshot)
        if phase in _PREPARING_PHASES:
            return EtaEstimate(state="preparing")
        if phase in _TERMINAL_PHASES:
            return EtaEstimate()
        progress = progress_value(getattr(snapshot, "progress", None))
        if phase == "paused":
            base = self._numeric_estimate(progress, poll_interval=poll_interval)
            if base is None:
                return EtaEstimate(state="paused")
            if self._pause_started_at is not None:
                base = (base[0] + max(0.0, now - self._pause_started_at), base[1], base[2])
            return self._with_range(base, state="paused", minimum_half_width=0.4)
        if phase != "printing" or progress is None:
            return EtaEstimate()
        if self._layer_changed_at is not None:
            settle_seconds = max(10.0, min(30.0, poll_interval * 0.75))
            if now - self._layer_changed_at < settle_seconds:
                return EtaEstimate(state="adjusting")
        stale_progress_seconds = max(90.0, poll_interval * 3.0)
        if self._last_advance_at is not None and now - self._last_advance_at >= stale_progress_seconds:
            return EtaEstimate(state="no_progress")
        base = self._numeric_estimate(progress, poll_interval=poll_interval)
        if base is None:
            return EtaEstimate(state="warming_up")
        seconds, uncertainty, sample_count = base
        state = "ready" if sample_count >= 5 and uncertainty <= 0.2 else "low_confidence"
        return self._with_range(base, state=state, minimum_half_width=0.15)

    def _segments(self, *, poll_interval: float) -> list[tuple[float, float]]:
        points = tuple(self._points)
        gap_limit = max(120.0, poll_interval * 4.0)
        segments: list[tuple[float, float]] = []
        for left, right in zip(points, points[1:]):
            elapsed = right.at - left.at
            delta = right.progress - left.progress
            if (
                left.phase == right.phase == "printing"
                and left.layer == right.layer
                and (self._layer is None or left.layer == self._layer)
                and 0 < elapsed <= gap_limit
                and 0.02 < delta <= 20.0
            ):
                segments.append((elapsed, delta))
        return segments[-8:]

    def _numeric_estimate(self, progress: float | None, *, poll_interval: float) -> tuple[float, float, int] | None:
        if progress is None or progress >= 99.5:
            return None
        segments = self._segments(poll_interval=poll_interval)
        if len(segments) < self.MIN_SEGMENTS:
            return None
        active_seconds = sum(elapsed for elapsed, _delta in segments)
        progress_span = sum(delta for _elapsed, delta in segments)
        if active_seconds < self.MIN_PRINT_SECONDS or progress_span < self.MIN_PROGRESS_SPAN:
            return None
        rates = [delta / elapsed for elapsed, delta in segments]
        rate = median(rates)
        if not math.isfinite(rate) or rate <= 0:
            return None
        deviations = [abs(value - rate) for value in rates]
        uncertainty = median(deviations) / rate
        if uncertainty > 0.75:
            return None
        if len(rates) >= 5:
            prior_rate = median(rates[-5:-2])
            recent_rate = median(rates[-2:])
            if prior_rate > 0 and (recent_rate / prior_rate > 1.8 or recent_rate / prior_rate < 0.5):
                return None
        seconds = (100.0 - progress) / rate
        if not math.isfinite(seconds) or not 60 <= seconds <= 30 * 24 * 3600:
            return None
        return seconds, uncertainty, len(rates)

    @staticmethod
    def _with_range(estimate: tuple[float, float, int], *, state: str, minimum_half_width: float) -> EtaEstimate:
        seconds, uncertainty, _sample_count = estimate
        half_width = min(0.55, max(minimum_half_width, uncertainty * 2.0))
        return EtaEstimate(
            state=state,
            expected_seconds=round(seconds),
            minimum_seconds=max(0, round(seconds * (1.0 - half_width))),
            maximum_seconds=round(seconds * (1.0 + half_width)),
            confidence="low" if state in {"low_confidence", "paused"} else "high",
        )


def replay_completed_timelines(timelines: Iterable[Any]) -> EtaReplayMetrics:
    """Measure ETA coverage/error on completed timelines without returning job data."""
    completed = 0
    eligible = 0
    errors_seconds: list[float] = []
    percentage_errors: list[float] = []
    for timeline in timelines:
        job = timeline.job
        if job.outcome != "completed" or not job.ended_at:
            continue
        try:
            ended_at = datetime.fromisoformat(job.ended_at)
            if ended_at.tzinfo is None:
                ended_at = ended_at.replace(tzinfo=UTC)
            end_timestamp = ended_at.timestamp()
        except (TypeError, ValueError, OverflowError):
            continue
        completed += 1
        estimator = ProgressEtaEstimator()
        for sample in timeline.samples:
            try:
                at = datetime.fromisoformat(sample.observed_at)
                if at.tzinfo is None:
                    at = at.replace(tzinfo=UTC)
                observed_at = at.timestamp()
            except (TypeError, ValueError, OverflowError):
                continue
            phase = str(sample.phase or "").casefold().replace("-", "_").replace(" ", "_")
            progress = progress_value(sample.progress)
            eligible_sample = phase == "printing" and progress is not None and 5 <= progress <= 95
            snapshot = _ReplaySnapshot(True, job.job_key, "replay", phase, progress)
            estimator.observe(snapshot, now=observed_at, fresh=True, poll_interval=30.0)
            estimate = estimator.estimate(snapshot, now=observed_at, fresh=True, poll_interval=30.0)
            actual_remaining = end_timestamp - observed_at
            if not eligible_sample or actual_remaining <= 0:
                continue
            eligible += 1
            if estimate.expected_seconds is None:
                continue
            error = abs(estimate.expected_seconds - actual_remaining)
            errors_seconds.append(error)
            percentage_errors.append(error / actual_remaining)
    estimated = len(errors_seconds)
    return EtaReplayMetrics(
        completed_jobs=completed,
        eligible_samples=eligible,
        estimated_samples=estimated,
        coverage_percent=round(estimated * 100 / eligible, 1) if eligible else None,
        mean_absolute_error_minutes=round(sum(errors_seconds) / estimated / 60, 2) if estimated else None,
        median_absolute_percentage_error=round(median(percentage_errors), 3) if percentage_errors else None,
    )
