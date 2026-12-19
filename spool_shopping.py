"""Conservative shopping-list calculations for the local spool catalogue."""

from __future__ import annotations

import csv
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Mapping

from print_history import history_path
from spool_inventory import inventory_path


def _category_key(material: Any, color: Any) -> tuple[str, str]:
    return (" ".join(str(material or "").split()).casefold(), " ".join(str(color or "").split()).casefold())


def _finite_nonnegative(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _saved_price_references(spools: Iterable[Mapping[str, Any]], shortage_grams: float) -> tuple[dict[str, Any], ...]:
    """Estimate package counts from saved spool prices; these are not live quotes."""
    best: dict[str, tuple[Decimal, Decimal, Decimal, str]] = {}
    for spool in spools:
        currency = str(spool.get("currency") or "").upper()
        full = _finite_nonnegative(spool.get("full_filament_grams"))
        try:
            price = Decimal(str(spool.get("purchase_price")))
        except InvalidOperation:
            continue
        if not price.is_finite() or price < 0 or price > Decimal("1000000000"):
            continue
        try:
            rounded_price = price.quantize(Decimal("0.01"))
        except InvalidOperation:
            continue
        if (
            not full
            or not math.isfinite(full)
            or price != rounded_price
            or len(currency) != 3
            or not currency.isascii()
            or not currency.isalpha()
        ):
            continue
        full_decimal = Decimal(str(full))
        unit_cost = price / full_decimal
        current = best.get(currency)
        if current is None or unit_cost < current[0]:
            best[currency] = (unit_cost, full_decimal, rounded_price, str(spool.get("id") or ""))
    references = []
    for currency, (_unit_cost, full, price, spool_id) in sorted(best.items()):
        packs = (Decimal(str(shortage_grams)) / full).to_integral_value(rounding=ROUND_CEILING)
        total = (packs * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        references.append(
            {
                "currency": currency,
                "package_grams": float(full),
                "package_price": format(price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f"),
                "package_count": int(packs),
                "estimated_total": format(total, ".2f"),
                "source_spool_id": spool_id,
                "source": "saved_spool_price_reference",
            }
        )
    return tuple(references)


def build_shopping_list(
    spools: Iterable[Mapping[str, Any]], minimums: Iterable[Mapping[str, Any]]
) -> tuple[dict[str, Any], ...]:
    """Compare configured material/color minima with locally known remaining grams.

    Unknown spool weights never become zero-valued stock. When an unknown spool
    could satisfy a minimum, the exact quantity to buy is left unknown.
    """
    spool_rows = [dict(item) for item in spools]
    by_category: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for spool in spool_rows:
        key = _category_key(spool.get("material"), spool.get("color"))
        if all(key):
            by_category.setdefault(key, []).append(spool)

    configured: dict[tuple[str, str], dict[str, Any]] = {}
    for item in minimums:
        material, color = str(item.get("material") or "").strip(), str(item.get("color") or "").strip()
        minimum = _finite_nonnegative(item.get("minimum_grams"))
        key = _category_key(material, color)
        if not material or not color or minimum is None or minimum <= 0 or not all(key):
            continue
        configured[key] = {"material": material, "color": color, "minimum_grams": minimum}

    result: list[dict[str, Any]] = []
    for key, threshold in sorted(configured.items()):
        category_spools = by_category.get(key, [])
        known_values: list[float] = []
        unknown_count = 0
        sources: set[str] = set()
        for spool in category_spools:
            grams = _finite_nonnegative(spool.get("remaining_grams"))
            if grams is None:
                unknown_count += 1
                continue
            known_values.append(grams)
            sources.add(str(spool.get("remaining_source") or "known"))
        known_stock = round(sum(known_values), 1)
        minimum = float(threshold["minimum_grams"])
        known_gap = round(max(0.0, minimum - known_stock), 1)
        if known_gap == 0:
            status, exact_gap = "met", 0.0
        elif unknown_count:
            status, exact_gap = "unknown", None
        else:
            status, exact_gap = "short", known_gap
        row = {
            **threshold,
            "known_stock_grams": known_stock,
            "unknown_spool_count": unknown_count,
            "known_gap_grams": known_gap,
            "shortage_grams": exact_gap,
            "status": status,
            "remaining_sources": tuple(sorted(sources)),
            "price_references": _saved_price_references(category_spools, exact_gap)
            if exact_gap is not None and exact_gap > 0
            else (),
        }
        result.append(row)
    return tuple(result)


def project_estimate_rows(statistics: Mapping[str, Any], plate_number: int) -> tuple[dict[str, Any], ...]:
    """Return explicitly selected slicer estimates without assigning spool/material identity."""
    selected = next(
        (
            plate
            for plate in statistics.get("plates", ())
            if isinstance(plate, Mapping) and plate.get("plate") == plate_number
        ),
        None,
    )
    if selected is None:
        return ()
    estimates = selected.get("estimates")
    filaments = estimates.get("filaments") if isinstance(estimates, Mapping) else None
    filament_rows = filaments if isinstance(filaments, list) else ()
    rows = []
    has_filament_weight = False
    for filament in filament_rows:
        if not isinstance(filament, Mapping):
            continue
        filament_id = filament.get("id")
        for field, unit in (("weight_grams", "g"), ("length_mm", "mm")):
            amount = _finite_nonnegative(filament.get(field))
            if amount is None:
                continue
            has_filament_weight = has_filament_weight or unit == "g"
            rows.append(
                {
                    "project": str(statistics.get("file") or ""),
                    "plate": plate_number,
                    "filament_id": filament_id,
                    "quantity": amount,
                    "unit": unit,
                    "source": str(selected.get("estimate_source") or "slicer statistics metadata"),
                    "material": None,
                    "color": None,
                    "scope": "filament",
                }
            )
    if isinstance(estimates, Mapping) and not has_filament_weight:
        total_weight = _finite_nonnegative(estimates.get("filament_weight_grams"))
        if total_weight is not None:
            rows.append(
                {
                    "project": str(statistics.get("file") or ""),
                    "plate": plate_number,
                    "filament_id": None,
                    "quantity": total_weight,
                    "unit": "g",
                    "source": str(selected.get("estimate_source") or "slicer statistics metadata"),
                    "material": None,
                    "color": None,
                    "scope": "plate_total",
                }
            )
    return tuple(rows)


def _csv_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return "'" + value if value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")) else value


def export_shopping_csv(
    destination: Path,
    shopping_rows: Iterable[Mapping[str, Any]],
    estimate_rows: Iterable[Mapping[str, Any]] = (),
) -> None:
    """Write a private CSV with inventory and selected project estimates in separate rows."""
    destination = destination.expanduser()
    if destination.suffix.casefold() != ".csv":
        raise ValueError("shopping list export requires a .csv filename")
    ledger_path = inventory_path()
    records_path = history_path()
    protected_paths = {
        ledger_path.resolve(),
        ledger_path.with_name("spool-inventory.json").resolve(),
        ledger_path.with_name("spool-catalog.json").resolve(),
        records_path.resolve(),
        records_path.with_suffix(".json").resolve(),
    }
    if destination.resolve() in protected_paths:
        raise ValueError("CSV destination cannot replace local application data")
    columns = (
        "row_type",
        "material",
        "color",
        "known_stock_grams",
        "unknown_spool_count",
        "minimum_grams",
        "known_gap_grams",
        "shortage_grams",
        "status",
        "remaining_sources",
        "currency",
        "package_grams",
        "package_price",
        "package_count",
        "estimated_total",
        "project",
        "plate",
        "filament_id",
        "estimate_scope",
        "quantity",
        "unit",
        "estimate_source",
        "price_source_spool_id",
    )
    output: list[dict[str, Any]] = []
    for row in shopping_rows:
        base = {
            "row_type": "inventory_minimum",
            "material": row.get("material"),
            "color": row.get("color"),
            "known_stock_grams": row.get("known_stock_grams"),
            "unknown_spool_count": row.get("unknown_spool_count"),
            "minimum_grams": row.get("minimum_grams"),
            "known_gap_grams": row.get("known_gap_grams"),
            "shortage_grams": row.get("shortage_grams"),
            "status": row.get("status"),
            "remaining_sources": ", ".join(row.get("remaining_sources", ())),
        }
        output.append(base)
        for reference in row.get("price_references", ()):
            output.append(
                {
                    **base,
                    "row_type": "saved_price_reference",
                    "currency": reference.get("currency"),
                    "package_grams": reference.get("package_grams"),
                    "package_price": reference.get("package_price"),
                    "package_count": reference.get("package_count"),
                    "estimated_total": reference.get("estimated_total"),
                    "price_source_spool_id": reference.get("source_spool_id"),
                }
            )
    for row in estimate_rows:
        output.append(
            {
                "row_type": "selected_slicer_estimate",
                "project": row.get("project"),
                "plate": row.get("plate"),
                "filament_id": row.get("filament_id"),
                "estimate_scope": row.get("scope"),
                "quantity": row.get("quantity"),
                "unit": row.get("unit"),
                "estimate_source": row.get("source"),
            }
        )
    destination.parent.mkdir(parents=False, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8-sig",
            newline="",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                pass
            writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
            writer.writeheader()
            for row in output:
                writer.writerow({key: _csv_text(row.get(key)) for key in columns})
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, destination)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
