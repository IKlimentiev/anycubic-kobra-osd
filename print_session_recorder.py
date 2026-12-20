"""UI-independent print history and telemetry timeline observation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from print_history import PrintHistoryTracker, PrintRecord
from telemetry_timeline import TelemetryTimelineTracker, TimelineUpdate


@dataclass(frozen=True)
class PrintSessionUpdate:
    """Persistence work produced by one normalized printer snapshot."""

    completed_record: PrintRecord | None
    checkpoint_update: bool
    checkpoint: dict[str, Any] | None
    timeline_updates: tuple[TimelineUpdate, ...]


class PrintSessionRecorder:
    """Share print-session recovery and sparse timeline logic across runtimes."""

    def __init__(
        self,
        history_tracker: PrintHistoryTracker,
        timeline_tracker: TelemetryTimelineTracker | None = None,
    ) -> None:
        self.history_tracker = history_tracker
        self.timeline_tracker = timeline_tracker or TelemetryTimelineTracker()

    def observe(
        self,
        snapshot: Any,
        *,
        usage_source: str,
        identity_scope: str,
        printer_scope: str,
        now: datetime | None = None,
    ) -> PrintSessionUpdate:
        """Observe one snapshot and return all history/timeline writes it caused."""
        completed_record = self.history_tracker.observe(
            snapshot,
            usage_source=usage_source,
            identity_scope=identity_scope,
            now=now,
        )
        timeline_updates: list[TimelineUpdate] = []
        recovery = self.history_tracker.take_timeline_recovery()
        if recovery is not None:
            timeline_key, started_at, resumed = recovery
            if resumed:
                self.timeline_tracker.restore_active(
                    snapshot,
                    printer_scope=printer_scope,
                    job_key=timeline_key,
                    started_at=started_at,
                )
            elif completed_record is not None:
                recovered_finish = self.timeline_tracker.finish_recovered_record(timeline_key, completed_record)
                if recovered_finish is not None:
                    timeline_updates.append(recovered_finish)

        if (
            completed_record is not None
            and completed_record.outcome == "interrupted"
            and recovery is None
            and self.timeline_tracker.job_key
        ):
            live_finish = self.timeline_tracker.finish_record(completed_record)
            if live_finish is not None:
                timeline_updates.append(live_finish)

        timeline_update = self.timeline_tracker.observe(
            snapshot,
            printer_scope=printer_scope,
            now=now,
            completed_record=completed_record,
        )
        if timeline_update is not None:
            timeline_updates.append(timeline_update)
        self.history_tracker.set_timeline_job_key(self.timeline_tracker.job_key)
        checkpoint_update, checkpoint = self.history_tracker.take_checkpoint_update()
        return PrintSessionUpdate(completed_record, checkpoint_update, checkpoint, tuple(timeline_updates))


def printer_storage_scope(args: Any) -> str:
    """Return the stable storage scope used by print and maintenance records."""
    mode = str(getattr(args, "mode", "lan"))
    if mode == "cloud":
        identity = getattr(args, "cloud_printer_id", None)
        identity = identity or getattr(args, "profile_id", "cloud:unselected")
        return f"cloud:{identity}"
    return str(getattr(args, "ip", "") or getattr(args, "profile_id", ""))


def timeline_printer_scope(args: Any, snapshot: Any | None = None) -> str:
    """Return the observed identity namespace used for hashed timeline keys."""
    mode = str(getattr(args, "mode", "lan"))
    if mode == "cloud":
        identity = getattr(args, "cloud_printer_id", None)
        identity = identity or getattr(snapshot, "printer_name", "") or getattr(snapshot, "model", "")
    else:
        identity = getattr(args, "ip", "") or getattr(snapshot, "ip", "")
        identity = identity or getattr(snapshot, "printer_name", "") or getattr(snapshot, "model", "")
    return f"{mode}:{identity}"


def assignment_provider_for(args: Any) -> Callable[[], dict[str, tuple[str, str]]]:
    """Build the lazy spool assignment lookup for this printer scope."""
    from spool_catalog import spool_assignment_snapshot

    scope = printer_storage_scope(args)
    return lambda: spool_assignment_snapshot(printer_key=scope)
