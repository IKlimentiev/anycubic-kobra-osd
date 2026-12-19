"""Private notes, bounded photo attachments, and retention for print records."""

from __future__ import annotations

import os
import struct
import zlib

import pytest

from print_annotations import (
    MAX_PHOTOS_PER_RECORD,
    PrintAnnotationStore,
    normalize_tags,
    validate_photo_data,
)
from print_history import PrintHistoryStore, PrintRecord


def _png(width: int = 2, height: int = 3) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    scanlines = b"".join(b"\x00" + b"\xff\x00\x00\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b"")
    )


def test_annotation_notes_tags_and_photos_are_separate_private_copy(tmp_path):
    database = tmp_path / "data" / "print-annotations.sqlite3"
    photo_root = tmp_path / "data" / "print-attachments"
    source = tmp_path / "owner-photo.png"
    source.write_bytes(_png())
    store = PrintAnnotationStore("cloud:42", path=database, photos_dir=photo_root)

    saved = store.update("cloud:record-1", note="  Good first layer\n  ", tags="PLA, bench, pla", add_photos=(source,))

    assert saved.note == "Good first layer"
    assert saved.tags == ("PLA", "bench")
    assert len(saved.photos) == 1
    stored_photo = photo_root / saved.photos[0].relative_path
    assert stored_photo.read_bytes() == source.read_bytes()
    assert stored_photo != source
    assert os.stat(database).st_mode & 0o777 == 0o600
    assert os.stat(stored_photo.parent).st_mode & 0o777 == 0o700
    assert os.stat(stored_photo).st_mode & 0o777 == 0o600

    updated = store.update("cloud:record-1", note="Rechecked", tags=saved.tags)
    assert updated.note == "Rechecked"
    assert len(updated.photos) == 1
    updated = store.update("cloud:record-1", note="", tags=(), add_photos=(source,))
    remaining = store.update(
        "cloud:record-1",
        note="",
        tags=(),
        remove_attachment_ids=(updated.photos[0].attachment_id,),
    )
    assert remaining.note == ""
    assert len(remaining.photos) == 1


def test_annotation_scopes_pruning_and_photo_removal_are_isolated(tmp_path):
    database = tmp_path / "print-annotations.sqlite3"
    photo_root = tmp_path / "print-attachments"
    source = tmp_path / "frame.png"
    source.write_bytes(_png())
    first = PrintAnnotationStore("192.0.2.10", path=database, photos_dir=photo_root)
    second = PrintAnnotationStore("192.0.2.11", path=database, photos_dir=photo_root)
    saved = first.update("record-1", note="Keep", tags=("test",), add_photos=(source,))
    first.update("record-2", note="Keep second job", tags=())
    second.update("record-1", note="Other printer", tags=())

    assert first.prune(("record-2",)) == 1
    assert first.get("record-1").note == ""
    assert first.get("record-2").note == "Keep second job"
    assert second.get("record-1").note == "Other printer"
    assert not (photo_root / saved.photos[0].relative_path).exists()


def test_cloud_history_upsert_does_not_replace_owner_annotation(tmp_path):
    history = PrintHistoryStore(path=tmp_path / "history.sqlite3")
    annotations = PrintAnnotationStore(
        "cloud:42",
        path=tmp_path / "print-annotations.sqlite3",
        photos_dir=tmp_path / "print-attachments",
    )
    history.add(
        PrintRecord(
            record_id="cloud:42:project:9",
            job="gear-cover.gcode",
            outcome="completed",
            completed_at="2026-12-19T10:00:00+00:00",
            record_source="cloud",
            source_record_id="9",
        )
    )
    annotations.update("cloud:42:project:9", note="Clean surface", tags="PLA, repeat")

    history.add(
        PrintRecord(
            record_id="cloud:42:project:9",
            job="gear-cover.gcode",
            outcome="completed",
            completed_at="2026-12-19T10:00:00+00:00",
            material="PLA",
            record_source="cloud",
            source_record_id="9",
        )
    )

    assert history.records[0].material == "PLA"
    assert annotations.get("cloud:42:project:9").note == "Clean surface"
    assert annotations.get("cloud:42:project:9").tags == ("PLA", "repeat")


def test_photo_limits_and_invalid_images_do_not_partially_update(tmp_path):
    store = PrintAnnotationStore("printer", path=tmp_path / "notes.sqlite3", photos_dir=tmp_path / "photos")
    sources = []
    for index in range(MAX_PHOTOS_PER_RECORD + 1):
        source = tmp_path / f"{index}.png"
        source.write_bytes(_png())
        sources.append(source)

    with pytest.raises(ValueError, match="at most 3 photos"):
        store.update("record", note="draft", tags=(), add_photos=sources)
    assert store.get("record").note == ""
    photo_root = tmp_path / "photos"
    if photo_root.exists():
        assert not list(photo_root.rglob("*.png"))
    with pytest.raises(ValueError, match="JPEG and PNG"):
        validate_photo_data(b"<svg></svg>")
    with pytest.raises(ValueError, match="dimensions"):
        validate_photo_data(_png(width=6000, height=5000))


def test_tags_are_bounded_and_case_insensitively_unique():
    assert normalize_tags("PLA, bench; pla\n") == ("PLA", "bench")
    with pytest.raises(ValueError, match="at most 12"):
        normalize_tags([f"tag-{index}" for index in range(13)])
    with pytest.raises(ValueError, match="32 visible"):
        normalize_tags("x" * 33)
