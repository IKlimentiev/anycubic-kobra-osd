"""Private, versioned backup and restore for Kobra OSD user data."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import math
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import tempfile
import uuid
import zipfile
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlsplit

from config import SETTINGS_VERSION, config_path, migrate_settings, normalize_settings
from local_store import (
    MAX_CATALOG_ASSIGNMENTS,
    MAX_CATALOG_SPOOLS,
    MAX_SPOOL_EVENTS,
    MAX_SPOOL_SLOTS,
    SPOOL_STORAGE_SCHEMA_VERSION,
    create_spool_schema,
    write_document,
)
from maintenance import MAINTENANCE_VERSION, maintenance_path
from material_drying import (
    MAX_PROFILE_FILE_BYTES,
    MAX_PROFILES,
    MAX_REMINDERS,
    PROFILE_VERSION,
    REMINDER_VERSION,
    profile_path,
    reminder_path,
)
from material_usage_import import IMPORT_VERSION, MAX_IMPORT_BYTES, MAX_IMPORT_ROWS
from print_annotations import (
    ANNOTATION_SCHEMA_VERSION,
    PrintAnnotationStore,
    validate_annotation_database_bytes,
    validate_photo_data,
)
from print_history import (
    HISTORY_DB_SCHEMA_VERSION,
    HISTORY_VERSION,
    MAX_RECORDS,
    SESSION_CHECKPOINT_KEY,
    PrintRecord,
    history_path,
    normalize_session_checkpoint,
)
from printer_profiles import PROFILE_VERSION as PRINTER_PROFILE_VERSION, normalize_saved_profiles
from spool_inventory import INVENTORY_VERSION
from telemetry_timeline import TelemetryTimelineStore, validate_timeline_database


ARCHIVE_FORMAT = "kobra-osd-personal-data"
ARCHIVE_FORMAT_VERSION = 1
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_FILES = 300
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_ENTRY_BYTES = 64 * 1024 * 1024
PRINTER_HISTORY_NAME = re.compile(r"print-history-[0-9a-f]{12}\.(?:sqlite3|json)\Z")
ANNOTATION_PHOTO_ARCHIVE = re.compile(r"photos/[0-9a-f]{64}/[0-9a-f]{64}/[0-9a-f]{32}\.(?:jpg|png)\Z")
COMPONENTS = (
    "settings",
    "history",
    "annotations",
    "spool_ledger",
    "drying_profiles",
    "drying_reminders",
    "maintenance",
)
_COMPONENT_SCHEMA = {
    "settings": SETTINGS_VERSION,
    "history": HISTORY_VERSION,
    "annotations": ANNOTATION_SCHEMA_VERSION,
    "spool_ledger": INVENTORY_VERSION,
    "drying_profiles": PROFILE_VERSION,
    "drying_reminders": REMINDER_VERSION,
    "maintenance": MAINTENANCE_VERSION,
}
_SECRET_QUERY_KEYS = {
    "access_token",
    "api_key",
    "auth",
    "authorization",
    "credential",
    "key",
    "password",
    "passwd",
    "refresh_token",
    "secret",
    "sig",
    "signature",
    "token",
}
try:
    APP_VERSION = package_version("kobra-s1-osd")
except PackageNotFoundError:
    APP_VERSION = "0.1.0"


class ArchiveError(ValueError):
    """An archive is unsafe, corrupt, or incompatible with this version."""


@dataclass(frozen=True)
class ArchivePaths:
    """Injectable app-data roots, useful for isolated restore workflows."""

    config_dir: Path
    data_dir: Path

    @classmethod
    def default(cls) -> "ArchivePaths":
        return cls(config_dir=config_path().parent, data_dir=history_path().parent)


@dataclass(frozen=True)
class ComponentPreview:
    key: str
    file_count: int
    size_bytes: int
    replace_count: int
    remove_count: int


@dataclass(frozen=True)
class ArchiveInspection:
    format_version: int
    created_at: str | None
    components: tuple[ComponentPreview, ...]
    files: Mapping[str, bytes]

    @property
    def component_keys(self) -> tuple[str, ...]:
        return tuple(component.key for component in self.components)


@dataclass(frozen=True)
class RestoreResult:
    components: tuple[str, ...]
    replaced_files: int
    removed_files: int
    rollback_snapshot: Path


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _decode_json(data: bytes, *, label: str, limit: int = MAX_JSON_BYTES) -> Any:
    if len(data) > limit:
        raise ArchiveError(f"{label} exceeds the supported size limit")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"{label} is not valid UTF-8 JSON") from exc


def _safe_camera_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        query_keys = {key.casefold() for key, _value in parse_qsl(parts.query, keep_blank_values=True)}
    except ValueError:
        return ""
    has_secret_query = any(
        key in _SECRET_QUERY_KEYS
        or any(marker in key for marker in ("auth", "credential", "key", "pass", "secret", "sig", "token"))
        for key in query_keys
    )
    if parts.username or parts.password or parts.fragment or has_secret_query:
        return ""
    return url


def _settings_bytes(data: bytes, *, allow_legacy: bool) -> bytes:
    value = _decode_json(data, label="settings.json")
    if not isinstance(value, dict):
        raise ArchiveError("settings.json must contain an object")
    if "cloud_token" in value and not allow_legacy:
        raise ArchiveError("backup settings must not contain a Cloud token")
    try:
        migrated = migrate_settings(value)
        # A ntfy topic is effectively a password on public servers. Keep all
        # phone destination settings and tokens out of shareable archives.
        archive_values = {
            key: setting
            for key, setting in migrated.items()
            if key
            not in {
                "ntfy_enabled",
                "ntfy_server_url",
                "ntfy_topic",
                "ntfy_token",
                "ntfy_include_job_name",
                "ha_mqtt_enabled",
                "ha_mqtt_host",
                "ha_mqtt_port",
                "ha_mqtt_username",
                "ha_mqtt_password",
                "ha_mqtt_tls",
                "ha_energy_enabled",
                "ha_energy_url",
                "ha_energy_entity_id",
                "ha_energy_token",
                "ha_energy_rate",
                "ha_energy_currency",
            }
        }
        normalized = normalize_settings(archive_values, strict=True)
        normalized.pop("cloud_token", None)
        if "camera_url" in normalized:
            normalized["camera_url"] = _safe_camera_url(normalized["camera_url"])
    except (TypeError, ValueError) as exc:
        raise ArchiveError(f"settings.json has an unsupported schema: {exc}") from exc
    return _json_bytes({"version": SETTINGS_VERSION, **normalized})


def _printer_profiles_bytes(data: bytes) -> bytes:
    value = _decode_json(data, label="printer-profiles.json")
    if not isinstance(value, dict) or set(value) != {"version", "profiles"}:
        raise ArchiveError("printer-profiles.json has an unsupported schema")
    if value.get("version") != PRINTER_PROFILE_VERSION:
        raise ArchiveError("printer-profiles.json has an unsupported version")
    try:
        profiles = normalize_saved_profiles(value.get("profiles"))
    except (TypeError, ValueError) as exc:
        raise ArchiveError(f"printer-profiles.json has an invalid profile: {exc}") from exc
    canonical = json.dumps(
        {"version": PRINTER_PROFILE_VERSION, "profiles": [profile.as_dict() for profile in profiles]},
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    return (canonical + "\n").encode("utf-8")


def _default_settings() -> bytes:
    return _json_bytes({"version": SETTINGS_VERSION})


def _history_records(data: bytes, *, allow_unversioned: bool = False) -> tuple[PrintRecord, ...]:
    payload = _decode_json(data, label="print-history.json")
    if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
        raise ArchiveError("print-history.json has an unsupported schema")
    version = payload.get("version", 0 if allow_unversioned else None)
    if version not in ({0, HISTORY_VERSION} if allow_unversioned else {HISTORY_VERSION}):
        raise ArchiveError("print-history.json has an unsupported version")
    raw_records = payload["records"]
    if len(raw_records) > MAX_RECORDS:
        raise ArchiveError("print-history.json contains too many records")
    records: list[PrintRecord] = []
    for raw in raw_records:
        record = PrintRecord.from_mapping(raw)
        if record is None:
            raise ArchiveError("print-history.json contains an invalid print record")
        records.append(record)
    return tuple(records)


def _history_json(records: tuple[PrintRecord, ...]) -> bytes:
    return _json_bytes({"version": HISTORY_VERSION, "records": [record.__dict__ for record in records]})


def _material_usage_imports_bytes(data: bytes, *, allow_legacy: bool = False) -> bytes:
    value = _decode_json(data, label="material-usage-imports.json", limit=MAX_IMPORT_BYTES)
    accepted_keys = {frozenset({"version", "records"})}
    accepted_versions = {IMPORT_VERSION}
    if allow_legacy:
        accepted_keys.add(frozenset({"records"}))
        accepted_versions.update({0, None})
    if (
        not isinstance(value, dict)
        or frozenset(value) not in accepted_keys
        or value.get("version") not in accepted_versions
        or not isinstance(value.get("records"), list)
        or len(value["records"]) > MAX_IMPORT_ROWS
    ):
        raise ArchiveError("material-usage-imports.json has an unsupported schema")
    required = {
        "completed_at_utc",
        "job",
        "material",
        "usage",
        "unit",
        "source_type",
        "source",
        "record_id",
    }
    normalized_records: list[dict[str, str]] = []
    for row in value["records"]:
        accepted_row_fields = {frozenset(required | {"printer"})}
        if allow_legacy:
            accepted_row_fields.add(frozenset(required))
        if not isinstance(row, dict) or frozenset(row) not in accepted_row_fields:
            raise ArchiveError("material-usage-imports.json contains an invalid record")
        if any(not isinstance(item, str) for item in row.values()):
            raise ArchiveError("material-usage-imports.json contains a non-text value")
        try:
            timestamp = datetime.fromisoformat(row["completed_at_utc"].replace("Z", "+00:00"))
            amount = Decimal(row["usage"])
        except (ValueError, InvalidOperation) as exc:
            raise ArchiveError("material-usage-imports.json contains an invalid timestamp or amount") from exc
        if timestamp.tzinfo is None or not amount.is_finite() or amount <= 0:
            raise ArchiveError("material-usage-imports.json contains an invalid timestamp or amount")
        try:
            if not float(amount) < float("inf"):
                raise ArchiveError("material-usage-imports.json contains an invalid amount")
        except (OverflowError, ValueError) as exc:
            raise ArchiveError("material-usage-imports.json contains an invalid amount") from exc
        if row["unit"] not in {"g", "mm"} or row["source_type"] not in {"measured", "reported"}:
            raise ArchiveError("material-usage-imports.json contains an unsupported unit or source")
        limits = {"job": 240, "material": 80, "source": 240, "printer": 100}
        for field in ("job", "material", "source"):
            if not row[field].strip() or len(row[field]) > limits[field] or " ".join(row[field].split()) != row[field]:
                raise ArchiveError("material-usage-imports.json contains an invalid text field")
        if "printer" in row and (
            len(row["printer"]) > limits["printer"] or " ".join(row["printer"].split()) != row["printer"]
        ):
            raise ArchiveError("material-usage-imports.json contains an invalid printer field")
        normalized = {
            "completed_at_utc": timestamp.astimezone(UTC).isoformat(timespec="seconds"),
            "job": row["job"],
            "material": row["material"],
            "usage": format(amount.normalize(), "f"),
            "unit": row["unit"],
            "source_type": row["source_type"],
            "source": row["source"],
            "printer": row.get("printer", ""),
        }
        legacy_identity = {key: item for key, item in normalized.items() if key != "printer"}
        identity = legacy_identity if "printer" not in row else normalized
        source_id = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        current_id = hashlib.sha256(
            json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if row["record_id"] != source_id:
            raise ArchiveError("material-usage-imports.json contains an invalid record ID")
        normalized["record_id"] = current_id
        if row != normalized and not (allow_legacy and "printer" not in row):
            raise ArchiveError("material-usage-imports.json contains a non-canonical record")
        normalized_records.append(normalized)
    return _json_bytes({"version": IMPORT_VERSION, "records": normalized_records})


def _empty_material_usage_imports() -> bytes:
    return _json_bytes({"version": IMPORT_VERSION, "records": []})


def _validate_history_sqlite(path: Path) -> None:
    try:
        with closing(sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=5)) as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity != ("ok",):
                raise ArchiveError("print history database failed SQLite integrity_check")
            tables = {
                row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            if tables != {"print_history", "store_meta"}:
                raise ArchiveError("print history database is missing required tables")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(print_history)").fetchall()}
            if not {"record_id", "completed_at", "payload"}.issubset(columns):
                raise ArchiveError("print history database has an unsupported schema")
            meta = dict(connection.execute("SELECT key, value FROM store_meta").fetchall())
            schema_version = meta.get("history_schema_version")
            if schema_version not in {None, "1", str(HISTORY_DB_SCHEMA_VERSION)}:
                raise ArchiveError("print history database has an unsupported schema version")
            indexed_columns = {
                "completed_at_sort",
                "outcome",
                "printer",
                "record_source",
                "source_record_id",
            }
            if schema_version == str(HISTORY_DB_SCHEMA_VERSION) and not indexed_columns.issubset(columns):
                raise ArchiveError("print history database is missing indexed columns")
            if schema_version == str(HISTORY_DB_SCHEMA_VERSION):
                indexes = {row[1] for row in connection.execute("PRAGMA index_list(print_history)")}
                if not {
                    "print_history_completed_at_sort",
                    "print_history_outcome",
                    "print_history_printer",
                    "print_history_source",
                }.issubset(indexes):
                    raise ArchiveError("print history database is missing required indexes")
            if (raw_checkpoint := meta.get(SESSION_CHECKPOINT_KEY)) is not None:
                checkpoint = normalize_session_checkpoint(json.loads(raw_checkpoint))
                if (
                    checkpoint is None
                    or json.dumps(checkpoint, ensure_ascii=False, separators=(",", ":")) != raw_checkpoint
                ):
                    raise ArchiveError("print history database contains an invalid active-session checkpoint")
            rows = connection.execute("SELECT record_id, completed_at, payload FROM print_history").fetchall()
            if len(rows) > MAX_RECORDS:
                raise ArchiveError("print history database contains too many records")
            for record_id, completed_at, payload in rows:
                raw_record = json.loads(payload)
                record = PrintRecord.from_mapping(raw_record)
                normalized = json.loads(json.dumps(record.__dict__)) if record is not None else None
                if (
                    record is None
                    or record.record_id != record_id
                    or record.completed_at != completed_at
                    or normalized != raw_record
                ):
                    raise ArchiveError("print history database contains an invalid record")
                if schema_version == str(HISTORY_DB_SCHEMA_VERSION):
                    completed = datetime.fromisoformat(record.completed_at)
                    if completed.tzinfo is None:
                        completed = completed.replace(tzinfo=UTC)
                    expected_sort = completed.astimezone(UTC).isoformat(timespec="microseconds")
                    indexed = connection.execute(
                        "SELECT completed_at_sort, outcome, printer, record_source, source_record_id "
                        "FROM print_history WHERE record_id = ?",
                        (record_id,),
                    ).fetchone()
                    if indexed != (
                        expected_sort,
                        record.outcome,
                        record.printer,
                        record.record_source,
                        record.source_record_id,
                    ):
                        raise ArchiveError("print history database index fields do not match their records")
    except ArchiveError:
        raise
    except (OSError, sqlite3.DatabaseError, TypeError, json.JSONDecodeError) as exc:
        raise ArchiveError("print history database cannot be read") from exc


def _validate_timeline_sqlite(path: Path) -> None:
    try:
        validate_timeline_database(path)
    except ValueError as exc:
        raise ArchiveError("telemetry timeline database is invalid") from exc


def _sqlite_snapshot(path: Path, *, empty_kind: str) -> bytes:
    """Use SQLite's online backup API to snapshot a live database consistently."""
    if path.is_symlink():
        raise ArchiveError(f"refusing to archive a symbolic link: {path.name}")
    if path.exists() and not path.is_file():
        raise ArchiveError(f"{path.name} is not a regular file")
    if path.is_file() and path.stat().st_size > MAX_ENTRY_BYTES:
        raise ArchiveError(f"{path.name} exceeds the supported archive size")
    with tempfile.TemporaryDirectory(prefix="kobra-archive-db-") as temporary_dir:
        snapshot_path = Path(temporary_dir) / path.name
        destination = sqlite3.connect(snapshot_path)
        try:
            if path.is_file():
                try:
                    source_uri = path.resolve().as_uri() + "?mode=ro"
                    source = sqlite3.connect(source_uri, uri=True, timeout=10)
                except sqlite3.DatabaseError as exc:
                    raise ArchiveError(f"cannot open {path.name} for backup") from exc
                try:
                    source.backup(destination, pages=128, sleep=0.05)
                except sqlite3.DatabaseError as exc:
                    raise ArchiveError(f"cannot create a consistent backup of {path.name}") from exc
                finally:
                    source.close()
            elif empty_kind == "history":
                destination.execute(
                    "CREATE TABLE print_history (record_id TEXT PRIMARY KEY, completed_at TEXT NOT NULL, payload TEXT NOT NULL)"
                )
                destination.execute("CREATE INDEX print_history_completed_at ON print_history(completed_at)")
                destination.execute("CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                destination.execute("INSERT INTO store_meta(key, value) VALUES('legacy_history_imported', '1')")
            elif empty_kind == "spool_ledger":
                create_spool_schema(destination)
            else:
                raise ArchiveError("unknown SQLite backup kind")
            destination.commit()
        finally:
            destination.close()
        try:
            snapshot_path.chmod(0o600)
            return snapshot_path.read_bytes()
        except OSError as exc:
            raise ArchiveError(f"cannot finish backup of {path.name}") from exc


def _validate_spool_json(data: bytes, *, kind: str) -> dict[str, Any]:
    label = "spool-inventory.json" if kind == "inventory" else "spool-catalog.json"
    value = _decode_json(data, label=label)
    if not isinstance(value, dict) or value.get("version") != INVENTORY_VERSION:
        raise ArchiveError(f"{label} has an unsupported schema")
    if kind == "inventory":
        if (
            set(value) != {"version", "slots"}
            or not isinstance(value.get("slots"), dict)
            or len(value["slots"]) > MAX_SPOOL_SLOTS
            or any(not isinstance(key, str) or not isinstance(slot, dict) for key, slot in value["slots"].items())
        ):
            raise ArchiveError("spool-inventory.json has invalid slots")
    elif (
        set(value)
        not in (
            {"version", "spools", "assignments", "events"},
            {"version", "spools", "assignments", "events", "minimums"},
        )
        or not isinstance(value.get("spools"), dict)
        or not isinstance(value.get("assignments"), dict)
        or not isinstance(value.get("events"), list)
        or len(value["spools"]) > MAX_CATALOG_SPOOLS
        or len(value["assignments"]) > MAX_CATALOG_ASSIGNMENTS
        or len(value["events"]) > MAX_SPOOL_EVENTS
        or any(not isinstance(key, str) or not isinstance(spool, dict) for key, spool in value["spools"].items())
        or any(
            not isinstance(key, str) or not isinstance(assignment, dict)
            for key, assignment in value["assignments"].items()
        )
        or any(not isinstance(event, dict) for event in value["events"])
        or not isinstance(value.get("minimums", []), list)
        or len(value.get("minimums", [])) > 500
        or any(
            not isinstance(item, dict)
            or set(item) != {"material", "color", "minimum_grams"}
            or not isinstance(item.get("material"), str)
            or not isinstance(item.get("color"), str)
            or not item["material"].strip()
            or not item["color"].strip()
            or len(item["material"]) > 80
            or len(item["color"]) > 80
            or any(ord(char) < 32 or ord(char) == 127 for char in item["material"] + item["color"])
            or not isinstance(item.get("minimum_grams"), (int, float))
            or isinstance(item.get("minimum_grams"), bool)
            or not 0 < item["minimum_grams"] <= 100000
            or (isinstance(item["minimum_grams"], float) and not math.isfinite(item["minimum_grams"]))
            or Decimal(str(item["minimum_grams"])) != Decimal(str(item["minimum_grams"])).quantize(Decimal("0.1"))
            for item in value.get("minimums", [])
        )
    ):
        raise ArchiveError("spool-catalog.json has invalid catalogue data")
    return value


def _validate_spool_sqlite(path: Path) -> None:
    try:
        with closing(sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=5)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ArchiveError("spool ledger database failed SQLite integrity_check")
            tables = {
                row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            if tables == {"documents"}:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)").fetchall()}
                if not {"key", "payload"}.issubset(columns):
                    raise ArchiveError("spool ledger database has an unsupported legacy schema")
                rows = connection.execute("SELECT key, payload FROM documents").fetchall()
                if len(rows) > 16:
                    raise ArchiveError("spool ledger database contains too many documents")
                for key, payload in rows:
                    if key == "inventory":
                        _validate_spool_json(payload.encode("utf-8"), kind="inventory")
                    elif key == "catalog":
                        _validate_spool_json(payload.encode("utf-8"), kind="catalog")
                    else:
                        raise ArchiveError("spool ledger database contains an unknown document")
                return
            expected_tables = {
                "store_meta",
                "spool_inventory_slots",
                "spool_catalog_spools",
                "spool_assignments",
                "spool_events",
            }
            if tables != expected_tables:
                raise ArchiveError("spool ledger database has an unsupported schema")
            indexes = {row[1] for row in connection.execute("PRAGMA index_list(spool_events)")}
            if not {"spool_events_spool_id", "spool_events_occurred_at"}.issubset(indexes):
                raise ArchiveError("spool ledger database is missing required indexes")
            meta = dict(connection.execute("SELECT key, value FROM store_meta").fetchall())
            if meta.get("spool_storage_schema_version") != str(SPOOL_STORAGE_SCHEMA_VERSION):
                raise ArchiveError("spool ledger database has an unsupported schema version")
            slots = {
                key: _decode_json(payload.encode("utf-8"), label="spool slot")
                for key, payload in connection.execute("SELECT slot_key, payload FROM spool_inventory_slots")
            }
            spools = {
                key: _decode_json(payload.encode("utf-8"), label="spool record")
                for key, payload in connection.execute("SELECT spool_id, payload FROM spool_catalog_spools")
            }
            assignments = {
                key: _decode_json(payload.encode("utf-8"), label="spool assignment")
                for key, payload in connection.execute("SELECT assignment_key, payload FROM spool_assignments")
            }
            events = [
                _decode_json(payload.encode("utf-8"), label="spool event")
                for (payload,) in connection.execute("SELECT payload FROM spool_events ORDER BY event_id")
            ]
            if "inventory_version" in meta:
                _validate_spool_json(
                    _json_bytes({"version": int(meta["inventory_version"]), "slots": slots}), kind="inventory"
                )
            elif slots:
                raise ArchiveError("spool ledger contains slots without a version")
            if "catalog_version" in meta:
                try:
                    minimums = json.loads(meta.get("catalog_minimums", "[]"))
                except json.JSONDecodeError as exc:
                    raise ArchiveError("spool ledger contains invalid material minimums") from exc
                _validate_spool_json(
                    _json_bytes(
                        {
                            "version": int(meta["catalog_version"]),
                            "spools": spools,
                            "assignments": assignments,
                            "events": events,
                            "minimums": minimums,
                        }
                    ),
                    kind="catalog",
                )
            elif spools or assignments or events:
                raise ArchiveError("spool ledger contains catalogue rows without a version")
    except ArchiveError:
        raise
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ArchiveError("spool ledger database cannot be read") from exc


def _validate_profiles(data: bytes) -> None:
    value = _decode_json(data, label="filament-drying-profiles.json", limit=MAX_PROFILE_FILE_BYTES)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "profiles"}
        or value.get("version") != PROFILE_VERSION
        or not isinstance(value.get("profiles"), dict)
        or len(value["profiles"]) > MAX_PROFILES
        or any(not isinstance(item, dict) for item in value["profiles"].values())
    ):
        raise ArchiveError("filament-drying-profiles.json has an unsupported schema")


