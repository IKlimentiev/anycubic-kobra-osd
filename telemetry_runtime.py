"""Application-domain registration for headless telemetry workers."""

from domain import Snapshot, cloud_snapshot, lan_snapshot
from redaction import redact_message
from telemetry import configure_runtime


def configure_telemetry_runtime() -> None:
    """Configure shared telemetry adapters without importing GTK modules."""
    configure_runtime(Snapshot, lan_snapshot, cloud_snapshot, redact_message)
