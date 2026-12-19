"""Transactional storage migrations, bounds, and row-level updates."""

from __future__ import annotations

from dataclasses import asdict
import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from local_store import read_document, write_document
from print_history import MAX_RECORDS, HISTORY_VERSION, PrintHistoryStore, PrintRecord, read_history_records
from spool_catalog import _read_payload
from spool_inventory import read_inventory


def _record(record_id: str, *, age_days: int = 0, job: str | None = None) -> PrintRecord:
    completed = datetime.now(UTC) - timedelta(days=age_days)
    return PrintRecord(
        record_id,
        job or f"{record_id}.gcode",
        "completed",
        completed.isoformat(timespec="seconds"),
        printer="Kobra S1",
    )


def _inventory(remaining: float) -> dict[str, object]:
    return {
        "version": 1,
        "slots": {"default:1:1": {"remaining_grams": remaining, "baseline_at": "2026-12-19T10:00:00+00:00"}},
    }


def _catalog(remaining: float, events: list[dict[str, object]]) -> dict[str, object]:
    return {
        "version": 1,
        "spools": {"spool-one": {"id": "spool-one", "remaining_grams": remaining}},
        "assignments": {"default:1:1": {"spool_id": "spool-one", "assigned_at": "2026-12-19T10:00:00+00:00"}},
        "events": events,
        "minimums": [],
    }


class PrintHistoryStorageTests(unittest.TestCase):
    def test_legacy_json_history_import_is_once_only_and_keeps_source_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "print-history.sqlite3"
            legacy = path.with_suffix(".json")
            record = _record("from-json")
            legacy.write_text(json.dumps({"version": HISTORY_VERSION, "records": [asdict(record)]}), encoding="utf-8")

            self.assertEqual(read_history_records(path), (record,))
            self.assertTrue(legacy.is_file())
            self.assertEqual(read_history_records(path), (record,))
            with sqlite3.connect(path) as connection:
                marker = connection.execute(
                    "SELECT value FROM store_meta WHERE key = 'legacy_history_imported'"
                ).fetchone()
                count = connection.execute("SELECT COUNT(*) FROM print_history").fetchone()[0]
            self.assertEqual(marker, ("1",))
            self.assertEqual(count, 1)

    def test_v1_database_migrates_and_incremental_writes_preserve_other_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "print-history.sqlite3"
            old_record = _record("old")
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "CREATE TABLE print_history (record_id TEXT PRIMARY KEY, completed_at TEXT NOT NULL, payload TEXT NOT NULL)"
                )
                connection.execute("CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                connection.execute(
                    "INSERT INTO print_history(record_id, completed_at, payload) VALUES(?, ?, ?)",
                    (old_record.record_id, old_record.completed_at, json.dumps(asdict(old_record))),
                )

            first = PrintHistoryStore(path=path, retention_days=0)
            second = PrintHistoryStore(path=path, retention_days=0)
            first.add(_record("first"))
            second.add(_record("second"))
            second.add(_record("second", job="replacement.gcode"))
            records = PrintHistoryStore(path=path, retention_days=0).records

            self.assertEqual({record.record_id for record in records}, {"old", "first", "second"})
            self.assertEqual(
                next(record for record in records if record.record_id == "second").job, "replacement.gcode"
            )
            with sqlite3.connect(path) as connection:
                meta = dict(connection.execute("SELECT key, value FROM store_meta"))
                indexes = {row[1] for row in connection.execute("PRAGMA index_list(print_history)")}
                columns = {row[1] for row in connection.execute("PRAGMA table_info(print_history)")}
            self.assertEqual(meta["history_schema_version"], "2")
            self.assertIn("completed_at_sort", columns)
            self.assertIn("print_history_completed_at_sort", indexes)
            self.assertIn("print_history_source", indexes)

    def test_retention_and_500_row_cap_are_applied_in_sql(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "print-history.sqlite3"
            store = PrintHistoryStore(path=path, retention_days=0)
            with sqlite3.connect(path) as connection:
                for index in range(MAX_RECORDS + 2):
                    record = _record(f"record-{index:04d}")
                    connection.execute(
                        "INSERT INTO print_history(record_id, completed_at, completed_at_sort, outcome, printer, "
                        "record_source, source_record_id, payload) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            record.record_id,
                            record.completed_at,
                            record.completed_at,
                            record.outcome,
                            record.printer,
                            record.record_source,
                            record.source_record_id,
                            json.dumps(asdict(record)),
                        ),
                    )
            store = PrintHistoryStore(path=path, retention_days=0)
            self.assertEqual(len(store.records), MAX_RECORDS)
            self.assertEqual(len(store.records), 500)
            old = _record("old-record", age_days=100)
            store.add(old)
            store.set_retention(30)
            self.assertNotIn("old-record", {record.record_id for record in store.records})

    def test_failed_record_insert_rolls_back_without_dropping_existing_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "print-history.sqlite3"
            store = PrintHistoryStore(path=path, retention_days=0)
            store.add(_record("kept"))
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_history_insert BEFORE INSERT ON print_history "
                    "BEGIN SELECT RAISE(FAIL, 'test failure'); END"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                store.add(_record("rejected"))
            self.assertEqual(
                {item.record_id for item in PrintHistoryStore(path=path, retention_days=0).records}, {"kept"}
            )