def _validate_reminders(data: bytes) -> None:
    value = _decode_json(data, label="filament-drying-reminders.json", limit=MAX_PROFILE_FILE_BYTES)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "spools"}
        or value.get("version") != REMINDER_VERSION
        or not isinstance(value.get("spools"), dict)
        or len(value["spools"]) > MAX_REMINDERS
        or any(not isinstance(item, dict) for item in value["spools"].values())
    ):
        raise ArchiveError("filament-drying-reminders.json has an unsupported schema")


def _validate_maintenance(data: bytes) -> None:
    value = _decode_json(data, label="maintenance.json", limit=2 * 1024 * 1024)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "printers"}
        or value.get("version") != MAINTENANCE_VERSION
        or not isinstance(value.get("printers"), dict)
        or len(value["printers"]) > 1000
    ):
        raise ArchiveError("maintenance.json has an unsupported schema")
    for printer in value["printers"].values():
        if not isinstance(printer, dict) or not isinstance(printer.get("components", {}), dict):
            raise ArchiveError("maintenance.json contains invalid printer data")
        if len(printer.get("components", {})) > 256:
            raise ArchiveError("maintenance.json contains too many components")


def _validate_path_payload(archive_path: str, data: bytes, *, legacy: bool = False) -> None:
    if archive_path == "settings/settings.json":
        normalized = _settings_bytes(data, allow_legacy=legacy)
        if not legacy and normalized != data:
            raise ArchiveError("settings.json is not in the safe canonical format")
    elif archive_path == "settings/printer-profiles.json":
        normalized = _printer_profiles_bytes(data)
        if normalized != data:
            raise ArchiveError("printer-profiles.json is not in the safe canonical format")
    elif archive_path == "annotations/print-annotations.sqlite3":
        try:
            validate_annotation_database_bytes(data)
        except ValueError as exc:
            raise ArchiveError(f"print-annotations.sqlite3 is invalid: {exc}") from exc
    elif archive_path.startswith("annotations/photos/"):
        try:
            extension, _media_type, _width, _height = validate_photo_data(data)
        except ValueError as exc:
            raise ArchiveError(f"photo attachment is invalid: {exc}") from exc
        if PurePosixPath(archive_path).suffix != f".{extension}":
            raise ArchiveError("photo attachment extension does not match its format")
    elif archive_path == "history/telemetry-timeline.sqlite3":
        with tempfile.TemporaryDirectory(prefix="kobra-archive-check-") as directory:
            target = Path(directory) / "telemetry-timeline.sqlite3"
            target.write_bytes(data)
            _validate_timeline_sqlite(target)
    elif archive_path in {"history/print-history.sqlite3"} or (
        archive_path.startswith("history/printers/") and archive_path.endswith(".sqlite3")
    ):
        with tempfile.TemporaryDirectory(prefix="kobra-archive-check-") as directory:
            target = Path(directory) / "history.sqlite3"
            target.write_bytes(data)
            _validate_history_sqlite(target)
    elif archive_path == "history/print-history.json" or (
        archive_path.startswith("history/printers/") and archive_path.endswith(".json")
    ):
        records = _history_records(data, allow_unversioned=legacy)
        if not legacy and _history_json(records) != data:
            raise ArchiveError("print-history.json is not in the canonical format")
    elif archive_path == "history/material-usage-imports.json":
        normalized = _material_usage_imports_bytes(data, allow_legacy=legacy)
        if not legacy and normalized != data:
            raise ArchiveError("material-usage-imports.json is not in the canonical format")
    elif archive_path == "spools/spool-ledger.sqlite3":
        with tempfile.TemporaryDirectory(prefix="kobra-archive-check-") as directory:
            target = Path(directory) / "spool-ledger.sqlite3"
            target.write_bytes(data)
            _validate_spool_sqlite(target)
    elif archive_path == "spools/spool-inventory.json":
        value = _validate_spool_json(data, kind="inventory")
        if not legacy and _json_bytes(value) != data:
            raise ArchiveError("spool-inventory.json is not in the canonical format")
    elif archive_path == "spools/spool-catalog.json":
        value = _validate_spool_json(data, kind="catalog")
        if not legacy and _json_bytes(value) != data:
            raise ArchiveError("spool-catalog.json is not in the canonical format")
    elif archive_path == "drying/filament-drying-profiles.json":
        _validate_profiles(data)
    elif archive_path == "drying/filament-drying-reminders.json":
        _validate_reminders(data)
    elif archive_path == "maintenance/maintenance.json":
        _validate_maintenance(data)
    else:
        raise ArchiveError(f"unsupported archive entry: {archive_path}")


