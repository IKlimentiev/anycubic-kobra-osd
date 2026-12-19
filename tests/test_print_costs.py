from __future__ import annotations

from pathlib import Path

from print_history import PrintRecord
from spool_catalog import add_spool, annotate_material_cost


def _record(spool_id: str, **overrides) -> PrintRecord:
    values = {
        "record_id": "record",
        "job": "part.gcode",
        "outcome": "completed",
        "completed_at": "2026-12-19T10:00:00+00:00",
        "start_observed": True,
        "material_usage": "100 g",
        "feed_locations": ("ace:1:0",),
        "feed_spool_ids": (("ace:1:0", spool_id),),
    }
    values.update(overrides)
    return PrintRecord(**values)


def test_material_cost_is_snapshotted_only_for_one_priced_physical_spool(tmp_path: Path):
    catalog = tmp_path / "spool-catalog.json"
    spool = add_spool(
        "PLA",
        "Red",
        remaining_grams=500,
        full_filament_grams=1000,
        purchase_price="24.00",
        currency="RUB",
        path=catalog,
    )

    estimated = annotate_material_cost(_record(spool["id"]), path=catalog)
    assert (estimated.material_cost, estimated.material_currency) == ("2.40", "RUB")

    ambiguous = annotate_material_cost(
        _record(
            spool["id"],
            feed_locations=("ace:1:0", "ace:1:1"),
            feed_spool_ids=(("ace:1:0", spool["id"]), ("ace:1:1", spool["id"])),
        ),
        path=catalog,
    )
    external = annotate_material_cost(
        _record(spool["id"], feed_locations=("external",), feed_spool_ids=(("external", spool["id"]),)),
        path=catalog,
    )
    unobserved = annotate_material_cost(_record(spool["id"], start_observed=False), path=catalog)
    assert ambiguous.material_cost == ""
    assert external.material_cost == ""
    assert unobserved.material_cost == ""
