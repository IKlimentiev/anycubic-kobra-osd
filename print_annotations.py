"""Private notes, tags, and result photos attached to print-history records."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from tempfile import TemporaryDirectory
from typing import Any, Iterable
from uuid import uuid4

from local_store import connect
from print_history import history_path

ANNOTATION_SCHEMA_VERSION = 1
MAX_NOTE_CHARS = 5000
MAX_TAGS = 12
MAX_TAG_CHARS = 32
MAX_PHOTOS_PER_RECORD = 3
MAX_PHOTO_BYTES = 4 * 1024 * 1024
MAX_PHOTOS_TOTAL = 200
MAX_PHOTO_STORAGE_BYTES = 128 * 1024 * 1024
MAX_PHOTO_PIXELS = 24_000_000
_PHOTO_PATH = re.compile(r"photos/([0-9a-f]{64})/([0-9a-f]{64})/([0-9a-f]{32})\.(jpg|png)\Z")
_JPEG_STARTS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


@dataclass(frozen=True)
class AnnotationPhoto:
    attachment_id: str
    display_name: str
    relative_path: str
    media_type: str
    size_bytes: int
    created_at: str


@dataclass(frozen=True)
class PrintAnnotation:
    record_id: str
    note: str
    tags: tuple[str, ...]
    photos: tuple[AnnotationPhoto, ...]
    updated_at: str


def annotation_database_path() -> Path:
    """Return the shared private annotation database path."""
    return history_path().with_name("print-annotations.sqlite3")


def attachment_root() -> Path:
    """Return the private directory that contains owner-added photos."""
    return history_path().with_name("print-attachments")


def _scope_hash(printer_scope: str) -> str:
    normalized = str(printer_scope or "unselected").strip() or "unselected"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _record_hash(record_id: str) -> str:
    return hashlib.sha256(record_id.encode("utf-8")).hexdigest()


def _record_id(value: Any) -> str:
    record_id = str(value or "").strip()
    if not record_id or len(record_id) > 80 or any(ord(char) < 32 for char in record_id):
        raise ValueError("record ID must contain 1 to 80 visible characters")
    return record_id


def normalize_tags(values: str | Iterable[str]) -> tuple[str, ...]:
    """Normalize a comma/newline-separated list of bounded owner tags."""
    if isinstance(values, str):
        parts = re.split(r"[,;\n]", values)
    else:
        parts = list(values)
    result: list[str] = []
    seen: set[str] = set()
    for raw in parts:
        tag = " ".join(str(raw or "").split()).strip("# ")
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS or any(ord(char) < 32 for char in tag):
            raise ValueError(f"tags must be at most {MAX_TAG_CHARS} visible characters")
        folded = tag.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        result.append(tag)
    if len(result) > MAX_TAGS:
        raise ValueError(f"at most {MAX_TAGS} tags can be saved per print")
    return tuple(result)


def _note(value: Any) -> str:
    note = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(note) > MAX_NOTE_CHARS or "\x00" in note:
        raise ValueError(f"notes must be at most {MAX_NOTE_CHARS} characters")
    return note


def validate_photo_data(data: bytes) -> tuple[str, str, int, int]:
    """Validate JPEG/PNG signatures, dimensions, and bounded size without decoding pixels."""
    if not data or len(data) > MAX_PHOTO_BYTES:
        raise ValueError(f"each photo must be between 1 byte and {MAX_PHOTO_BYTES // (1024 * 1024)} MiB")
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24 and data[12:16] == b"IHDR":
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        extension, media_type = "png", "image/png"
    elif data.startswith(b"\xff\xd8"):
        width, height = _jpeg_dimensions(data)
        extension, media_type = "jpg", "image/jpeg"
    else:
        raise ValueError("only JPEG and PNG photos are supported")
    if width <= 0 or height <= 0 or width * height > MAX_PHOTO_PIXELS:
        raise ValueError("photo dimensions exceed the supported limit")
    return extension, media_type, width, height


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    offset = 2
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if offset + 2 > len(data):
            break
        length = int.from_bytes(data[offset : offset + 2], "big")
        if length < 2 or offset + length > len(data):
            break
        if marker in _JPEG_STARTS and length >= 7:
            height = int.from_bytes(data[offset + 3 : offset + 5], "big")
            width = int.from_bytes(data[offset + 5 : offset + 7], "big")
            return width, height
        if marker == 0xDA:
            break
        offset += length
    raise ValueError("JPEG photo has no valid dimensions")


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("CREATE TABLE IF NOT EXISTS annotation_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS print_annotations ("
        "printer_scope TEXT NOT NULL, record_id TEXT NOT NULL, note TEXT NOT NULL, tags_json TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, PRIMARY KEY(printer_scope, record_id))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS annotation_photos ("
        "attachment_id TEXT PRIMARY KEY, printer_scope TEXT NOT NULL, record_id TEXT NOT NULL, "
        "relative_path TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, media_type TEXT NOT NULL, "
        "size_bytes INTEGER NOT NULL, created_at TEXT NOT NULL, "
        "FOREIGN KEY(printer_scope, record_id) REFERENCES print_annotations(printer_scope, record_id) "
        "ON DELETE CASCADE)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS annotation_photos_record ON annotation_photos(printer_scope, record_id, created_at)"
    )
    row = connection.execute("SELECT value FROM annotation_meta WHERE key = 'schema_version'").fetchone()
    if row is not None and row[0] != str(ANNOTATION_SCHEMA_VERSION):
        raise sqlite3.DatabaseError("print annotations database has an unsupported schema version")
    connection.execute(
        "INSERT INTO annotation_meta(key, value) VALUES('schema_version', ?) ON CONFLICT(key) DO NOTHING",
        (str(ANNOTATION_SCHEMA_VERSION),),
    )


def _safe_display_name(value: Any) -> str:
    name = Path(str(value or "photo")).name
    name = "".join(char for char in name if ord(char) >= 32 and char not in {"/", "\\"}).strip()
    return name[:120] or "photo"


def _photo_path(root: Path, relative_path: str) -> Path:
    if not _PHOTO_PATH.fullmatch(relative_path):
        raise ValueError("photo path is invalid")
    target = root / relative_path
    if root.is_symlink():
        raise ValueError("photo storage root cannot be a symbolic link")
    for parent in target.parents:
        if parent == root or root in parent.parents:
            if parent.is_symlink():
                raise ValueError("photo storage cannot contain symbolic links")
        if parent == root:
            break
    return target


class PrintAnnotationStore:
    """Manage private per-printer annotations and photo copies outside telemetry."""

    def __init__(
        self,
        printer_scope: str,
        *,
        path: Path | None = None,
        photos_dir: Path | None = None,
    ):
        self.path = path or annotation_database_path()
        self.photos_dir = photos_dir or attachment_root()
        self.printer_scope = _scope_hash(printer_scope)
        with closing(connect(self.path)) as connection, connection:
            _ensure_schema(connection)

    def get(self, record_id: str) -> PrintAnnotation:
        return self.get_many((record_id,)).get(_record_id(record_id), PrintAnnotation(record_id, "", (), (), ""))

    def photo_path(self, relative_path: str) -> Path:
        """Resolve one persisted photo path while rejecting traversal and symlinks."""
        return _photo_path(self.photos_dir, relative_path)

    def get_many(self, record_ids: Iterable[str]) -> dict[str, PrintAnnotation]:
        identifiers = tuple(dict.fromkeys(_record_id(record_id) for record_id in record_ids))
        if not identifiers:
            return {}
        placeholders = ",".join("?" for _ in identifiers)
        with closing(connect(self.path)) as connection, connection:
            _ensure_schema(connection)
            rows = connection.execute(
                f"SELECT record_id, note, tags_json, updated_at FROM print_annotations "
                f"WHERE printer_scope = ? AND record_id IN ({placeholders})",
                (self.printer_scope, *identifiers),
            ).fetchall()
            photo_rows = connection.execute(
                f"SELECT record_id, attachment_id, display_name, relative_path, media_type, size_bytes, created_at "
                f"FROM annotation_photos WHERE printer_scope = ? AND record_id IN ({placeholders}) "
                f"ORDER BY created_at, attachment_id",
                (self.printer_scope, *identifiers),
            ).fetchall()
        photos: dict[str, list[AnnotationPhoto]] = {}
        for row in photo_rows:
            record_id = str(row[0])
            relative_path = row[3]
            media_type = row[4]
            size_bytes = row[5]
            match = _PHOTO_PATH.fullmatch(relative_path) if isinstance(relative_path, str) else None
            if (
                match is None
                or match.group(1) != self.printer_scope
                or match.group(2) != _record_hash(record_id)
                or media_type != ("image/png" if match.group(4) == "png" else "image/jpeg")
                or type(size_bytes) is not int
                or not 1 <= size_bytes <= MAX_PHOTO_BYTES
            ):
                continue
            photo = AnnotationPhoto(
                row[1],
                _safe_display_name(row[2]),
                row[3],
                row[4],
                row[5],
                row[6],
            )
            photos.setdefault(record_id, []).append(photo)
        result: dict[str, PrintAnnotation] = {}
        for record_id, note, raw_tags, updated_at in rows:
            try:
                tags = normalize_tags(json.loads(raw_tags))
            except (TypeError, ValueError, json.JSONDecodeError):
                tags = ()
            result[record_id] = PrintAnnotation(record_id, note, tags, tuple(photos.get(record_id, ())), updated_at)
        return result

    def update(
        self,
        record_id: str,
        *,
        note: str,
        tags: str | Iterable[str],
        add_photos: Iterable[Path] = (),
        remove_attachment_ids: Iterable[str] = (),
    ) -> PrintAnnotation:
        identifier = _record_id(record_id)
        cleaned_note = _note(note)
        cleaned_tags = normalize_tags(tags)
        additions: list[tuple[Path, bytes, str, str]] = []
        for source in add_photos:
            source = Path(source)
            with source.open("rb") as stream:
                data = stream.read(MAX_PHOTO_BYTES + 1)
            extension, media_type, _width, _height = validate_photo_data(data)
            additions.append((source, data, extension, media_type))
        remove_ids = tuple(dict.fromkeys(str(item) for item in remove_attachment_ids))
        timestamp = datetime.now(UTC).isoformat(timespec="seconds")
        created_files: list[Path] = []
        removed_paths: list[Path] = []
        scope = self.printer_scope
        with closing(connect(self.path)) as connection:
            try:
                _ensure_schema(connection)
                connection.commit()
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT attachment_id, relative_path, size_bytes FROM annotation_photos "
                    "WHERE printer_scope = ? AND record_id = ?",
                    (scope, identifier),
                ).fetchall()
                existing_by_id = {row[0]: row for row in existing}
                actually_removed = [existing_by_id[item] for item in remove_ids if item in existing_by_id]
                remaining_photo_count = len(existing) - len(actually_removed) + len(additions)
                if remaining_photo_count > MAX_PHOTOS_PER_RECORD:
                    raise ValueError(f"at most {MAX_PHOTOS_PER_RECORD} photos can be attached to a print")
                current_count, current_bytes = connection.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM annotation_photos"
                ).fetchone()
                remaining_count = current_count - len(actually_removed)
                remaining_bytes = current_bytes - sum(row[2] for row in actually_removed)
                if remaining_count + len(additions) > MAX_PHOTOS_TOTAL:
                    raise ValueError(f"at most {MAX_PHOTOS_TOTAL} photos can be stored")
                if remaining_bytes + sum(len(item[1]) for item in additions) > MAX_PHOTO_STORAGE_BYTES:
                    raise ValueError("photo storage limit has been reached")

                for row in actually_removed:
                    removed_paths.append(_photo_path(self.photos_dir, row[1]))
                    connection.execute("DELETE FROM annotation_photos WHERE attachment_id = ?", (row[0],))

                if cleaned_note or cleaned_tags or remaining_photo_count:
                    connection.execute(
                        "INSERT INTO print_annotations(printer_scope, record_id, note, tags_json, updated_at) "
                        "VALUES(?, ?, ?, ?, ?) ON CONFLICT(printer_scope, record_id) DO UPDATE SET "
                        "note = excluded.note, tags_json = excluded.tags_json, updated_at = excluded.updated_at",
                        (scope, identifier, cleaned_note, json.dumps(cleaned_tags, ensure_ascii=False), timestamp),
                    )
                else:
                    connection.execute(
                        "DELETE FROM print_annotations WHERE printer_scope = ? AND record_id = ?",
                        (scope, identifier),
                    )

                for source, data, extension, media_type in additions:
                    attachment_id = uuid4().hex
                    relative_path = f"photos/{scope}/{_record_hash(identifier)}/{attachment_id}.{extension}"
                    target = _photo_path(self.photos_dir, relative_path)
                    _write_private(target, data, self.photos_dir)
                    created_files.append(target)
                    connection.execute(
                        "INSERT INTO annotation_photos(attachment_id, printer_scope, record_id, relative_path, "
                        "display_name, media_type, size_bytes, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            attachment_id,
                            scope,
                            identifier,
                            relative_path,
                            _safe_display_name(source.name),
                            media_type,
                            len(data),
                            timestamp,
                        ),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                for target in created_files:
                    target.unlink(missing_ok=True)
                raise
            finally:
                connection.close()
        for target in removed_paths:
            target.unlink(missing_ok=True)
        return self.get(identifier)

    def prune(self, valid_record_ids: Iterable[str]) -> int:
        """Remove annotations and photos whose matching history row expired."""
        valid = {_record_id(record_id) for record_id in valid_record_ids}
        with closing(connect(self.path)) as connection:
            try:
                _ensure_schema(connection)
                connection.commit()
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute(
                    "SELECT record_id FROM print_annotations WHERE printer_scope = ?", (self.printer_scope,)
                ).fetchall()
                expired = [row[0] for row in rows if row[0] not in valid]
                if not expired:
                    connection.commit()
                    return 0
                placeholders = ",".join("?" for _ in expired)
                photos = connection.execute(
                    f"SELECT relative_path FROM annotation_photos WHERE printer_scope = ? "
                    f"AND record_id IN ({placeholders})",
                    (self.printer_scope, *expired),
                ).fetchall()
                connection.execute(
                    f"DELETE FROM print_annotations WHERE printer_scope = ? AND record_id IN ({placeholders})",
                    (self.printer_scope, *expired),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
        for (relative_path,) in photos:
            _photo_path(self.photos_dir, relative_path).unlink(missing_ok=True)
        return len(expired)


def _write_private(path: Path, data: bytes, root: Path) -> None:
    directories: list[Path] = []
    current = path.parent
    while current == root or root in current.parents:
        if current.is_symlink():
            raise ValueError("photo storage cannot contain symbolic links")
        directories.append(current)
        if current == root:
            break
        current = current.parent
    if not directories or directories[-1] != root:
        raise ValueError("photo path is outside private storage")
    for directory in reversed(directories):
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".photo-", suffix=".tmp", delete=False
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
        try:
            path.chmod(0o600)
        except OSError:
            pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def validate_annotation_database(path: Path) -> dict[str, int]:
    """Validate a private annotation database and return referenced photos and sizes."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("annotation database is not a regular file")
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("annotation database failed integrity check")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("annotation database has broken photo ownership links")
            tables = {
                row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            if not {"annotation_meta", "print_annotations", "annotation_photos"}.issubset(tables):
                raise ValueError("annotation database schema is incomplete")
            version = connection.execute("SELECT value FROM annotation_meta WHERE key = 'schema_version'").fetchone()
            if version != (str(ANNOTATION_SCHEMA_VERSION),):
                raise ValueError("annotation database schema version is unsupported")
            records = connection.execute(
                "SELECT printer_scope, record_id, note, tags_json, updated_at FROM print_annotations"
            ).fetchall()
            known_records: set[tuple[str, str]] = set()
            for scope, record_id, note, tags_json, updated_at in records:
                if not isinstance(scope, str) or not re.fullmatch(r"[0-9a-f]{64}", scope):
                    raise ValueError("annotation database contains an invalid printer key")
                if not isinstance(record_id, str):
                    raise ValueError("annotation database contains an invalid record ID")
                identifier = _record_id(record_id)
                if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS or "\x00" in note:
                    raise ValueError("annotation database contains an invalid note")
                if not isinstance(tags_json, str):
                    raise ValueError("annotation database contains invalid tags")
                raw_tags = json.loads(tags_json)
                if not isinstance(raw_tags, list) or any(not isinstance(tag, str) for tag in raw_tags):
                    raise ValueError("annotation database contains invalid tags")
                if tuple(raw_tags) != normalize_tags(raw_tags):
                    raise ValueError("annotation database tags are not normalized")
                if not isinstance(updated_at, str) or datetime.fromisoformat(updated_at).tzinfo is None:
                    raise ValueError("annotation database contains an invalid update time")
                known_records.add((scope, identifier))
            photos = connection.execute(
                "SELECT printer_scope, record_id, relative_path, display_name, media_type, size_bytes, created_at "
                "FROM annotation_photos"
            ).fetchall()
    except (sqlite3.DatabaseError, OSError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("annotation database is invalid") from exc
    if any(type(row[5]) is not int or row[5] < 1 for row in photos):
        raise ValueError("annotation database contains an invalid photo size")
    if len(photos) > MAX_PHOTOS_TOTAL or sum(row[5] for row in photos) > MAX_PHOTO_STORAGE_BYTES:
        raise ValueError("annotation database exceeds photo storage limits")
    per_record: dict[tuple[str, str], int] = {}
    references: dict[str, int] = {}
    for scope, record_id, relative_path, display_name, media_type, size_bytes, created_at in photos:
        if not isinstance(record_id, str):
            raise ValueError("annotation database contains an invalid photo record ID")
        identifier = _record_id(record_id)
        key = (scope, identifier)
        match = _PHOTO_PATH.fullmatch(relative_path) if isinstance(relative_path, str) else None
        if (
            not isinstance(scope, str)
            or not isinstance(record_id, str)
            or key not in known_records
            or match is None
            or match.group(1) != scope
            or match.group(2) != _record_hash(identifier)
            or media_type != ("image/png" if match.group(4) == "png" else "image/jpeg")
            or not isinstance(display_name, str)
            or not 1 <= len(display_name) <= 120
            or any(ord(char) < 32 or char in "/\\" for char in display_name)
            or not isinstance(media_type, str)
            or type(size_bytes) is not int
            or not 1 <= size_bytes <= MAX_PHOTO_BYTES
            or not isinstance(created_at, str)
            or datetime.fromisoformat(created_at).tzinfo is None
        ):
            raise ValueError("annotation database contains an invalid photo reference")
        per_record[key] = per_record.get(key, 0) + 1
        if per_record[key] > MAX_PHOTOS_PER_RECORD:
            raise ValueError("annotation database exceeds the per-print photo limit")
        references[relative_path] = size_bytes
    return references


def validate_annotation_database_bytes(data: bytes) -> dict[str, int]:
    """Validate an in-memory archive database and return its photo references."""
    with TemporaryDirectory(prefix="kobra-annotations-check-") as directory:
        path = Path(directory) / "print-annotations.sqlite3"
        path.write_bytes(data)
        return validate_annotation_database(path)