def _entry_component(archive_path: str) -> str:
    if archive_path.startswith("settings/"):
        return "settings"
    if archive_path.startswith("history/"):
        return "history"
    if archive_path.startswith("annotations/"):
        return "annotations"
    if archive_path.startswith("spools/"):
        return "spool_ledger"
    if archive_path == "drying/filament-drying-profiles.json":
        return "drying_profiles"
    if archive_path == "drying/filament-drying-reminders.json":
        return "drying_reminders"
    if archive_path == "maintenance/maintenance.json":
        return "maintenance"
    raise ArchiveError(f"unsupported archive entry: {archive_path}")


def _allowed_archive_path(value: str) -> bool:
    if not value or "\\" in value or ":" in value:
        return False
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        return False
    if value in {"settings/settings.json", "settings/printer-profiles.json"}:
        return True
    if value == "annotations/print-annotations.sqlite3":
        return True
    if value.startswith("annotations/"):
        relative = PurePosixPath(value).relative_to("annotations").as_posix()
        return ANNOTATION_PHOTO_ARCHIVE.fullmatch(relative) is not None
    if value in {
        "history/print-history.sqlite3",
        "history/telemetry-timeline.sqlite3",
        "history/print-history.json",
        "history/material-usage-imports.json",
        "spools/spool-ledger.sqlite3",
        "spools/spool-inventory.json",
        "spools/spool-catalog.json",
        "drying/filament-drying-profiles.json",
        "drying/filament-drying-reminders.json",
        "maintenance/maintenance.json",
    }:
        return True
    if path.parent == PurePosixPath("history/printers") and PRINTER_HISTORY_NAME.fullmatch(path.name):
        return True
    return False


