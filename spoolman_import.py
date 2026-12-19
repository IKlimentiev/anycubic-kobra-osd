"""Read-only Spoolman API client and provenance-preserving local import."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import aiohttp


MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SPOOLS = 2000


def normalize_server_url(value: str) -> str:
    """Validate and normalize a user-entered Spoolman base URL."""
    raw = value.strip().rstrip("/")
    parsed = urlsplit(raw)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Spoolman URL must be an HTTP(S) base URL without credentials or query parameters")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Spoolman URL has an invalid port") from exc
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))


def source_instance_id(server_url: str) -> str:
    """Return a non-reversible stable identity for one Spoolman endpoint."""
    normalized = normalize_server_url(server_url)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


async def _fetch(server_url: str) -> tuple[dict[str, Any], ...]:
    base_url = normalize_server_url(server_url)
    timeout = aiohttp.ClientTimeout(total=5, connect=3, sock_read=3)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
        async with session.get(
            f"{base_url}/api/v1/spool",
            headers={"Accept": "application/json"},
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise ValueError(f"Spoolman returned HTTP {response.status}")
            if response.content_length is not None and response.content_length > MAX_RESPONSE_BYTES:
                raise ValueError("Spoolman response is too large")
            content = await response.content.read(MAX_RESPONSE_BYTES + 1)
            if len(content) > MAX_RESPONSE_BYTES:
                raise ValueError("Spoolman response is too large")
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Spoolman response is not valid JSON") from exc
    if not isinstance(payload, list) or len(payload) > MAX_SPOOLS:
        raise ValueError(f"Spoolman must return a list of at most {MAX_SPOOLS} spools")
    normalized = tuple(_normalize_spool(item) for item in payload)
    identifiers = [item["external_id"] for item in normalized]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("Spoolman returned duplicate spool IDs")
    return normalized


def fetch_spoolman_spools(server_url: str) -> tuple[dict[str, Any], ...]:
    """Fetch the read-only spool index; call from a worker thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_fetch(server_url))
    raise RuntimeError("fetch_spoolman_spools must run outside an active asyncio loop")


def _finite_number(value: Any, *, label: str, minimum: float = 0, maximum: float = 100_000) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Spoolman {label} is invalid")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Spoolman {label} is invalid") from exc
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"Spoolman {label} is outside the supported range")
    return number


def _text(value: Any, *, maximum: int = 120) -> str:
    return value.strip()[:maximum] if isinstance(value, str) else ""


