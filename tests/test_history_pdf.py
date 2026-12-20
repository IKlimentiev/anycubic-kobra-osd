from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

import cli
from history_pdf import export_history_pdf
from print_history import PrintRecord
from reporting import write_private_report


def _record() -> PrintRecord:
    return PrintRecord(
        record_id="private-record-id",
        job="sample-job.3mf",
        outcome="completed",
        completed_at="2026-12-20T12:00:00+00:00",
        print_time="00:32:15",
        material="PLA",
        material_usage="12.5 g",
        material_usage_unit="g",
        printer="Kobra S1",
        feed_spool_ids=(("ace:1:0", "private-spool-id"),),
        source_record_id="private-source-id",
    )


def test_private_report_write_is_atomic_and_owner_only(tmp_path):
    destination = tmp_path / "history.pdf"
    destination.write_bytes(b"old")
    result = write_private_report(destination, ".pdf", lambda path: path.write_bytes(b"new report"))

    assert result == destination
    assert destination.read_bytes() == b"new report"
    assert destination.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [destination]


def test_private_report_rejects_application_database_target(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    destination = tmp_path / "data" / "kobra-osd" / "print-history-private.pdf"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"keep")

    with pytest.raises(ValueError, match="private application data"):
        write_private_report(destination, ".pdf", lambda path: path.write_bytes(b"bad"))


@pytest.mark.skipif(importlib.util.find_spec("matplotlib") is None, reason="reports extra is not installed")
def test_pdf_export_is_private_and_contains_a_valid_pdf_header(tmp_path):
    destination = export_history_pdf(tmp_path / "report.pdf", (_record(),), language="en")

    assert destination.read_bytes().startswith(b"%PDF-")
    assert destination.stat().st_mode & 0o777 == 0o600
    payload = destination.read_bytes()
    assert b"private-record-id" not in payload
    assert b"private-source-id" not in payload
    assert b"private-spool-id" not in payload


def test_cli_routes_selected_history_and_local_3mf_to_pdf(monkeypatch, tmp_path):
    record = _record()
    export = Mock()
    inspect_3mf = Mock(return_value={"file": "local.3mf", "plates": []})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kobra-osd",
            "--export-report",
            str(tmp_path / "history.pdf"),
            "--history-outcome",
            "completed",
            "--report-3mf",
            str(tmp_path / "local.3mf"),
            "--language",
            "en",
        ],
    )
    monkeypatch.setattr(cli, "read_history_records", lambda: (record,))
    monkeypatch.setattr(cli, "export_history_pdf", export)
    monkeypatch.setattr(cli, "inspect_3mf_statistics", inspect_3mf)
    monkeypatch.setattr(cli, "spool_event_rows", lambda records, *, language: ())

    cli.main()

    inspect_3mf.assert_called_once_with(Path(tmp_path / "local.3mf"))
    export.assert_called_once()
    args, kwargs = export.call_args
    assert args[1] == (record,)
    assert kwargs["language"] == "en"
    assert kwargs["project_estimates"] == ({"file": "local.3mf", "plates": []},)