def _read_optional(path: Path, default: bytes, *, limit: int = MAX_JSON_BYTES) -> bytes:
    if path.is_symlink():
        raise ArchiveError(f"refusing to archive a symbolic link: {path.name}")
    try:
        if path.exists() and not path.is_file():
            raise ArchiveError(f"{path.name} is not a regular file")
        if not path.is_file():
            return default
        if path.stat().st_size > limit:
            raise ArchiveError(f"{path.name} exceeds the supported size limit")
        return path.read_bytes()
    except OSError as exc:
        raise ArchiveError(f"cannot read {path.name}") from exc


def _make_history_database(records: tuple[PrintRecord, ...]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="kobra-history-build-") as directory:
        path = Path(directory) / "print-history.sqlite3"
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "CREATE TABLE print_history (record_id TEXT PRIMARY KEY, completed_at TEXT NOT NULL, payload TEXT NOT NULL)"
            )
            connection.execute("CREATE INDEX print_history_completed_at ON print_history(completed_at)")
            connection.execute("CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute("INSERT INTO store_meta(key, value) VALUES('legacy_history_imported', '1')")
            connection.executemany(
                "INSERT INTO print_history(record_id, completed_at, payload) VALUES(?, ?, ?)",
                (
                    (
                        record.record_id,
                        record.completed_at,
                        json.dumps(record.__dict__, ensure_ascii=False, separators=(",", ":")),
                    )
                    for record in records
                ),
            )
            connection.commit()
        finally:
            connection.close()
        path.chmod(0o600)
        return path.read_bytes()


def _make_spool_database(inventory: Mapping[str, Any], catalog: Mapping[str, Any]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="kobra-spool-build-") as directory:
        path = Path(directory) / "spool-ledger.sqlite3"
        write_document(path, "inventory", dict(inventory))
        write_document(path, "catalog", dict(catalog))
        path.chmod(0o600)
        return path.read_bytes()


def _current_entries(paths: ArchivePaths, *, include_annotations: bool = False) -> dict[str, tuple[str, bytes]]:
    data_dir = paths.data_dir
    settings_raw = _read_optional(paths.config_dir / "settings.json", _default_settings(), limit=MAX_JSON_BYTES)
    settings_data = _settings_bytes(settings_raw, allow_legacy=True)
    profile_raw = _read_optional(
        paths.config_dir / "printer-profiles.json",
        _json_bytes({"version": PRINTER_PROFILE_VERSION, "profiles": []}),
        limit=MAX_JSON_BYTES,
    )
    profile_data = _printer_profiles_bytes(profile_raw)

    history_db_path = history_path().with_name("print-history.sqlite3")
    if paths.data_dir != history_path().parent:
        history_db_path = paths.data_dir / "print-history.sqlite3"
    if history_db_path.is_symlink():
        raise ArchiveError(f"refusing to archive a symbolic link: {history_db_path.name}")
    legacy_history_path = paths.data_dir / "print-history.json"
    legacy_history = _read_optional(legacy_history_path, _history_json(()))
    legacy_history_records = _history_records(legacy_history, allow_unversioned=True)
    legacy_history = _history_json(legacy_history_records)
    history_db = (
        _sqlite_snapshot(history_db_path, empty_kind="history")
        if history_db_path.exists()
        else _make_history_database(legacy_history_records)
    )
    telemetry_db_path = paths.data_dir / "telemetry-timeline.sqlite3"
    if telemetry_db_path.is_symlink():
        raise ArchiveError("refusing to archive a symbolic link: telemetry-timeline.sqlite3")
    if telemetry_db_path.exists():
        telemetry_db = _sqlite_snapshot(telemetry_db_path, empty_kind="history")
    else:
        with tempfile.TemporaryDirectory(prefix="kobra-timeline-build-") as directory:
            empty_timeline = Path(directory) / "telemetry-timeline.sqlite3"
            TelemetryTimelineStore(path=empty_timeline)
            telemetry_db = empty_timeline.read_bytes()
    material_usage_path = paths.data_dir / "material-usage-imports.json"
    material_usage = _read_optional(material_usage_path, _empty_material_usage_imports(), limit=MAX_IMPORT_BYTES)
    material_usage = _material_usage_imports_bytes(material_usage)

    spool_db_path = paths.data_dir / "spool-ledger.sqlite3"
    spool_db = _sqlite_snapshot(spool_db_path, empty_kind="spool_ledger")
    inventory_data = _read_optional(
        paths.data_dir / "spool-inventory.json", _json_bytes({"version": INVENTORY_VERSION, "slots": {}})
    )
    catalog_data = _read_optional(
        paths.data_dir / "spool-catalog.json",
        _json_bytes({"version": INVENTORY_VERSION, "spools": {}, "assignments": {}, "events": []}),
    )
    inventory_value = _validate_spool_json(inventory_data, kind="inventory")
    catalog_value = _validate_spool_json(catalog_data, kind="catalog")
    inventory_data = _json_bytes(inventory_value)
    catalog_data = _json_bytes(catalog_value)

    profiles = _read_optional(
        profile_path() if paths.data_dir == profile_path().parent else paths.data_dir / "filament-drying-profiles.json",
        _json_bytes({"version": PROFILE_VERSION, "profiles": {}}),
        limit=MAX_PROFILE_FILE_BYTES,
    )
    reminders = _read_optional(
        reminder_path()
        if paths.data_dir == reminder_path().parent
        else paths.data_dir / "filament-drying-reminders.json",
        _json_bytes({"version": REMINDER_VERSION, "spools": {}}),
        limit=MAX_PROFILE_FILE_BYTES,
    )
    maintenance_file = (
        maintenance_path() if paths.data_dir == maintenance_path().parent else paths.data_dir / "maintenance.json"
    )
    maintenance = _read_optional(
        maintenance_file,
        _json_bytes({"version": MAINTENANCE_VERSION, "printers": {}}),
        limit=2 * 1024 * 1024,
    )

    entries: dict[str, tuple[str, bytes]] = {
        "settings/settings.json": ("settings", settings_data),
        "settings/printer-profiles.json": ("settings", profile_data),
        "history/print-history.sqlite3": ("history", history_db),
        "history/telemetry-timeline.sqlite3": ("history", telemetry_db),
        "history/print-history.json": ("history", legacy_history),
        "history/material-usage-imports.json": ("history", material_usage),
        "spools/spool-ledger.sqlite3": ("spool_ledger", spool_db),
        "spools/spool-inventory.json": ("spool_ledger", inventory_data),
        "spools/spool-catalog.json": ("spool_ledger", catalog_data),
        "drying/filament-drying-profiles.json": ("drying_profiles", profiles),
        "drying/filament-drying-reminders.json": ("drying_reminders", reminders),
        "maintenance/maintenance.json": ("maintenance", maintenance),
    }
    for path in sorted(
        data_dir.glob(
            "print-history-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].sqlite3"
        )
    ):
        if path.is_symlink():
            raise ArchiveError(f"refusing to archive a symbolic link: {path.name}")
        entries[f"history/printers/{path.name}"] = ("history", _sqlite_snapshot(path, empty_kind="history"))
    for path in sorted(
        data_dir.glob(
            "print-history-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json"
        )
    ):
        if path.is_symlink():
            raise ArchiveError(f"refusing to archive a symbolic link: {path.name}")
        legacy = _read_optional(path, _history_json(()))
        entries[f"history/printers/{path.name}"] = (
            "history",
            _history_json(_history_records(legacy, allow_unversioned=True)),
        )

    if include_annotations:
        annotation_path = data_dir / "print-annotations.sqlite3"
        if annotation_path.is_symlink():
            raise ArchiveError("refusing to archive a symbolic link: print-annotations.sqlite3")
        if annotation_path.exists():
            annotation_database = _sqlite_snapshot(annotation_path, empty_kind="annotations")
        else:
            with tempfile.TemporaryDirectory(prefix="kobra-annotations-build-") as directory:
                empty_path = Path(directory) / "print-annotations.sqlite3"
                PrintAnnotationStore("archive", path=empty_path, photos_dir=Path(directory) / "photos")
                annotation_database = empty_path.read_bytes()
        try:
            photo_references = validate_annotation_database_bytes(annotation_database)
        except ValueError as exc:
            raise ArchiveError(f"print-annotations.sqlite3 is invalid: {exc}") from exc
        entries["annotations/print-annotations.sqlite3"] = ("annotations", annotation_database)
        attachment_root = data_dir / "print-attachments"
        if attachment_root.is_symlink():
            raise ArchiveError("refusing to archive a symbolic-link photo directory")
        for relative_path, expected_size in sorted(photo_references.items()):
            photo_path = attachment_root / relative_path
            if any(
                parent.is_symlink()
                for parent in (photo_path, *photo_path.parents)
                if parent == attachment_root or attachment_root in parent.parents
            ):
                raise ArchiveError("refusing to archive a symbolic-link photo path")
            if not photo_path.is_file():
                raise ArchiveError(f"photo attachment is missing: {Path(relative_path).name}")
            contents = photo_path.read_bytes()
            if len(contents) != expected_size:
                raise ArchiveError(f"photo attachment has an unexpected size: {Path(relative_path).name}")
            entries[f"annotations/{relative_path}"] = ("annotations", contents)

    for archive_path, (_component, contents) in entries.items():
        if len(contents) > MAX_ENTRY_BYTES:
            raise ArchiveError(f"{PurePosixPath(archive_path).name} exceeds the supported archive size")
        _validate_path_payload(archive_path, contents)
    return entries


def create_archive(
    destination: Path,
    *,
    paths: ArchivePaths | None = None,
    include_annotations: bool = False,
) -> Path:
    """Create an owner-only ZIP archive using consistent SQLite snapshots."""
    roots = paths or ArchivePaths.default()
    destination = destination.expanduser()
    if destination.suffix.lower() != ".zip":
        destination = destination.with_suffix(".zip")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.exists() and destination.is_dir():
        raise ArchiveError("backup destination must be a file")
    entries = _current_entries(roots, include_annotations=include_annotations)
    total = sum(len(contents) for _component, contents in entries.values())
    if total > MAX_ARCHIVE_BYTES:
        raise ArchiveError("personal data exceeds the supported archive size")
    manifest_files = [
        {
            "path": archive_path,
            "component": component,
            "schema_version": _COMPONENT_SCHEMA[component],
            "size": len(contents),
            "sha256": hashlib.sha256(contents).hexdigest(),
        }
        for archive_path, (component, contents) in sorted(entries.items())
    ]
    manifest = {
        "format": ARCHIVE_FORMAT,
        "format_version": ARCHIVE_FORMAT_VERSION,
        "app_version": APP_VERSION,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "files": manifest_files,
    }
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp", delete=False
        ) as stream:
            temp_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                temp_path.chmod(0o600)
            with zipfile.ZipFile(stream, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                for archive_path, (_component, contents) in sorted(entries.items()):
                    info = zipfile.ZipInfo(archive_path)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    archive.writestr(info, contents)
                info = zipfile.ZipInfo("manifest.json")
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | 0o600) << 16
                archive.writestr(info, _json_bytes(manifest))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
        temp_path = None
        _fsync_directory(destination.parent)
        destination.chmod(0o600)
        return destination
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _read_archive_entries(archive_path: Path) -> tuple[int, str | None, dict[str, bytes]]:
    archive_path = archive_path.expanduser()
    try:
        if archive_path.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ArchiveError("archive exceeds the supported size")
        with zipfile.ZipFile(archive_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_FILES:
                raise ArchiveError("archive contains too many files")
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ArchiveError("archive contains duplicate paths")
            if archive.testzip() is not None:
                raise ArchiveError("archive CRC check failed")
            if sum(info.file_size for info in infos) > MAX_ARCHIVE_BYTES:
                raise ArchiveError("archive expands beyond the supported size")
            for info in infos:
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or info.is_dir():
                    raise ArchiveError("archive contains a directory or symbolic link entry")
                if info.file_size > MAX_ENTRY_BYTES:
                    raise ArchiveError("archive contains an oversized file")
                if info.compress_size == 0 and info.file_size > 0:
                    raise ArchiveError("archive contains an invalid compressed entry")
                if info.compress_size and info.file_size / info.compress_size > 1000:
                    raise ArchiveError("archive contains a suspicious compression ratio")
            contents: dict[str, bytes] = {}
            for info in infos:
                if info.filename == "manifest.json":
                    if info.file_size > MAX_MANIFEST_BYTES:
                        raise ArchiveError("archive manifest is too large")
                    continue
                contents[info.filename] = archive.read(info)
    except ArchiveError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ArchiveError("cannot read backup archive") from exc

    with zipfile.ZipFile(archive_path, "r") as archive:
        if "manifest.json" not in archive.namelist():
            return 0, None, _normalize_legacy_archive(contents)
        manifest = _decode_json(archive.read("manifest.json"), label="manifest.json", limit=MAX_MANIFEST_BYTES)
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != ARCHIVE_FORMAT
        or manifest.get("format_version") != ARCHIVE_FORMAT_VERSION
        or not isinstance(manifest.get("files"), list)
        or not isinstance(manifest.get("app_version"), str)
        or set(manifest) != {"format", "format_version", "app_version", "created_at", "files"}
    ):
        raise ArchiveError("backup manifest format is unsupported")
    created_at = manifest.get("created_at")
    if not isinstance(created_at, str):
        raise ArchiveError("backup manifest has no creation time")
    try:
        datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise ArchiveError("backup manifest has an invalid creation time") from exc
    files: dict[str, bytes] = {}
    declared_paths: set[str] = set()
    if len(manifest["files"]) > MAX_ARCHIVE_FILES - 1:
        raise ArchiveError("backup manifest lists too many files")
    for item in manifest["files"]:
        if not isinstance(item, dict):
            raise ArchiveError("backup manifest contains an invalid entry")
        if set(item) != {"path", "component", "schema_version", "size", "sha256"}:
            raise ArchiveError("backup manifest entry has unknown fields")
        path = item.get("path")
        component = item.get("component")
        schema_version = item.get("schema_version")
        size = item.get("size")
        checksum = item.get("sha256")
        if (
            not isinstance(path, str)
            or not _allowed_archive_path(path)
            or path not in contents
            or path in declared_paths
            or component != _entry_component(path)
            or component not in _COMPONENT_SCHEMA
            or schema_version != _COMPONENT_SCHEMA[component]
            or not isinstance(size, int)
            or size < 0
            or size != len(contents[path])
            or not isinstance(checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)
            or hashlib.sha256(contents[path]).hexdigest() != checksum
        ):
            raise ArchiveError("backup manifest entry does not match its file")
        _validate_path_payload(path, contents[path])
        declared_paths.add(path)
        files[path] = contents[path]
    if declared_paths != set(contents):
        raise ArchiveError("archive includes files not listed in its manifest")
    annotation_database = files.get("annotations/print-annotations.sqlite3")
    annotation_photos = {path for path in files if path.startswith("annotations/photos/")}
    if annotation_database is None and annotation_photos:
        raise ArchiveError("photo attachments are missing their annotation database")
    if annotation_database is not None:
        try:
            photo_references = validate_annotation_database_bytes(annotation_database)
        except ValueError as exc:
            raise ArchiveError(f"print-annotations.sqlite3 is invalid: {exc}") from exc
        expected_photos = {f"annotations/{relative_path}": size for relative_path, size in photo_references.items()}
        if set(expected_photos) != annotation_photos or any(
            len(files[path]) != size for path, size in expected_photos.items()
        ):
            raise ArchiveError("photo attachments do not match the annotation database")
    required = {
        "settings/settings.json",
        "history/print-history.sqlite3",
        "history/print-history.json",
        "history/material-usage-imports.json",
        "spools/spool-ledger.sqlite3",
        "spools/spool-inventory.json",
        "spools/spool-catalog.json",
        "drying/filament-drying-profiles.json",
        "drying/filament-drying-reminders.json",
        "maintenance/maintenance.json",
    }
    if not required.issubset(files):
        raise ArchiveError("backup is missing one or more required data files")
    return ARCHIVE_FORMAT_VERSION, created_at, files


