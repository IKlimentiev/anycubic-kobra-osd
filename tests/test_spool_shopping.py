from __future__ import annotations

import csv
import json
import stat
import zipfile
from pathlib import Path

import pytest

from data_archive import _validate_spool_json, _validate_spool_sqlite
from local_store import read_document, write_document
from printer_files import inspect_3mf_statistics
from spool_catalog import list_material_minimums, set_material_minimum
from spool_shopping import build_shopping_list, export_shopping_csv, project_estimate_rows


def _minimum(material: str = "PLA", color: str = "Blue", grams: float = 1000) -> dict[str, object]:
    return {"material": material, "color": color, "minimum_grams": grams}


def _spool(
    grams: float | None,
    *,
    material: str = "PLA",
    color: str = "Blue",
    full: float | None = 1000,
    price: str | None = "20.00",
    currency: str | None = "EUR",
) -> dict[str, object]:
    return {
        "id": f"{material}-{color}-{grams}",
        "material": material,
        "color": color,
        "remaining_grams": grams,
        "remaining_source": "manual" if grams is not None else "unknown",
        "full_filament_grams": full,
        "purchase_price": price,
        "currency": currency,
    }


def test_unknown_remainder_is_not_zero_or_an_exact_shortage():
    rows = build_shopping_list((_spool(400), _spool(None)), (_minimum(),))

    assert rows[0]["known_stock_grams"] == 400
    assert rows[0]["unknown_spool_count"] == 1
    assert rows[0]["known_gap_grams"] == 600
    assert rows[0]["shortage_grams"] is None
    assert rows[0]["status"] == "unknown"
    assert rows[0]["price_references"] == ()


def test_known_shortage_and_prices_are_kept_separate_by_currency():
    spools = (
        _spool(250, full=1000, price="20.00", currency="RUB"),
        _spool(150, full=500, price="15.00", currency="RUB"),
        _spool(0, full=1000, price="10.00", currency="EUR"),
        _spool(0, full=None, price=None, currency=None, color="Red"),
    )
    rows = build_shopping_list(spools, (_minimum(grams=1000),))

    assert len(rows) == 1
    assert rows[0]["known_stock_grams"] == 400
    assert rows[0]["shortage_grams"] == 600
    assert rows[0]["status"] == "short"
    refs = {item["currency"]: item for item in rows[0]["price_references"]}
    assert set(refs) == {"EUR", "RUB"}
    assert refs["EUR"]["estimated_total"] == "10.00"
    assert refs["RUB"]["estimated_total"] == "20.00"
    assert refs["RUB"]["package_count"] == 1


def test_known_stock_meeting_minimum_is_not_blocked_by_an_unknown_spool():
    rows = build_shopping_list((_spool(1200), _spool(None)), (_minimum(),))

    assert rows[0]["status"] == "met"
    assert rows[0]["shortage_grams"] == 0
    assert rows[0]["unknown_spool_count"] == 1


def test_invalid_or_unrepresentable_spool_values_stay_unknown():
    huge = _spool(10**400, price="NaN")
    rows = build_shopping_list((huge,), (_minimum(),))

    assert rows[0]["known_stock_grams"] == 0
    assert rows[0]["unknown_spool_count"] == 1
    assert rows[0]["shortage_grams"] is None
    assert rows[0]["price_references"] == ()

    invalid_price = _spool(0, price="NaN")
    priced_rows = build_shopping_list((invalid_price,), (_minimum(),))
    assert priced_rows[0]["shortage_grams"] == 1000
    assert priced_rows[0]["price_references"] == ()


def test_material_minimums_are_canonical_and_persist_in_json_and_sqlite(tmp_path: Path):
    for path in (tmp_path / "spool-catalog.json", tmp_path / "spool-ledger.sqlite3"):
        set_material_minimum(" PLA ", "  Blue  ", 850, path=path)
        set_material_minimum("pla", "blue", 900, path=path)

        assert list_material_minimums(path=path) == ({"material": "pla", "color": "blue", "minimum_grams": 900.0},)
        assert set_material_minimum("PLA", "Blue", 0, path=path) == ()


@pytest.mark.parametrize("amount", [-1, 100001, 12.34, float("nan"), float("inf")])
def test_material_minimum_rejects_invalid_values(tmp_path: Path, amount: float):
    with pytest.raises(ValueError):
        set_material_minimum("PLA", "Blue", amount, path=tmp_path / "spool-catalog.json")


