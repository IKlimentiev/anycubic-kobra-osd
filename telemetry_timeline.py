"""Bounded private storage for sparse, normalized print telemetry timelines."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from local_store import connect
from print_history import PrintHistoryTracker, PrintRecord, _timestamp_sort_value, history_path

LOGGER = logging.getLogger(__name__)
TIMELINE_SCHEMA_VERSION = 1
SAMPLE_INTERVAL_SECONDS = 30
MAX_TIMELINE_SAMPLES = 100_000
MAX_TIMELINE_MB = 64
MIN_TIMELINE_MB = 1
MAX_JOB_NAME = 160
MAX_PHASE = 40
MAX_ACE_BOXES = 8
DEFAULT_GAP_SECONDS = 45
_MISSING = {"", "—", "-", "none", "null", "n/a"}
_NUMBER = re.compile(r"^\s*([-+]?(?:\d+(?:[.,]\d*)?|[.,]\d+))")
_VALID_OUTCOMES = {"completed", "cancelled", "failed", "interrupted"}


def timeline_path() -> Path:
    """Return the dedicated database path beside the summary history."""
    return history_path().with_name("telemetry-timeline.sqlite3")


def _clean(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return "" if text.lower() in _MISSING else text[:limit]


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        text = str(value).strip()
        if not text or text.lower() in _MISSING:
            return None
        match = _NUMBER.match(text)
        if match is None:
            return None
        try:
            result = float(match.group(1).replace(",", "."))
        except ValueError:
            return None
    return result if math.isfinite(result) else None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="seconds")


def _valid_stamp(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _ace_conditions(snapshot: Any) -> tuple[tuple[float | None, float | None], ...]:
    boxes = tuple(getattr(snapshot, "ace_details", ()) or ())[:MAX_ACE_BOXES]
    result = tuple(
        (_number(getattr(box, "temperature", None)), _number(getattr(box, "humidity", None))) for box in boxes
    )
    return result if any(temperature is not None or humidity is not None for temperature, humidity in result) else ()


@dataclass(frozen=True)
class TelemetrySample:
    job_key: str
    job_name: str
    observed_at: str
    phase: str
    progress: float | None
    nozzle: float | None
    nozzle_target: float | None
    bed: float | None
    bed_target: float | None
    chamber: float | None
    chamber_target: float | None
    material_usage: float | None
    material_usage_unit: str
    ace_conditions: tuple[tuple[float | None, float | None], ...]


@dataclass(frozen=True)
class TimelineFinish:
    job_key: str
    ended_at: str
    outcome: str
    record_id: str


@dataclass(frozen=True)
class TimelineUpdate:
    sample: TelemetrySample | None = None
    finish: TimelineFinish | None = None


@dataclass(frozen=True)
class TelemetryJob:
    job_key: str
    job_name: str
    started_at: str
    last_seen_at: str
    ended_at: str | None
    outcome: str | None
    record_id: str | None


@dataclass(frozen=True)
class TelemetryTimeline:
    job: TelemetryJob
    samples: tuple[TelemetrySample, ...]


class TelemetryTimelineTracker:
    """Create sparse samples while a connected normalized job is active."""

    def __init__(self, *, sample_interval: int = SAMPLE_INTERVAL_SECONDS):
        self.sample_interval = max(1, int(sample_interval))
        self._job_key = ""
        self._identity = ""
        self._job_name = ""
        self._started_at = ""
        self._last_sample_at: datetime | None = None

    @property
    def job_key(self) -> str:
        return self._job_key

    def restore_active(self, snapshot: Any, *, printer_scope: str, job_key: str, started_at: str) -> bool:
        """Reconnect the in-memory sampler to a previously persisted timeline row."""
        if not re.fullmatch(r"[0-9a-f]{64}", job_key or ""):
            return False
        _printer, identity, job_name = PrintHistoryTracker._identity(snapshot)
        if not identity:
            return False
        self._job_key = job_key
        self._identity = identity
        self._job_name = job_name[:MAX_JOB_NAME]
        self._started_at = started_at
        self._last_sample_at = None
        return True

    def finish_record(self, record: PrintRecord) -> TimelineUpdate | None:
        """Link the current timeline to an observed completion or interruption."""
        if not self._job_key or not record.record_id:
            return None
        update = self.finish_recovered_record(self._job_key, record)
        self._reset()
        return update

    @staticmethod
    def finish_recovered_record(job_key: str, record: PrintRecord) -> TimelineUpdate | None:
        if not re.fullmatch(r"[0-9a-f]{64}", job_key or "") or not record.record_id:
            return None
        try:
            ended_at = _stamp(_utc(datetime.fromisoformat(record.completed_at)))
        except ValueError:
            return None
        return TimelineUpdate(finish=TimelineFinish(job_key, ended_at, record.outcome, record.record_id))

    def observe(
        self,
        snapshot: Any,
        *,
        printer_scope: str,
        now: datetime | None = None,
        completed_record: PrintRecord | None = None,
    ) -> TimelineUpdate | None:
        if not bool(getattr(snapshot, "connected", False)):
            return None
        observed = _utc(now or datetime.now(UTC))
        if PrintHistoryTracker._is_active(snapshot):
            _printer, identity, job_name = PrintHistoryTracker._identity(snapshot)
            if not identity:
                return None
            if identity != self._identity:
                self._begin(identity, job_name, printer_scope, observed)
            elif job_name and job_name != self._job_name:
                self._job_name = job_name[:MAX_JOB_NAME]
            if self._last_sample_at is not None:
                elapsed = (observed - self._last_sample_at).total_seconds()
                if elapsed < self.sample_interval:
                    return None
            self._last_sample_at = observed
            return TimelineUpdate(sample=self._sample(snapshot, observed))
        if completed_record is None or not self._job_key:
            return None
        finish_at = completed_record.completed_at
        try:
            finish_time = _utc(datetime.fromisoformat(finish_at))
        except ValueError:
            finish_time = observed
        update = TimelineUpdate(
            finish=TimelineFinish(
                self._job_key,
                _stamp(finish_time),
                completed_record.outcome,
                completed_record.record_id,
            )
        )
        self._reset()
        return update

    def _begin(self, identity: str, job_name: str, printer_scope: str, observed: datetime) -> None:
        started = _stamp(observed)
        material = json.dumps([printer_scope, identity, started], ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        self._job_key = hashlib.sha256(material).hexdigest()
        self._identity = identity
        self._job_name = job_name[:MAX_JOB_NAME]
        self._started_at = started
        self._last_sample_at = None

    def _sample(self, snapshot: Any, observed: datetime) -> TelemetrySample:
        return TelemetrySample(
            job_key=self._job_key,
            job_name=self._job_name,
            observed_at=_stamp(observed),
            phase=_clean(getattr(snapshot, "phase", ""), MAX_PHASE),
            progress=_bounded_progress(getattr(snapshot, "progress", None)),
            nozzle=_number(getattr(snapshot, "nozzle", None)),
            nozzle_target=_number(getattr(snapshot, "nozzle_target", None)),
            bed=_number(getattr(snapshot, "bed", None)),
            bed_target=_number(getattr(snapshot, "bed_target", None)),
            chamber=_number(getattr(snapshot, "chamber", None)),
            chamber_target=_number(getattr(snapshot, "chamber_target", None)),
            material_usage=_number(getattr(snapshot, "supplies_usage", None)),
            material_usage_unit=_clean(getattr(snapshot, "supplies_usage_unit", ""), 16),
            ace_conditions=_ace_conditions(snapshot),
        )

    def _reset(self) -> None:
        self._job_key = self._identity = self._job_name = self._started_at = ""
        self._last_sample_at = None


def _bounded_progress(value: Any) -> float | None:
    result = _number(value)
    if result is None:
        return None
    return max(0.0, min(100.0, result))


class TelemetryTimelineStore:
    """Private SQLite store with independent age, row, and database-size caps."""

    def __init__(self, path: Path | None = None, *, retention_days: int = 30, max_mb: int = 32):
        self.path = path or timeline_path()
        self.retention_days = _retention_days(retention_days)
        self.max_mb = _max_mb(max_mb)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.parent.chmod(0o700)
            with closing(connect(self.path)) as connection:
                if not _tables(connection):
                    connection.execute("PRAGMA auto_vacuum = INCREMENTAL")
                with connection:
                    _ensure_schema(connection)
                    _prune(connection, self.retention_days)
                self._fit_size(connection)
            self.path.chmod(0o600)
        except (OSError, sqlite3.DatabaseError):
            LOGGER.warning("Cannot initialize telemetry timeline database", exc_info=True)

    def save(self, update: TimelineUpdate) -> None:
        if update.sample is None and update.finish is None:
            return
        try:
            with closing(connect(self.path)) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                with connection:
                    _ensure_schema(connection)
                self._fit_size(connection)
                with connection:
                    self._set_page_limit(connection)
                    if update.sample is not None:
                        self._save_sample(connection, update.sample)
                    if update.finish is not None:
                        self._finish(connection, update.finish)
                    _prune(connection, self.retention_days)
            self.path.chmod(0o600)
        except (OSError, sqlite3.DatabaseError) as exc:
            LOGGER.warning("Cannot save telemetry timeline: %s", type(exc).__name__)

    def _save_sample(self, connection: sqlite3.Connection, sample: TelemetrySample) -> None:
        _ensure_room(connection)
        observed_at = _timestamp_sort_value(datetime.fromisoformat(sample.observed_at))
        connection.execute(
            "INSERT INTO telemetry_jobs(job_key, job_name, started_at, last_seen_at, ended_at, outcome, record_id) "
            "VALUES(?, ?, ?, ?, NULL, NULL, NULL) ON CONFLICT(job_key) DO UPDATE SET "
            "job_name = excluded.job_name, last_seen_at = MAX(telemetry_jobs.last_seen_at, excluded.last_seen_at)",
            (sample.job_key, sample.job_name, observed_at, observed_at),
        )
        connection.execute(
            "INSERT INTO telemetry_samples(job_key, observed_at, phase, progress, nozzle, nozzle_target, bed, "
            "bed_target, chamber, chamber_target, material_usage, material_usage_unit, ace_conditions_json) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(job_key, observed_at) DO UPDATE SET phase=excluded.phase, progress=excluded.progress, "
            "nozzle=excluded.nozzle, nozzle_target=excluded.nozzle_target, bed=excluded.bed, "
            "bed_target=excluded.bed_target, chamber=excluded.chamber, chamber_target=excluded.chamber_target, "
            "material_usage=excluded.material_usage, material_usage_unit=excluded.material_usage_unit, "
            "ace_conditions_json=excluded.ace_conditions_json",
            (
                sample.job_key,
                observed_at,
                sample.phase,
                sample.progress,
                sample.nozzle,
                sample.nozzle_target,
                sample.bed,
                sample.bed_target,
                sample.chamber,
                sample.chamber_target,
                sample.material_usage,
                sample.material_usage_unit,
                json.dumps(sample.ace_conditions, separators=(",", ":")) if sample.ace_conditions else None,
            ),
        )
        connection.execute(
            "DELETE FROM telemetry_samples WHERE rowid IN (SELECT rowid FROM telemetry_samples "
            "ORDER BY observed_at DESC, job_key DESC LIMIT -1 OFFSET ?)",
            (MAX_TIMELINE_SAMPLES,),
        )

    @staticmethod
    def _finish(connection: sqlite3.Connection, finish: TimelineFinish) -> None:
        if finish.outcome not in {"completed", "cancelled", "failed", "interrupted"} or not finish.record_id:
            return
        connection.execute(
            "UPDATE telemetry_jobs SET ended_at = ?, outcome = ?, record_id = ? WHERE job_key = ?",
            (finish.ended_at, finish.outcome, finish.record_id, finish.job_key),
        )

    def _set_page_limit(self, connection: sqlite3.Connection) -> None:
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        max_pages = max(1, self.max_mb * 1024 * 1024 // page_size)
        current = int(connection.execute("PRAGMA page_count").fetchone()[0])
        if current > max_pages:
            self._fit_size(connection)
            return
        connection.execute(f"PRAGMA max_page_count = {max_pages}")

    def _fit_size(self, connection: sqlite3.Connection) -> None:
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        max_pages = max(1, self.max_mb * 1024 * 1024 // page_size)
        current = int(connection.execute("PRAGMA page_count").fetchone()[0])
        attempts = 0
        while current > max_pages:
            sample_count = int(connection.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0])
            if sample_count == 0 or attempts >= 20:
                break
            with connection:
                _drop_oldest(connection, max(64, sample_count // 8))
            connection.execute("VACUUM")
            current = int(connection.execute("PRAGMA page_count").fetchone()[0])
            attempts += 1
        connection.execute(f"PRAGMA max_page_count = {max_pages}")

    def set_limits(self, *, retention_days: int, max_mb: int) -> None:
        self.retention_days = _retention_days(retention_days)
        self.max_mb = _max_mb(max_mb)
        try:
            with closing(connect(self.path)) as connection:
                with connection:
                    _ensure_schema(connection)
                    _prune(connection, self.retention_days)
                self._fit_size(connection)
        except (OSError, sqlite3.DatabaseError) as exc:
            LOGGER.warning("Cannot apply telemetry timeline limits: %s", type(exc).__name__)

    def clear(self) -> None:
        try:
            with closing(connect(self.path)) as connection:
                connection.execute("PRAGMA secure_delete = ON")
                with connection:
                    _ensure_schema(connection)
                    connection.execute("DELETE FROM telemetry_samples")
                    connection.execute("DELETE FROM telemetry_jobs")
                connection.execute("VACUUM")
        except (OSError, sqlite3.DatabaseError) as exc:
            LOGGER.warning("Cannot clear telemetry timeline: %s", type(exc).__name__)

    def sampled_record_ids(self, record_ids: Iterable[str]) -> set[str]:
        identifiers = tuple(dict.fromkeys(str(value) for value in record_ids if value))
        if not identifiers or not self.path.exists():
            return set()
        placeholders = ",".join("?" for _ in identifiers)
        try:
            with closing(sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True)) as connection:
                rows = connection.execute(
                    f"SELECT DISTINCT j.record_id FROM telemetry_jobs j JOIN telemetry_samples s "
                    f"ON s.job_key = j.job_key WHERE j.record_id IN ({placeholders})",
                    identifiers,
                ).fetchall()
            return {str(row[0]) for row in rows if row[0]}
        except sqlite3.DatabaseError as exc:
            LOGGER.warning("Cannot read telemetry timeline index: %s", type(exc).__name__)
            return set()

    def for_record(self, record_id: str) -> TelemetryTimeline | None:
        if not self.path.exists() or not record_id:
            return None
        try:
            with closing(sqlite3.connect(f"file:{self.path.resolve().as_posix()}?mode=ro", uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                job_row = connection.execute(
                    "SELECT job_key, job_name, started_at, last_seen_at, ended_at, outcome, record_id "
                    "FROM telemetry_jobs WHERE record_id = ?",
                    (record_id,),
                ).fetchone()
                if job_row is None:
                    return None
                sample_rows = connection.execute(
                    "SELECT job_key, observed_at, phase, progress, nozzle, nozzle_target, bed, bed_target, "
                    "chamber, chamber_target, material_usage, material_usage_unit, ace_conditions_json "
                    "FROM telemetry_samples WHERE job_key = ? ORDER BY observed_at",
                    (job_row["job_key"],),
                ).fetchall()
            job = TelemetryJob(**dict(job_row))
            samples = tuple(_sample_from_row(row) for row in sample_rows)
            return TelemetryTimeline(job, samples)
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError, json.JSONDecodeError) as exc:
            LOGGER.warning("Cannot load telemetry timeline: %s", type(exc).__name__)
            return None

    def completed_timelines(self, *, limit: int = 1000) -> tuple[TelemetryTimeline, ...]:
        """Read recent completed timelines without opening the database for writes."""
        return read_completed_timelines(self.path, limit=limit)


def read_completed_timelines(path: Path | None = None, *, limit: int = 1000) -> tuple[TelemetryTimeline, ...]:
    """Read-only timeline access for offline replay and aggregate analysis."""
    database_path = path or timeline_path()
    if not database_path.exists():
        return ()
    try:
        maximum = max(1, min(10_000, int(limit)))
        with closing(sqlite3.connect(f"file:{database_path.resolve().as_posix()}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            jobs = connection.execute(
                "SELECT job_key, job_name, started_at, last_seen_at, ended_at, outcome, record_id "
                "FROM telemetry_jobs WHERE outcome = 'completed' AND ended_at IS NOT NULL "
                "ORDER BY ended_at DESC, job_key LIMIT ?",
                (maximum,),
            ).fetchall()
            result: list[TelemetryTimeline] = []
            for row in jobs:
                samples = connection.execute(
                    "SELECT job_key, observed_at, phase, progress, nozzle, nozzle_target, bed, bed_target, "
                    "chamber, chamber_target, material_usage, material_usage_unit, ace_conditions_json "
                    "FROM telemetry_samples WHERE job_key = ? ORDER BY observed_at",
                    (row["job_key"],),
                ).fetchall()
                result.append(
                    TelemetryTimeline(
                        TelemetryJob(**dict(row)),
                        tuple(_sample_from_row(sample) for sample in samples),
                    )
                )
        return tuple(result)
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError, json.JSONDecodeError) as exc:
        LOGGER.warning("Cannot read completed telemetry timelines: %s", type(exc).__name__)
        return ()


def _sample_from_row(row: sqlite3.Row) -> TelemetrySample:
    conditions = json.loads(row["ace_conditions_json"]) if row["ace_conditions_json"] else []
    return TelemetrySample(
        job_key=row["job_key"],
        job_name="",
        observed_at=row["observed_at"],
        phase=row["phase"],
        progress=row["progress"],
        nozzle=row["nozzle"],
        nozzle_target=row["nozzle_target"],
        bed=row["bed"],
        bed_target=row["bed_target"],
        chamber=row["chamber"],
        chamber_target=row["chamber_target"],
        material_usage=row["material_usage"],
        material_usage_unit=row["material_usage_unit"],
        ace_conditions=tuple(tuple(value for value in pair) for pair in conditions),
    )


def split_series(
    samples: Iterable[TelemetrySample], field: str, *, max_gap_seconds: int = DEFAULT_GAP_SECONDS
) -> tuple[tuple[tuple[datetime, float], ...], ...]:
    """Return dated line segments; missing values and long gaps break a line."""
    segments: list[list[tuple[datetime, float]]] = []
    current: list[tuple[datetime, float]] = []
    previous: datetime | None = None

    def sort_key(sample: TelemetrySample) -> datetime:
        try:
            return _utc(datetime.fromisoformat(sample.observed_at))
        except ValueError:
            return datetime.min.replace(tzinfo=UTC)

    for sample in sorted(samples, key=sort_key):
        value = getattr(sample, field, None)
        try:
            timestamp = _utc(datetime.fromisoformat(sample.observed_at))
        except ValueError:
            value = None
            timestamp = None
        numeric = _number(value)
        if timestamp is None or numeric is None:
            if current:
                segments.append(current)
                current = []
            previous = timestamp
            continue
        if previous is not None and (timestamp - previous).total_seconds() > max_gap_seconds:
            if current:
                segments.append(current)
            current = []
        current.append((timestamp, numeric))
        previous = timestamp
    if current:
        segments.append(current)
    return tuple(tuple(segment) for segment in segments)


def timeline_statistics(timeline: TelemetryTimeline) -> dict[str, Any]:
    samples = timeline.samples
    metrics = ("nozzle", "bed", "chamber", "progress")
    coverage = {
        field: round(sum(getattr(sample, field) is not None for sample in samples) * 100 / len(samples))
        if samples
        else 0
        for field in metrics
    }
    peaks = {
        field: max((getattr(sample, field) for sample in samples if getattr(sample, field) is not None), default=None)
        for field in ("nozzle", "bed", "chamber")
    }
    gaps = 0
    paused_samples = 0
    observed_pause_seconds = 0
    for left, right in zip(samples, samples[1:]):
        try:
            delta = (
                _utc(datetime.fromisoformat(right.observed_at)) - _utc(datetime.fromisoformat(left.observed_at))
            ).total_seconds()
        except ValueError:
            continue
        if delta > DEFAULT_GAP_SECONDS:
            gaps += 1
        if _is_paused(left.phase):
            paused_samples += 1
            if 0 < delta <= DEFAULT_GAP_SECONDS:
                observed_pause_seconds += int(delta)
    if samples and _is_paused(samples[-1].phase):
        paused_samples += 1
    ace_temperatures = [
        condition[0] for sample in samples for condition in sample.ace_conditions if condition[0] is not None
    ]
    ace_humidity = [
        condition[1] for sample in samples for condition in sample.ace_conditions if condition[1] is not None
    ]
    last_usage = next((sample for sample in reversed(samples) if sample.material_usage is not None), None)
    return {
        "sample_count": len(samples),
        "coverage": coverage,
        "peaks": peaks,
        "gap_count": gaps,
        "paused_samples": paused_samples,
        "observed_pause_seconds": observed_pause_seconds,
        "ace_temperature_peak": max(ace_temperatures, default=None),
        "ace_humidity_peak": max(ace_humidity, default=None),
        "last_material_usage": last_usage.material_usage if last_usage is not None else None,
        "last_material_usage_unit": last_usage.material_usage_unit if last_usage is not None else "",
    }


def _is_paused(phase: str) -> bool:
    return "pause" in str(phase).casefold()


def validate_timeline_database(path: Path) -> None:
    """Validate timeline schema, indexes, bounds, and canonical normalized rows."""
    try:
        with closing(sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=5)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("timeline database failed integrity_check")
            tables = _tables(connection)
            if tables != {"telemetry_jobs", "telemetry_samples", "timeline_meta"}:
                raise ValueError("timeline database has an unsupported table set")
            meta = dict(connection.execute("SELECT key, value FROM timeline_meta").fetchall())
            if meta.get("timeline_schema_version") != str(TIMELINE_SCHEMA_VERSION):
                raise ValueError("timeline database has an unsupported schema version")
            job_columns = {row[1] for row in connection.execute("PRAGMA table_info(telemetry_jobs)")}
            sample_columns = {row[1] for row in connection.execute("PRAGMA table_info(telemetry_samples)")}
            if job_columns != {"job_key", "job_name", "started_at", "last_seen_at", "ended_at", "outcome", "record_id"}:
                raise ValueError("timeline job table has an unsupported schema")
            expected_samples = {
                "job_key",
                "observed_at",
                "phase",
                "progress",
                "nozzle",
                "nozzle_target",
                "bed",
                "bed_target",
                "chamber",
                "chamber_target",
                "material_usage",
                "material_usage_unit",
                "ace_conditions_json",
            }
            if sample_columns != expected_samples:
                raise ValueError("timeline sample table has an unsupported schema")
            indexes = {row[1] for row in connection.execute("PRAGMA index_list(telemetry_samples)")}
            if not {"telemetry_samples_observed_at", "telemetry_samples_job_time"}.issubset(indexes):
                raise ValueError("timeline database is missing indexes")
            jobs = connection.execute(
                "SELECT job_key, job_name, started_at, last_seen_at, ended_at, outcome, record_id FROM telemetry_jobs"
            ).fetchall()
            if len(jobs) > MAX_TIMELINE_SAMPLES:
                raise ValueError("timeline database has too many jobs")
            for key, name, started, seen, ended, outcome, record_id in jobs:
                if (
                    not isinstance(key, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", key)
                    or not isinstance(name, str)
                    or len(name) > MAX_JOB_NAME
                    or not _valid_stamp(started)
                    or not _valid_stamp(seen)
                    or (ended is not None and not _valid_stamp(ended))
                    or (outcome is not None and outcome not in _VALID_OUTCOMES)
                    or (record_id is not None and (not isinstance(record_id, str) or not record_id))
                ):
                    raise ValueError("timeline database contains an invalid job")
            rows = connection.execute(
                "SELECT job_key, observed_at, phase, progress, nozzle, nozzle_target, bed, bed_target, chamber, "
                "chamber_target, material_usage, material_usage_unit, ace_conditions_json FROM telemetry_samples"
            ).fetchall()
            if len(rows) > MAX_TIMELINE_SAMPLES:
                raise ValueError("timeline database has too many samples")
            for row in rows:
                key, stamp, phase, progress, *rest = row
                if (
                    not re.fullmatch(r"[0-9a-f]{64}", key)
                    or not _valid_stamp(stamp)
                    or not isinstance(phase, str)
                    or len(phase) > MAX_PHASE
                ):
                    raise ValueError("timeline database contains an invalid sample")
                values = [progress, *rest[:7]]
                if any(
                    value is not None and (not isinstance(value, (float, int)) or not math.isfinite(value))
                    for value in values
                ):
                    raise ValueError("timeline database contains a non-finite value")
                if progress is not None and not 0 <= progress <= 100:
                    raise ValueError("timeline progress is outside its supported range")
                unit = rest[7]
                ace_json = rest[8]
                if not isinstance(unit, str) or len(unit) > 16:
                    raise ValueError("timeline material unit is invalid")
                if ace_json is not None:
                    ace = json.loads(ace_json)
                    if (
                        not isinstance(ace, list)
                        or len(ace) > MAX_ACE_BOXES
                        or any(
                            not isinstance(pair, list)
                            or len(pair) != 2
                            or any(
                                value is not None and (not isinstance(value, (int, float)) or not math.isfinite(value))
                                for value in pair
                            )
                            for pair in ace
                        )
                    ):
                        raise ValueError("timeline ACE conditions are invalid")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("timeline database has orphaned samples")
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError, json.JSONDecodeError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("timeline database"):
            raise
        raise ValueError("timeline database is invalid") from exc


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS timeline_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS telemetry_jobs("
        "job_key TEXT PRIMARY KEY, job_name TEXT NOT NULL, started_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, "
        "ended_at TEXT, outcome TEXT, record_id TEXT UNIQUE)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS telemetry_samples("
        "job_key TEXT NOT NULL REFERENCES telemetry_jobs(job_key) ON DELETE CASCADE, observed_at TEXT NOT NULL, "
        "phase TEXT NOT NULL, progress REAL, nozzle REAL, nozzle_target REAL, bed REAL, bed_target REAL, chamber REAL, "
        "chamber_target REAL, material_usage REAL, material_usage_unit TEXT NOT NULL, ace_conditions_json TEXT, "
        "PRIMARY KEY(job_key, observed_at))"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS telemetry_samples_observed_at ON telemetry_samples(observed_at)")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS telemetry_samples_job_time ON telemetry_samples(job_key, observed_at)"
    )
    connection.execute(
        "INSERT INTO timeline_meta(key, value) VALUES('timeline_schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(TIMELINE_SCHEMA_VERSION),),
    )


def _prune(connection: sqlite3.Connection, retention_days: int) -> None:
    if retention_days > 0:
        cutoff = _timestamp_sort_value(datetime.now(UTC) - timedelta(days=retention_days))
        connection.execute("DELETE FROM telemetry_samples WHERE observed_at < ?", (cutoff,))
    connection.execute(
        "DELETE FROM telemetry_samples WHERE rowid IN (SELECT rowid FROM telemetry_samples "
        "ORDER BY observed_at DESC, job_key DESC LIMIT -1 OFFSET ?)",
        (MAX_TIMELINE_SAMPLES,),
    )
    connection.execute(
        "DELETE FROM telemetry_jobs WHERE job_key NOT IN (SELECT DISTINCT job_key FROM telemetry_samples) "
        "AND ended_at IS NOT NULL"
    )


def _drop_oldest(connection: sqlite3.Connection, count: int) -> None:
    connection.execute(
        "DELETE FROM telemetry_samples WHERE rowid IN (SELECT rowid FROM telemetry_samples "
        "ORDER BY observed_at ASC, job_key ASC LIMIT ?)",
        (max(1, count),),
    )
    connection.execute(
        "DELETE FROM telemetry_jobs WHERE job_key NOT IN (SELECT DISTINCT job_key FROM telemetry_samples) "
        "AND ended_at IS NOT NULL"
    )


def _ensure_room(connection: sqlite3.Connection) -> None:
    page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
    max_count = int(connection.execute("PRAGMA max_page_count").fetchone()[0])
    free_count = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
    if page_count >= max_count and free_count < 4:
        sample_count = int(connection.execute("SELECT COUNT(*) FROM telemetry_samples").fetchone()[0])
        _drop_oldest(connection, min(sample_count, max(64, sample_count // 20)))


def _retention_days(value: Any) -> int:
    result = int(value)
    if result not in {0, 7, 30, 90, 365}:
        raise ValueError("timeline retention must be 0, 7, 30, 90, or 365 days")
    return result


def _max_mb(value: Any) -> int:
    result = int(value)
    if not MIN_TIMELINE_MB <= result <= MAX_TIMELINE_MB:
        raise ValueError(f"timeline database limit must be from {MIN_TIMELINE_MB} to {MAX_TIMELINE_MB} MB")
    return result