def _normalize_legacy_archive(contents: Mapping[str, bytes]) -> dict[str, bytes]:
    name_map = {
        "settings.json": "settings/settings.json",
        "print-history.json": "history/print-history.json",
        "material-usage-imports.json": "history/material-usage-imports.json",
        "spool-inventory.json": "spools/spool-inventory.json",
        "spool-catalog.json": "spools/spool-catalog.json",
        "filament-drying-profiles.json": "drying/filament-drying-profiles.json",
        "filament-drying-reminders.json": "drying/filament-drying-reminders.json",
        "maintenance.json": "maintenance/maintenance.json",
    }
    if not contents or any(name not in name_map for name in contents):
        raise ArchiveError("legacy backup contains unknown files or no data")
    normalized = {name_map[name]: contents[name] for name in contents}
    result: dict[str, bytes] = {}
    if "settings/settings.json" in normalized:
        result["settings/settings.json"] = _settings_bytes(normalized["settings/settings.json"], allow_legacy=True)
    if "history/print-history.json" in normalized:
        records = _history_records(normalized["history/print-history.json"], allow_unversioned=True)
        result["history/print-history.sqlite3"] = _make_history_database(records)
        result["history/print-history.json"] = _history_json(())
    if "history/material-usage-imports.json" in normalized:
        result["history/material-usage-imports.json"] = _material_usage_imports_bytes(
            normalized["history/material-usage-imports.json"], allow_legacy=True
        )
    if "spools/spool-inventory.json" in normalized or "spools/spool-catalog.json" in normalized:
        inventory = _validate_spool_json(
            normalized.get("spools/spool-inventory.json", _json_bytes({"version": 1, "slots": {}})),
            kind="inventory",
        )
        catalog = _validate_spool_json(
            normalized.get(
                "spools/spool-catalog.json",
                _json_bytes({"version": 1, "spools": {}, "assignments": {}, "events": []}),
            ),
            kind="catalog",
        )
        result["spools/spool-ledger.sqlite3"] = _make_spool_database(inventory, catalog)
        result["spools/spool-inventory.json"] = _json_bytes(inventory)
        result["spools/spool-catalog.json"] = _json_bytes(catalog)
    for archive_path in (
        "drying/filament-drying-profiles.json",
        "drying/filament-drying-reminders.json",
        "maintenance/maintenance.json",
    ):
        if archive_path in normalized:
            result[archive_path] = normalized[archive_path]
    for path, data in result.items():
        _validate_path_payload(path, data)
    return result