def test_project_estimates_keep_units_and_plate_selection_separate():
    stats = {
        "file": "part.gcode.3mf",
        "plates": [
            {
                "plate": 1,
                "estimate_source": "slicer statistics metadata",
                "estimates": {
                    "filaments": [
                        {"id": 1, "weight_grams": 12.5, "length_mm": 3456},
                        {"id": 2, "weight_grams": None, "length_mm": 1234},
                    ]
                },
            },
            {"plate": 2, "estimates": {"filaments": [{"id": 1, "weight_grams": 99, "length_mm": None}]}},
        ],
    }

    first_plate = project_estimate_rows(stats, 1)
    assert [(row["filament_id"], row["quantity"], row["unit"]) for row in first_plate] == [
        (1, 12.5, "g"),
        (1, 3456, "mm"),
        (2, 1234, "mm"),
    ]
    assert all(row["material"] is None and row["color"] is None for row in first_plate)
    assert [row["quantity"] for row in project_estimate_rows(stats, 2)] == [99]


def test_local_3mf_statistics_can_be_selected_as_an_explicit_estimate(tmp_path: Path):
    project = tmp_path / "part.gcode.3mf"
    payload = {
        "version": 1,
        "generator": "test slicer",
        "units": {"time": "s", "weight": "g", "length": "mm"},
        "summary": {
            "time": 60,
            "weight": 12,
            "filaments": [{"id": 1, "weight": 12, "length": 3456}],
        },
    }
    with zipfile.ZipFile(project, "w") as archive:
        archive.writestr("Metadata/plate_1.statistics.json", json.dumps(payload))

    statistics = inspect_3mf_statistics(project)
    rows = project_estimate_rows(statistics, 1)

    assert [(row["quantity"], row["unit"]) for row in rows] == [(12, "g"), (3456, "mm")]
    assert not project_estimate_rows(statistics, 2)


def test_project_estimate_falls_back_to_unattributed_plate_weight():
    rows = project_estimate_rows(
        {
            "file": "project.3mf",
            "plates": [
                {
                    "plate": 2,
                    "estimates": {"filament_weight_grams": 42.5, "filaments": []},
                }
            ],
        },
        2,
    )

    assert len(rows) == 1
    assert rows[0]["quantity"] == 42.5
    assert rows[0]["unit"] == "g"
    assert rows[0]["filament_id"] is None
    assert rows[0]["material"] is None
    assert rows[0]["scope"] == "plate_total"


def test_export_keeps_slicer_estimates_separate_and_protects_text_cells(tmp_path: Path):
    destination = tmp_path / "shopping.csv"
    rows = build_shopping_list((_spool(0, material="=PLA"),), (_minimum("=PLA", "Blue", 500),))
    estimates = project_estimate_rows(
        {
            "file": "=project.3mf",
            "plates": [
                {
                    "plate": 1,
                    "estimate_source": "slicer statistics metadata",
                    "estimates": {"filaments": [{"id": 1, "weight_grams": 12, "length_mm": 100}]},
                }
            ],
        },
        1,
    )
    export_shopping_csv(destination, rows, estimates)

    with destination.open(encoding="utf-8-sig", newline="") as stream:
        exported = list(csv.DictReader(stream))
    assert [row["row_type"] for row in exported] == [
        "inventory_minimum",
        "saved_price_reference",
        "selected_slicer_estimate",
        "selected_slicer_estimate",
    ]
    assert exported[0]["material"] == "'=PLA"
    assert exported[2]["project"] == "'=project.3mf"
    assert exported[2]["unit"] == "g"
    assert exported[2]["estimate_scope"] == "filament"
    assert exported[3]["unit"] == "mm"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_export_rejects_application_data_paths_and_non_csv_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ledger = tmp_path / "spool-ledger.sqlite3"
    history = tmp_path / "print-history.sqlite3"
    monkeypatch.setattr("spool_shopping.inventory_path", lambda: ledger)
    monkeypatch.setattr("spool_shopping.history_path", lambda: history)

    with pytest.raises(ValueError):
        export_shopping_csv(ledger, ())
    with pytest.raises(ValueError):
        export_shopping_csv(tmp_path / "shopping.json", ())


def test_sqlite_document_rejects_invalid_minimum_rows(tmp_path: Path):
    path = tmp_path / "spool-ledger.sqlite3"
    payload = {"version": 1, "spools": {}, "assignments": {}, "events": [], "minimums": []}
    write_document(path, "catalog", payload)
    assert read_document(path, "catalog") == payload
    payload["minimums"] = [{"material": "PLA", "color": "Blue", "minimum_grams": True}]
    with pytest.raises(ValueError):
        write_document(path, "catalog", payload)


def test_archive_validates_and_preserves_material_minimums(tmp_path: Path):
    catalog = {
        "version": 1,
        "spools": {},
        "assignments": {},
        "events": [],
        "minimums": [{"material": "PLA", "color": "Blue", "minimum_grams": 850.5}],
    }
    assert _validate_spool_json(json.dumps(catalog).encode(), kind="catalog") == catalog
    path = tmp_path / "spool-ledger.sqlite3"
    write_document(path, "inventory", {"version": 1, "slots": {}})
    write_document(path, "catalog", catalog)

    _validate_spool_sqlite(path)

    assert read_document(path, "catalog") == catalog
