from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

import cli
from history_xlsx import export_history_xlsx
from print_history import PrintRecord


def _record(**overrides) -> PrintRecord:
    values = {
        "record_id": "private-record-id",
        "job": "sample-job.3mf",
        "outcome": "completed",
        "completed_at": "2026-12-20T12:00:00+00:00",
        "print_time": "00:32:15",
        "material": "PLA",
        "material_usage": "12.5 g",
        "material_usage_unit": "g",
        "printer": "Kobra S1",
        "feed_spool_ids": (("ace:1:0", "private-spool-id"),),
        "source_record_id": "private-source-id",
    }
    values.update(overrides)
    return PrintRecord(**values)


@pytest.mark.skipif(importlib.util.find_spec("xlsxwriter") is None, reason="xlsx extra is not installed")
def test_xlsx_export_is_private_safe_and_keeps_user_text_as_text(tmp_path):
    destination = export_history_xlsx(
        tmp_path / "report.xlsx",
        (
            _record(job='=HYPERLINK("https://example.invalid","click")'),
            _record(
                job="next-job",
                completed_at="2026-12-27T09:00:00+00:00",
                material_usage="18.4 mm",
                material_usage_unit="mm",
            ),
        ),
        language="en",
        spool_events=(
            {"spool": "PLA black", "at": "2026-12-20T12:00:00Z", "action": "usage", "id": "private-spool-id"},
        ),
        project_estimates=(
            {
                "file": "/local/private/sliced-project.3mf",
                "plates": [
                    {
                        "plate": 1,
                        "estimates": {
                            "print_time_seconds": 1500,
                            "filament_weight_grams": 22.4,
                            "filaments": [{"length_mm": 110.2}],
                        },
                    }
                ],
            },
        ),
    )

    assert destination.stat().st_mode & 0o777 == 0o600
    with ZipFile(destination) as archive:
        workbook = archive.read("xl/workbook.xml").decode()
        assert all(name in workbook for name in ("Overview", "Jobs", "Materials", "Spools", "Slicer estimates"))
        overview_sheet = archive.read("xl/worksheets/sheet1.xml").decode()
        assert 'fitToPage="1"' in overview_sheet
        assert 'fitToHeight="0"' not in overview_sheet
        sheet_xml = "".join(
            archive.read(name).decode()
            for name in archive.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        shared_strings = archive.read("xl/sharedStrings.xml").decode()
        assert "<f" not in sheet_xml
        assert "private-record-id" not in shared_strings
        assert "private-source-id" not in shared_strings
        assert "private-spool-id" not in shared_strings
        assert '=HYPERLINK("https://example.invalid","click")' in shared_strings
        assert "Slicer" in shared_strings
        relationships = "".join(archive.read(name).decode() for name in archive.namelist() if name.endswith(".rels"))
        assert "hyperlink" not in relationships.casefold()
        assert 'TargetMode="External"' not in relationships
        assert any(name.startswith("xl/charts/chart") for name in archive.namelist())


@pytest.mark.skipif(importlib.util.find_spec("xlsxwriter") is None, reason="xlsx extra is not installed")
def test_xlsx_export_supports_an_empty_history(tmp_path):
    destination = export_history_xlsx(tmp_path / "empty.xlsx", ())
    with ZipFile(destination) as archive:
        assert archive.testzip() is None
        assert "Обзор".encode() in archive.read("xl/workbook.xml")


def test_cli_routes_selected_history_and_local_3mf_to_xlsx(monkeypatch, tmp_path):
    record = _record()
    export = Mock()
    inspect_3mf = Mock(return_value={"file": "local.3mf", "plates": []})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kobra-osd",
            "--export-xlsx",
            str(tmp_path / "history.xlsx"),
            "--history-outcome",
            "completed",
            "--report-3mf",
            str(tmp_path / "local.3mf"),
            "--language",
            "en",
        ],
    )
    monkeypatch.setattr(cli, "read_history_records", lambda: (record,))
    monkeypatch.setattr(cli, "export_history_xlsx", export)
    monkeypatch.setattr(cli, "inspect_3mf_statistics", inspect_3mf)
    monkeypatch.setattr(cli, "spool_event_rows", lambda records, *, language: ())

    cli.main()

    inspect_3mf.assert_called_once_with(Path(tmp_path / "local.3mf"))
    export.assert_called_once()
    args, kwargs = export.call_args
    assert args[1] == (record,)
    assert kwargs["language"] == "en"
    assert kwargs["project_estimates"] == ({"file": "local.3mf", "plates": []},)


def test_xlsx_command_is_part_of_private_history_startup(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--export-xlsx", str(tmp_path / "history.xlsx")])
    monkeypatch.setattr(cli, "read_history_records", lambda: ())
    export = Mock()
    monkeypatch.setattr(cli, "export_history_xlsx", export)
    monkeypatch.setattr(cli, "spool_event_rows", lambda records, *, language: ())
    cli.main()
    export.assert_called_once()