def _target_for_archive_path(archive_path: str, roots: ArchivePaths) -> Path:
    name = PurePosixPath(archive_path).name
    if archive_path == "settings/settings.json":
        return roots.config_dir / "settings.json"
    if archive_path == "settings/printer-profiles.json":
        return roots.config_dir / "printer-profiles.json"
    if archive_path == "annotations/print-annotations.sqlite3":
        return roots.data_dir / "print-annotations.sqlite3"
    if archive_path.startswith("annotations/photos/"):
        relative = PurePosixPath(archive_path).relative_to("annotations/photos")
        return roots.data_dir / "print-attachments" / "photos" / Path(*relative.parts)
    if archive_path == "history/print-history.sqlite3" or archive_path == "history/print-history.json":
        return roots.data_dir / name
    if archive_path == "history/telemetry-timeline.sqlite3":
        return roots.data_dir / name
    if archive_path == "history/material-usage-imports.json":
        return roots.data_dir / name
    if archive_path.startswith("history/printers/") and PRINTER_HISTORY_NAME.fullmatch(name):
        return roots.data_dir / name
    if archive_path.startswith("spools/"):
        return roots.data_dir / name
    if archive_path.startswith("drying/") or archive_path.startswith("maintenance/"):
        return roots.data_dir / name
    raise ArchiveError(f"archive entry cannot be restored: {archive_path}")