class SpoolLedgerStorageTests(unittest.TestCase):
    def test_failed_legacy_migration_keeps_original_documents(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spool-ledger.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.execute("CREATE TABLE documents (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                connection.executemany(
                    "INSERT INTO documents(key, payload) VALUES(?, ?)",
                    (("inventory", json.dumps(_inventory(850))), ("catalog", "invalid-json")),
                )

            with self.assertRaises(sqlite3.DatabaseError):
                read_document(path, "inventory")
            with sqlite3.connect(path) as connection:
                documents = dict(connection.execute("SELECT key, payload FROM documents"))
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(documents["catalog"], "invalid-json")
            self.assertEqual(json.loads(documents["inventory"]), _inventory(850))
            self.assertEqual(tables, {"documents"})

    def test_legacy_json_sidecars_still_import_once_without_being_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            path = data_dir / "spool-ledger.sqlite3"
            inventory_file = data_dir / "spool-inventory.json"
            catalog_file = data_dir / "spool-catalog.json"
            event = {"at": "2026-12-19T10:00:00+00:00", "spool_id": "spool-one", "action": "created"}
            inventory_file.write_text(json.dumps(_inventory(850)), encoding="utf-8")
            catalog_file.write_text(json.dumps(_catalog(850, [event])), encoding="utf-8")

            self.assertEqual(read_inventory(path)["default:1:1"]["remaining_grams"], 850)
            self.assertEqual(_read_payload(path)["events"], [event])
            self.assertTrue(inventory_file.is_file())
            self.assertTrue(catalog_file.is_file())
            with sqlite3.connect(path) as connection:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("documents", tables)
            self.assertIn("spool_inventory_slots", tables)
            self.assertIn("spool_catalog_spools", tables)

    def test_legacy_documents_migrate_to_indexed_rows_and_events_append_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spool-ledger.sqlite3"
            first_event = {"at": "2026-12-19T10:00:00+00:00", "spool_id": "spool-one", "action": "assigned"}
            legacy_catalog = _catalog(850, [first_event])
            legacy_catalog.pop("minimums")
            with sqlite3.connect(path) as connection:
                connection.execute("CREATE TABLE documents (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                connection.executemany(
                    "INSERT INTO documents(key, payload) VALUES(?, ?)",
                    (
                        ("inventory", json.dumps(_inventory(850))),
                        ("catalog", json.dumps(legacy_catalog)),
                    ),
                )

            self.assertEqual(read_document(path, "inventory"), _inventory(850))
            self.assertEqual(read_document(path, "catalog"), _catalog(850, [first_event]))
            with sqlite3.connect(path) as connection:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                indexes = {row[1] for row in connection.execute("PRAGMA index_list(spool_events)")}
                first_event_id = connection.execute("SELECT event_id FROM spool_events").fetchone()[0]
            self.assertNotIn("documents", tables)
            self.assertIn("spool_inventory_slots", tables)
            self.assertIn("spool_catalog_spools", tables)
            self.assertIn("spool_assignments", tables)
            self.assertIn("spool_events_spool_id", indexes)

            second_event = {"at": "2026-12-19T10:01:00+00:00", "spool_id": "spool-one", "action": "weighed"}
            write_document(path, "catalog", _catalog(800, [first_event, second_event]))
            with sqlite3.connect(path) as connection:
                event_ids = [
                    row[0] for row in connection.execute("SELECT event_id FROM spool_events ORDER BY event_id")
                ]
            self.assertEqual(event_ids[0], first_event_id)
            self.assertGreater(event_ids[1], event_ids[0])
            self.assertEqual(read_document(path, "catalog"), _catalog(800, [first_event, second_event]))

    def test_failed_catalog_transaction_keeps_previous_rows_and_event_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "spool-ledger.sqlite3"
            first_event = {"at": "2026-12-19T10:00:00+00:00", "spool_id": "spool-one", "action": "assigned"}
            write_document(path, "catalog", _catalog(850, [first_event]))
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "CREATE TRIGGER reject_event_insert BEFORE INSERT ON spool_events "
                    "BEGIN SELECT RAISE(FAIL, 'test failure'); END"
                )
            changed = _catalog(
                300,
                [first_event, {"at": "2026-12-19T10:02:00+00:00", "spool_id": "spool-one", "action": "used"}],
            )
            with self.assertRaises(sqlite3.IntegrityError):
                write_document(path, "catalog", changed)
            self.assertEqual(read_document(path, "catalog"), _catalog(850, [first_event]))


if __name__ == "__main__":
    unittest.main()