def _normalize_spool(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Spoolman returned an invalid spool record")
    spool_id = value.get("id")
    if (
        isinstance(spool_id, bool)
        or not isinstance(spool_id, (int, str))
        or not str(spool_id).isdigit()
        or int(spool_id) < 1
    ):
        raise ValueError("Spoolman returned a spool without a numeric ID")
    filament = value.get("filament")
    if not isinstance(filament, dict):
        filament = {}
    vendor = filament.get("vendor")
    vendor_name = vendor.get("name") if isinstance(vendor, dict) else vendor
    color_hex = value.get("color_hex") or filament.get("color_hex")
    if not isinstance(color_hex, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", color_hex):
        color_hex = ""
    if color_hex and not color_hex.startswith("#"):
        color_hex = f"#{color_hex}"
    colors = filament.get("multi_color_hexes")
    if isinstance(colors, list):
        colors = [
            f"#{item}" if isinstance(item, str) and re.fullmatch(r"[0-9a-fA-F]{6}", item) else "" for item in colors
        ]
        colors = [item for item in colors if item][:8]
    else:
        colors = []
    archived = value.get("archived", False)
    if not isinstance(archived, bool):
        raise ValueError("Spoolman archived flag is invalid")
    price = _finite_number(value.get("price"), label="price", maximum=1_000_000_000)
    diameter = _finite_number(filament.get("diameter"), label="diameter", minimum=1.5, maximum=2.0)
    density = _finite_number(filament.get("density"), label="density", minimum=0.8, maximum=2.0)
    return {
        "external_id": str(int(spool_id)),
        "material": _text(filament.get("material"), maximum=80),
        "filament_name": _text(filament.get("name"), maximum=120),
        "vendor": _text(vendor_name, maximum=100),
        "color_hex": color_hex,
        "multi_color_hexes": colors,
        "remaining_grams": _finite_number(value.get("remaining_weight"), label="remaining weight"),
        "initial_grams": _finite_number(value.get("initial_weight"), label="initial weight"),
        "price_amount": price,
        "diameter_mm": diameter,
        "density_g_cm3": density,
        "archived": archived,
    }


def _decimal_text(value: float | None) -> str | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Spoolman numeric value is invalid") from exc
    if not amount.is_finite():
        raise ValueError("Spoolman numeric value is invalid")
    return format(amount.normalize(), "f")


def _snapshot(remote: dict[str, Any], *, currency: str, observed_at: str) -> dict[str, Any]:
    currency_code = currency.strip().upper()
    if currency_code and not re.fullmatch(r"[A-Z]{3}", currency_code, flags=re.ASCII):
        raise ValueError("currency must be a three-letter code such as RUB or EUR")
    return {
        "system": "spoolman",
        "external_id": remote["external_id"],
        "observed_at": observed_at,
        "material": remote["material"],
        "filament_name": remote["filament_name"],
        "vendor": remote["vendor"],
        "color_hex": remote["color_hex"],
        "multi_color_hexes": remote["multi_color_hexes"],
        "remaining_grams": _decimal_text(remote["remaining_grams"]),
        "remaining_provenance": "Spoolman API spool.remaining_weight (g)",
        "initial_grams": _decimal_text(remote["initial_grams"]),
        "initial_provenance": "Spoolman API spool.initial_weight (g)",
        "diameter_mm": _decimal_text(remote["diameter_mm"]),
        "density_g_cm3": _decimal_text(remote["density_g_cm3"]),
        "price_amount": _decimal_text(remote["price_amount"]),
        "price_currency": currency_code or None,
        "price_provenance": ("Spoolman API spool.price; server currency supplied by user" if currency_code else None),
        "archived": remote["archived"],
    }


def apply_spoolman_import(
    remote_spools: tuple[dict[str, Any], ...],
    server_url: str,
    *,
    currency: str = "",
    remote_id: str = "",
    local_spool_id: str = "",
    path: Any = None,
) -> dict[str, Any]:
    """Import remote snapshots without changing locally-owned quantities or prices."""
    from spool_catalog import _label_code, _read_payload, _timestamp, _write_payload, find_spool

    from spool_catalog import _legacy_spools

    instance_id = source_instance_id(server_url)
    selected_id = remote_id.strip()
    if selected_id and selected_id.isdigit():
        selected_id = str(int(selected_id))
    if local_spool_id.strip() and not selected_id:
        raise ValueError("a Spoolman ID is required when mapping to an existing local spool")
    currency_code = currency.strip().upper()
    if currency_code and not re.fullmatch(r"[A-Z]{3}", currency_code, flags=re.ASCII):
        raise ValueError("currency must be a three-letter code such as RUB or EUR")
    remote_by_id = {item["external_id"]: item for item in remote_spools}
    if selected_id and selected_id not in remote_by_id:
        raise ValueError(f"Spoolman spool ID {selected_id} was not found")
    selected = (remote_by_id[selected_id],) if selected_id else remote_spools
    payload = _read_payload(path)
    payload["spools"].update(_legacy_spools(payload))
    created = 0
    refreshed = 0
    skipped_archived = 0
    conflicts: list[str] = []
    discrepancies: list[dict[str, Any]] = []
    observed_at = _timestamp()
    explicit_target: dict[str, Any] | None = None
    if local_spool_id.strip():
        resolved_target = find_spool(local_spool_id, path=path)
        if resolved_target.get("legacy"):
            raise ValueError("legacy slot entries must be added to the catalogue before external mapping")
        explicit_target = payload["spools"].get(str(resolved_target["id"]))
        if not isinstance(explicit_target, dict):
            raise ValueError("local spool was not found in the catalogue")

    for remote in selected:
        if remote.get("archived"):
            skipped_archived += 1
            continue
        external_id = str(remote["external_id"])
        matches = [
            spool
            for spool in payload["spools"].values()
            if isinstance(spool, dict)
            and spool.get("external_system") == "spoolman"
            and spool.get("external_instance") == instance_id
            and str(spool.get("external_id")) == external_id
        ]
        if len(matches) > 1:
            conflicts.append(f"{external_id}: duplicate local links")
            continue
        target = matches[0] if matches else explicit_target if selected_id == external_id else None
        if matches and explicit_target is not None and matches[0].get("id") != explicit_target.get("id"):
            conflicts.append(f"{external_id}: already linked to another local spool")
            continue
        if explicit_target is not None and target is explicit_target:
            current_system = explicit_target.get("external_system")
            current_identity = (explicit_target.get("external_instance"), str(explicit_target.get("external_id")))
            requested_identity = (instance_id, external_id)
            if current_system and current_identity != requested_identity:
                conflicts.append(f"{external_id}: local spool is already linked to another external spool")
                continue
        snapshot = _snapshot(remote, currency=currency, observed_at=observed_at)
        if target is None:
            spool_uuid = str(uuid4())
            target = {
                "id": spool_uuid,
                "label_code": _label_code(spool_uuid),
                "material": remote["material"],
                "color": remote["color_hex"],
                "manufacturer": remote["vendor"],
                "sku": "",
                "diameter_mm": remote["diameter_mm"],
                "density_g_cm3": remote["density_g_cm3"],
                "full_filament_grams": None,
                "empty_spool_grams": None,
                "purchase_price": None,
                "currency": None,
                "remaining_grams": None,
                "created_at": observed_at,
                "notes": "",
                "external_imported": True,
            }
            payload["spools"][spool_uuid] = target
            created += 1
        else:
            old_remaining = target.get("remaining_grams")
            source_remaining = remote.get("remaining_grams")
            if old_remaining is not None and source_remaining is not None:
                try:
                    delta = abs(float(old_remaining) - float(source_remaining))
                except (TypeError, ValueError, OverflowError):
                    delta = 0
                if delta > 0.1:
                    discrepancies.append(
                        {
                            "kind": "remaining",
                            "external_id": external_id,
                            "local_spool_id": target["id"],
                            "local_remaining_grams": old_remaining,
                            "external_remaining_grams": source_remaining,
                        }
                    )
            local_currency = str(target.get("currency") or "").upper()
            source_currency = str(snapshot.get("price_currency") or "").upper()
            local_price = target.get("purchase_price")
            source_price = snapshot.get("price_amount")
            if (
                local_currency
                and local_currency == source_currency
                and local_price is not None
                and source_price is not None
            ):
                try:
                    local_amount = Decimal(str(local_price))
                    source_amount = Decimal(str(source_price))
                    price_delta = (
                        abs(local_amount - source_amount)
                        if local_amount.is_finite() and source_amount.is_finite()
                        else Decimal(0)
                    )
                except (InvalidOperation, TypeError, ValueError):
                    price_delta = Decimal(0)
                if price_delta >= Decimal("0.01"):
                    discrepancies.append(
                        {
                            "kind": "price",
                            "external_id": external_id,
                            "local_spool_id": target["id"],
                            "local_price": str(local_price),
                            "external_price": str(source_price),
                            "currency": source_currency,
                        }
                    )
            if not matches:
                target["external_system"] = "spoolman"
                target["external_instance"] = instance_id
                target["external_id"] = external_id
            refreshed += 1
        target["external_system"] = "spoolman"
        target["external_instance"] = instance_id
        target["external_id"] = external_id
        target["external_snapshot"] = snapshot

    _write_payload(payload, path)
    return {
        "created": created,
        "refreshed": refreshed,
        "skipped_archived": skipped_archived,
        "conflicts": tuple(conflicts),
        "discrepancies": tuple(discrepancies),
    }
