"""Headless owner of printer telemetry connections and print history."""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import logging
from queue import Empty, SimpleQueue
import sqlite3
import signal
import threading
import time
from typing import Any, Callable

from collector_ipc import CollectorSnapshotServer, collector_socket_path
from config import config_from_mapping, load_settings
from domain_models import Snapshot
from home_assistant_energy import (
    EnergyResult,
    HomeAssistantEnergyMonitor,
    config_from_values as energy_config_from_values,
)
from maintenance import observe_print
from print_history import PrintHistoryStore, PrintHistoryTracker, history_path
from print_session_recorder import (
    PrintSessionRecorder,
    assignment_provider_for,
    printer_storage_scope,
    timeline_printer_scope,
)
from printer_profiles import RuntimePrinterProfile, build_runtime_profiles, load_saved_printer_profiles
from printer_session import PrinterSession
from spool_catalog import annotate_material_cost
from telemetry_runtime import configure_telemetry_runtime
from telemetry_timeline import TelemetryTimelineStore, timeline_path as default_timeline_path
from worker_runtime import WorkerState

LOGGER = logging.getLogger(__name__)
PROFILE_RETRY_SECONDS = 3.0


def _missing_snapshot(reason: str) -> Snapshot:
    return Snapshot(status="Нет связи", error=reason)