def _known_targets(component: str, roots: ArchivePaths) -> set[Path]:
    if component == "settings":
        return {roots.config_dir / "settings.json", roots.config_dir / "printer-profiles.json"}
    if component == "history":
        targets = {
            roots.data_dir / "print-history.sqlite3",
            roots.data_dir / "telemetry-timeline.sqlite3",
            roots.data_dir / "print-history.json",
            roots.data_dir / "material-usage-imports.json",
        }
        for path in roots.data_dir.glob("print-history-*.*"):
            if PRINTER_HISTORY_NAME.fullmatch(path.name):
                targets.add(path)
        return targets
    if component == "annotations":
        targets = {roots.data_dir / "print-annotations.sqlite3"}
        attachment_root = roots.data_dir / "print-attachments"
        if attachment_root.is_symlink():
            raise ArchiveError("refusing to restore through a symbolic-link photo directory")
        if attachment_root.exists():
            for path in attachment_root.rglob("*"):
                if path.is_symlink():
                    raise ArchiveError("refusing to restore through a symbolic-link photo path")
                if path.is_file():
                    relative = Path(path.relative_to(attachment_root)).as_posix()
                    if ANNOTATION_PHOTO_ARCHIVE.fullmatch(relative):
                        targets.add(path)
        return targets
    filenames = {
        "spool_ledger": ("spool-ledger.sqlite3", "spool-inventory.json", "spool-catalog.json"),
        "drying_profiles": ("filament-drying-profiles.json",),
        "drying_reminders": ("filament-drying-reminders.json",),
        "maintenance": ("maintenance.json",),
    }.get(component)
    if filenames is None:
        raise ArchiveError(f"unknown data component: {component}")
    return {roots.data_dir / filename for filename in filenames}


def _operations(files: Mapping[str, bytes], components: set[str], roots: ArchivePaths) -> dict[Path, bytes | None]:
    operations: dict[Path, bytes | None] = {}
    targets_by_component: dict[str, set[Path]] = {component: set() for component in components}
    for archive_path, data in files.items():
        component = _entry_component(archive_path)
        if component not in components:
            continue
        target = _target_for_archive_path(archive_path, roots)
        operations[target] = data
        targets_by_component[component].add(target)
    for component in components:
        for target in _known_targets(component, roots) - targets_by_component[component]:
            if target.exists() or target.is_symlink():
                operations[target] = None
    return operations


def _component_previews(files: Mapping[str, bytes], roots: ArchivePaths) -> tuple[ComponentPreview, ...]:
    previews: list[ComponentPreview] = []
    for component in COMPONENTS:
        paths = {path: data for path, data in files.items() if _entry_component(path) == component}
        if not paths:
            continue
        operations = _operations(files, {component}, roots)
        replace_count = sum(1 for target, data in operations.items() if data is not None and target.exists())
        remove_count = sum(1 for target, data in operations.items() if data is None and target.exists())
        previews.append(
            ComponentPreview(
                key=component,
                file_count=len(paths),
                size_bytes=sum(len(data) for data in paths.values()),
                replace_count=replace_count,
                remove_count=remove_count,
            )
        )
    return tuple(previews)


def inspect_archive(archive_path: Path, *, paths: ArchivePaths | None = None) -> ArchiveInspection:
    """Validate the entire archive and return a non-mutating restore preview."""
    roots = paths or ArchivePaths.default()
    version, created_at, files = _read_archive_entries(archive_path)
    return ArchiveInspection(version, created_at, _component_previews(files, roots), files)


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_private(path: Path, data: bytes) -> None:
    _ensure_private_directory(path.parent)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                temporary.chmod(0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        _fsync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _snapshot_bytes(path: Path, destination: Path) -> None:
    if path.suffix.lower() in {".sqlite3", ".db"}:
        data = _sqlite_snapshot(path, empty_kind="history")
    else:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ArchiveError(f"cannot snapshot existing {path.name}") from exc
    _write_private(destination, data)


def _snapshot_target_name(target: Path, roots: ArchivePaths) -> str:
    if target == roots.config_dir / "settings.json":
        return "settings/settings.json"
    if target == roots.data_dir / "print-annotations.sqlite3":
        return "annotations/print-annotations.sqlite3"
    attachment_root = roots.data_dir / "print-attachments"
    if target.is_relative_to(attachment_root):
        return f"annotations/{target.relative_to(attachment_root).as_posix()}"
    return f"data/{target.name}"


def _apply_operations(
    operations: Mapping[Path, bytes | None], *, roots: ArchivePaths, components: tuple[str, ...]
) -> RestoreResult:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snapshot_root = roots.data_dir / "restore-rollbacks" / f"{timestamp}-{uuid.uuid4().hex[:8]}"
    _ensure_private_directory(snapshot_root)
    snapshot_files = snapshot_root / "files"
    _ensure_private_directory(snapshot_files)
    snapshot_manifest: dict[str, Any] = {"created_at": datetime.now(UTC).isoformat(timespec="seconds"), "files": []}
    original_presence: dict[Path, bool] = {}
    snapshot_names: dict[Path, str] = {}
    staged: dict[Path, Path] = {}
    touched: list[Path] = []
    replace_count = sum(1 for target, data in operations.items() if data is not None and target.exists())
    remove_count = sum(1 for target, data in operations.items() if data is None and target.exists())
    try:
        for index, (target, data) in enumerate(sorted(operations.items(), key=lambda item: str(item[0]))):
            if target.is_symlink():
                raise ArchiveError(f"refusing to replace symbolic link {target.name}")
            existed = target.exists()
            original_presence[target] = existed
            snapshot_name = f"{index:04d}-{target.name}"
            snapshot_names[target] = snapshot_name
            if existed:
                _snapshot_bytes(target, snapshot_files / snapshot_name)
            snapshot_manifest["files"].append(
                {"path": _snapshot_target_name(target, roots), "snapshot": snapshot_name, "existed": existed}
            )
            if data is not None:
                _ensure_private_directory(target.parent)
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=target.parent, prefix=f".{target.name}.restore-", suffix=".tmp", delete=False
                ) as stream:
                    staged_path = Path(stream.name)
                    staged[target] = staged_path
                    try:
                        os.fchmod(stream.fileno(), 0o600)
                    except (AttributeError, OSError):
                        staged_path.chmod(0o600)
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
        _write_private(snapshot_root / "manifest.json", _json_bytes(snapshot_manifest))
        for target, data in sorted(operations.items(), key=lambda item: str(item[0])):
            if data is None:
                if target.exists():
                    target.unlink()
                    touched.append(target)
            else:
                os.replace(staged[target], target)
                staged.pop(target, None)
                touched.append(target)
                _fsync_directory(target.parent)
    except Exception as exc:
        rollback_errors: list[str] = []
        for target in reversed(touched):
            try:
                if original_presence[target]:
                    snapshot_path = snapshot_files / snapshot_names[target]
                    _write_private(target, snapshot_path.read_bytes())
                else:
                    target.unlink(missing_ok=True)
            except (OSError, KeyError, IndexError) as rollback_exc:
                rollback_errors.append(type(rollback_exc).__name__)
        detail = f"restore failed: {type(exc).__name__}"
        if rollback_errors:
            detail += "; local rollback also had errors: " + ", ".join(rollback_errors)
        raise ArchiveError(detail) from exc
    finally:
        for staged_path in staged.values():
            staged_path.unlink(missing_ok=True)
    return RestoreResult(components, replace_count, remove_count, snapshot_root)


def restore_archive(
    archive_path: Path,
    *,
    components: tuple[str, ...] | None = None,
    paths: ArchivePaths | None = None,
) -> RestoreResult:
    """Restore selected components only after validating every archive entry."""
    roots = paths or ArchivePaths.default()
    inspection = inspect_archive(archive_path, paths=roots)
    available = set(inspection.component_keys)
    selected = tuple(
        component for component in COMPONENTS if component in (set(components) if components is not None else available)
    )
    if not selected:
        raise ArchiveError("select at least one data component to restore")
    unknown = set(components or ()) - set(COMPONENTS)
    unavailable = set(components or ()) - available
    if unknown:
        raise ArchiveError("unknown data component: " + ", ".join(sorted(unknown)))
    if unavailable:
        raise ArchiveError("archive does not contain: " + ", ".join(sorted(unavailable)))
    operations = _operations(inspection.files, set(selected), roots)
    if not operations:
        raise ArchiveError("archive has no restorable files for the selected components")
    return _apply_operations(operations, roots=roots, components=selected)