class ProfileCollector:
    """Collect, persist, and publish one printer profile's normalized snapshots."""

    def __init__(
        self,
        profile: RuntimePrinterProfile,
        *,
        monitor_factory: Callable[..., Any] | None = None,
        enable_energy: bool = True,
    ) -> None:
        self.profile = profile
        self.args = profile.args
        self.profile_id = profile.profile_id
        self.args.backend = "direct"
        self.args.camera = False
        self.history_path = profile.history_path or history_path()
        self.history_store = PrintHistoryStore(
            path=self.history_path,
            retention_days=getattr(self.args, "history_retention_days", 180),
        )
        self.timeline_path = (
            self.history_path.parent / "telemetry-timeline.sqlite3"
            if profile.history_path is not None
            else default_timeline_path()
        )
        self.timeline_store = TelemetryTimelineStore(
            path=self.timeline_path,
            retention_days=getattr(self.args, "telemetry_retention_days", 30),
            max_mb=getattr(self.args, "telemetry_max_mb", 32),
        )
        tracker = PrintHistoryTracker(
            assignment_provider=assignment_provider_for(self.args),
            checkpoint=self.history_store.active_session_checkpoint(),
        )
        self.recorder = PrintSessionRecorder(tracker)
        self.server = CollectorSnapshotServer(
            collector_socket_path(self.profile_id),
            self._handle_client_request,
            self._handle_printer_command if str(getattr(self.args, "mode", "lan")) == "lan" else None,
        )
        self._stop = threading.Event()
        self._write_lock = threading.RLock()
        self._history_revision = 0
        self._energy_updates: SimpleQueue[EnergyResult] = SimpleQueue()
        self._energy_config = energy_config_from_values(self.args) if enable_energy else None
        self._energy_monitor = HomeAssistantEnergyMonitor(self._energy_updates) if self._energy_config else None
        self._energy_capture_sessions: set[str] = set()
        self._latest: Snapshot | None = None
        self._latest_received_monotonic = 0.0
        self._latest_generation = 0
        self._last_command_generation: int | None = None
        self._printer_command_lock = threading.Lock()
        self._server_started = False
        self._retry_thread: threading.Thread | None = None
        kwargs: dict[str, Any] = {}
        if monitor_factory is not None:
            kwargs["monitor_factory"] = monitor_factory
        self.session = PrinterSession(
            self.args,
            self._observe,
            lambda _frame: None,
            _missing_snapshot,
            acquire_collector_lock=True,
            **kwargs,
        )

    def _handle_client_request(self, action: str) -> bool:
        if action != "camera_start" or str(getattr(self.args, "mode", "lan")) != "lan":
            return False
        monitor = self.session.monitor
        request_camera_start = getattr(monitor, "request_camera_start", None)
        if not callable(request_camera_start):
            return False
        return bool(request_camera_start())

    def _handle_printer_command(self, action: str, options: dict[str, int]) -> str:
        """Use the collector's existing LAN monitor for a confirmed GUI action."""
        if str(getattr(self.args, "mode", "lan")) != "lan":
            raise RuntimeError("LAN printer controls are unavailable")
        if not self._printer_command_lock.acquire(blocking=False):
            raise RuntimeError("Another printer command is pending")
        try:
            with self._write_lock:
                snapshot = self._latest
                received_at = self._latest_received_monotonic
                generation = self._latest_generation
                last_command_generation = self._last_command_generation
            if snapshot is None or not snapshot.connected:
                raise RuntimeError("Printer status is unavailable")
            try:
                poll = float(getattr(self.args, "poll", 5))
            except (TypeError, ValueError, OverflowError):
                poll = 5.0
            stale_after = max(10.0, poll * 2) if poll > 0 else 10.0
            if received_at <= 0 or time.monotonic() - received_at > stale_after:
                raise RuntimeError("Printer status is stale")
            if last_command_generation is not None and generation <= last_command_generation:
                raise RuntimeError("Waiting for a new printer status before another command")
            monitor = self.session.monitor
            command = getattr(monitor, "command", None)
            if not callable(command):
                raise RuntimeError("LAN printer connection is unavailable")
            future = command(action, **options)
            with self._write_lock:
                self._last_command_generation = generation
            return str(future.result(timeout=10) or "")
        finally:
            self._printer_command_lock.release()

    @property
    def latest_snapshot(self) -> Snapshot | None:
        with self._write_lock:
            return self._latest

    def start(self) -> None:
        if not self._start_server():
            return
        started = self.session.start()
        if started or self.session.state is WorkerState.WAITING_CONFIG:
            return
        LOGGER.warning("Profile %s is already monitored; collector will retry ownership", self.profile_id)
        self._retry_thread = threading.Thread(target=self._retry_start, name="kobra-collector-retry", daemon=True)
        self._retry_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._retry_thread is not None and self._retry_thread is not threading.current_thread():
            self._retry_thread.join(timeout=PROFILE_RETRY_SECONDS + 1)
        self.session.stop(timeout=12)
        if self._energy_monitor is not None:
            self._energy_monitor.close()
            with self._write_lock:
                self._drain_energy_updates()
        if self._server_started:
            self.server.close()
            self._server_started = False

    def _retry_start(self) -> None:
        while not self._stop.wait(PROFILE_RETRY_SECONDS):
            if self.session.start() or self.session.state is WorkerState.WAITING_CONFIG:
                return

    def _start_server(self) -> bool:
        if self._server_started:
            return True
        try:
            self.server.start()
        except (OSError, RuntimeError) as exc:
            LOGGER.error("Cannot expose collector for profile %s (%s)", self.profile_id, type(exc).__name__)
            return False
        self._server_started = True
        latest = self.latest_snapshot
        if latest is not None:
            self.server.publish(latest)
        LOGGER.info("Collector IPC ready for profile %s", self.profile_id)
        return True

    def _observe(self, snapshot: Snapshot) -> None:
        received_at = time.monotonic()
        with self._write_lock:
            scope = printer_storage_scope(self.args)
            timeline_scope = timeline_printer_scope(self.args, snapshot)
            previous_energy_session = self.recorder.history_tracker.active_session_id
            update = self.recorder.observe(
                snapshot,
                usage_source=str(getattr(self.args, "mode", "lan")),
                identity_scope=timeline_scope,
                printer_scope=timeline_scope,
            )
            record = update.completed_record
            energy_start_session = self.recorder.history_tracker.take_energy_start_transition()
            if record is not None and previous_energy_session in self._energy_capture_sessions:
                self._energy_capture_sessions.discard(previous_energy_session)
                record = replace(record, energy_tracking_enabled=True)
                if self._energy_monitor is not None:
                    if record.outcome == "interrupted":
                        self._energy_monitor.cancel(previous_energy_session)
                    else:
                        self._energy_monitor.finish(previous_energy_session, record.record_id, self._energy_config)
            if energy_start_session and self._energy_config is not None and self._energy_monitor is not None:
                self._energy_capture_sessions.add(energy_start_session)
                self._energy_monitor.begin(energy_start_session, self._energy_config)
            try:
                if record is not None:
                    record = annotate_material_cost(record)
                if record is not None or update.checkpoint_update:
                    self.history_store.save_session_update(record, update.checkpoint)
                for timeline_update in update.timeline_updates:
                    self.timeline_store.save(timeline_update)
                self._drain_energy_updates()
            except (OSError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
                LOGGER.warning("Cannot persist print observation (%s)", type(exc).__name__)
            if record is not None:
                self._history_revision += 1
                if record.outcome != "interrupted":
                    try:
                        observe_print(record, printer_key=scope)
                    except (OSError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
                        LOGGER.warning("Cannot update maintenance counters (%s)", type(exc).__name__)
            published = replace(snapshot, collector_history_revision=self._history_revision)
            self._latest = published
            self._latest_received_monotonic = received_at
            self._latest_generation += 1
        if self._server_started:
            try:
                self.server.publish(published)
            except (OSError, ValueError, TypeError) as exc:
                LOGGER.warning("Cannot publish local collector snapshot (%s)", type(exc).__name__)

    def _drain_energy_updates(self) -> None:
        while True:
            try:
                energy_update = self._energy_updates.get_nowait()
            except Empty:
                return
            existing = next(
                (record for record in self.history_store.records if record.record_id == energy_update.record_id),
                None,
            )
            if existing is None:
                continue
            updated = replace(
                existing,
                measured_energy_kwh=energy_update.energy_kwh,
                electricity_cost=energy_update.energy_cost,
                electricity_currency=energy_update.energy_currency,
            )
            try:
                self.history_store.add(updated)
            except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                LOGGER.warning("Cannot save Home Assistant energy measurement (%s)", type(exc).__name__)
                continue
            self._history_revision += 1


class CollectorService:
    """Own one profile collector for each configured printer profile."""

    def __init__(
        self,
        profiles: tuple[RuntimePrinterProfile, ...],
        *,
        monitor_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not profiles:
            raise ValueError("no printer profiles are configured")
        enable_energy = len(profiles) == 1
        if not enable_energy:
            LOGGER.warning(
                "Home Assistant energy capture is disabled for multiple profiles to avoid shared-sensor attribution"
            )
        self.collectors = tuple(
            ProfileCollector(profile, monitor_factory=monitor_factory, enable_energy=enable_energy)
            for profile in profiles
        )

    def start(self) -> None:
        for collector in self.collectors:
            collector.start()

    def stop(self) -> None:
        for collector in reversed(self.collectors):
            collector.stop()


def resolve_profiles(args: argparse.Namespace) -> tuple[RuntimePrinterProfile, ...]:
    """Resolve default and named GUI profiles using the shared profile rules."""
    saved = load_saved_printer_profiles()
    profiles = build_runtime_profiles(args, tuple(getattr(args, "additional_ip", ()) or ()), saved)
    requested = tuple(getattr(args, "profile", ()) or ())
    if not requested:
        return profiles
    selected = tuple(profile for profile in profiles if profile.profile_id in requested)
    missing = set(requested) - {profile.profile_id for profile in selected}
    if missing:
        raise ValueError(f"unknown printer profile ID: {', '.join(sorted(missing))}")
    return selected


def main(argv: list[str] | None = None) -> None:
    settings = asdict(config_from_mapping(load_settings()))
    parser = argparse.ArgumentParser(
        prog="kobra-osd-collector",
        description="Headless, read-only printer telemetry and history service.",
    )
    parser.add_argument(
        "--profile",
        action="append",
        default=[],
        metavar="PROFILE_ID",
        help="collect only this saved profile; repeat for multiple profile IDs",
    )
    parser.add_argument("--mode", choices=("lan", "cloud"), default=settings["mode"])
    parser.add_argument("--ip", default=settings["ip"], metavar="IP")
    parser.add_argument("--additional-ip", action="append", default=[], metavar="IP")
    parser.add_argument("--poll", type=int, default=settings["poll"], metavar="SECONDS")
    parser.add_argument(
        "--cloud-auth-mode",
        choices=("web", "slicer", "android"),
        default=settings["cloud_auth_mode"],
    )
    parser.add_argument(
        "--cloud-region",
        choices=("international", "china"),
        default=settings["cloud_region"],
    )
    parser.add_argument("--cloud-printer-id", type=int, default=settings["cloud_printer_id"])
    parser.add_argument("--cloud-printer-name", default=settings["cloud_printer_name"])
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default=settings["log_level"],
    )
    parsed = parser.parse_args(argv)
    settings.update(
        mode=parsed.mode,
        ip=parsed.ip,
        additional_ip=parsed.additional_ip,
        poll=parsed.poll,
        cloud_auth_mode=parsed.cloud_auth_mode,
        cloud_region=parsed.cloud_region,
        cloud_printer_id=parsed.cloud_printer_id,
        cloud_printer_name=parsed.cloud_printer_name,
        log_level=parsed.log_level,
        profile=parsed.profile,
    )
    args = argparse.Namespace(**settings)
    if args.poll < 1:
        parser.error("--poll must be at least one second")
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    configure_telemetry_runtime()
    try:
        profiles = resolve_profiles(args)
        service = CollectorService(profiles)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    stop = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        service.start()
        profile_ids = ", ".join(profile.profile_id for profile in profiles)
        LOGGER.info("Headless printer collector started for %s", profile_ids)
        stop.wait()
    finally:
        service.stop()
        LOGGER.info("Headless printer collector stopped")


if __name__ == "__main__":
    main()
