from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from spool_catalog import add_spool, list_spools
from spoolman_import import (
    apply_spoolman_import,
    fetch_spoolman_spools,
    normalize_server_url,
)


def _remote_spool(
    spool_id: int = 12,
    *,
    remaining: float = 420.5,
    price: float = 24.9,
    archived: bool = False,
) -> dict[str, Any]:
    return {
        "id": spool_id,
        "remaining_weight": remaining,
        "initial_weight": 1000,
        "price": price,
        "archived": archived,
        "filament": {
            "material": "PLA",
            "name": "Matte White",
            "vendor": {"name": "Example Co"},
            "color_hex": "ffffff",
            "diameter": 1.75,
            "density": 1.24,
        },
    }


class _Server:
    def __init__(self, payload: Any, status: int = 200, *, redirect: str | None = None):
        self.payload = payload
        self.status = status
        self.redirect = redirect
        self.methods: list[str] = []

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                owner.methods.append("GET")
                if owner.redirect:
                    self.send_response(302)
                    self.send_header("Location", owner.redirect)
                    self.end_headers()
                    return
                body = json.dumps(owner.payload).encode()
                self.send_response(owner.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                owner.methods.append("POST")
                self.send_response(405)
                self.end_headers()

            def log_message(self, *_args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.thread.join(timeout=2)
        self.httpd.server_close()


@pytest.fixture
def spoolman_server():
    servers: list[_Server] = []

    def start(payload: Any, status: int = 200, *, redirect: str | None = None) -> _Server:
        server = _Server(payload, status, redirect=redirect)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def test_fetch_spoolman_index_is_get_only_and_normalizes_remote_fields(spoolman_server):
    server = spoolman_server([_remote_spool()])

    items = fetch_spoolman_spools(f"{server.url}/")

    assert server.methods == ["GET"]
    assert items[0]["external_id"] == "12"
    assert items[0]["color_hex"] == "#ffffff"
    assert items[0]["remaining_grams"] == 420.5
    assert items[0]["vendor"] == "Example Co"


def test_server_url_rejects_embedded_credentials_and_query_parameters():
    with pytest.raises(ValueError, match="without credentials"):
        normalize_server_url("https://user:pass@example.test")
    with pytest.raises(ValueError, match="without credentials"):
        normalize_server_url("https://example.test?token=secret")


def test_fetch_refuses_redirects_and_http_errors(spoolman_server):
    redirect = spoolman_server([_remote_spool()], redirect="http://127.0.0.1/other")
    with pytest.raises(ValueError, match="HTTP 302"):
        fetch_spoolman_spools(redirect.url)

    unavailable = spoolman_server({"error": "offline"}, status=503)
    with pytest.raises(ValueError, match="HTTP 503"):
        fetch_spoolman_spools(unavailable.url)


def test_fetch_rejects_duplicate_external_ids(spoolman_server):
    server = spoolman_server([_remote_spool(12), _remote_spool(12, remaining=300)])
    with pytest.raises(ValueError, match="duplicate spool IDs"):
        fetch_spoolman_spools(server.url)


def test_import_is_idempotent_and_keeps_external_weight_provenance(tmp_path: Path, spoolman_server):
    server = spoolman_server([_remote_spool()])
    local_path = tmp_path / "spools.json"
    remote = fetch_spoolman_spools(server.url)

    first = apply_spoolman_import(remote, server.url, currency="EUR", path=local_path)
    server.payload = [_remote_spool(remaining=400)]
    refreshed = fetch_spoolman_spools(server.url)
    second = apply_spoolman_import(refreshed, server.url, currency="EUR", path=local_path)
    spools = list_spools(path=local_path)

    assert first["created"] == 1
    assert second["created"] == 0
    assert second["refreshed"] == 1
    assert len(spools) == 1
    imported = spools[0]
    assert imported["remaining_grams"] is None
    assert imported["purchase_price"] is None
    assert imported["external_system"] == "spoolman"
    assert imported["external_id"] == "12"
    assert imported["external_snapshot"]["remaining_grams"] == "400"
    assert imported["external_snapshot"]["remaining_provenance"] == "Spoolman API spool.remaining_weight (g)"
    assert imported["external_snapshot"]["initial_grams"] == "1000"
    assert imported["full_filament_grams"] is None
    assert imported["external_snapshot"]["price_amount"] == "24.9"
    assert imported["external_snapshot"]["price_currency"] == "EUR"
    assert "server currency supplied by user" in imported["external_snapshot"]["price_provenance"]


def test_manual_mapping_reports_discrepancy_without_changing_local_inventory(tmp_path: Path, spoolman_server):
    server = spoolman_server([_remote_spool(remaining=420.5)])
    path = tmp_path / "spools.json"
    local = add_spool(
        "PLA",
        "white",
        remaining_grams=500,
        purchase_price="20",
        currency="RUB",
        path=path,
    )
    remote = fetch_spoolman_spools(server.url)

    result = apply_spoolman_import(
        remote,
        server.url,
        currency="RUB",
        remote_id="12",
        local_spool_id=local["label_code"],
        path=path,
    )
    saved = next(item for item in list_spools(path=path) if item["id"] == local["id"])

    assert result["refreshed"] == 1
    assert result["discrepancies"] == (
        {
            "kind": "remaining",
            "external_id": "12",
            "local_spool_id": local["id"],
            "local_remaining_grams": 500.0,
            "external_remaining_grams": 420.5,
        },
        {
            "kind": "price",
            "external_id": "12",
            "local_spool_id": local["id"],
            "local_price": "20.00",
            "external_price": "24.9",
            "currency": "RUB",
        },
    )
    assert saved["remaining_grams"] == 500.0
    assert saved["purchase_price"] == "20.00"
    assert saved["currency"] == "RUB"
    assert saved["external_snapshot"]["remaining_grams"] == "420.5"
    assert saved["external_snapshot"]["price_currency"] == "RUB"


def test_external_link_conflict_does_not_replace_other_local_link(tmp_path: Path, spoolman_server):
    server = spoolman_server([_remote_spool()])
    path = tmp_path / "spools.json"
    first = add_spool("PLA", "white", remaining_grams=500, path=path)
    second = add_spool("PETG", "black", remaining_grams=700, path=path)
    remote = fetch_spoolman_spools(server.url)
    apply_spoolman_import(remote, server.url, remote_id="12", local_spool_id=first["id"], path=path)

    result = apply_spoolman_import(remote, server.url, remote_id="12", local_spool_id=second["id"], path=path)
    saved = {item["id"]: item for item in list_spools(path=path)}

    assert result["conflicts"] == ("12: already linked to another local spool",)
    assert saved[first["id"]]["remaining_grams"] == 500.0
    assert "external_snapshot" not in saved[second["id"]]


def test_archived_spools_are_skipped_and_local_catalog_survives_server_failure(tmp_path: Path, spoolman_server):
    archived = spoolman_server([_remote_spool(archived=True)])
    path = tmp_path / "spools.json"
    local = add_spool("PLA", "blue", remaining_grams=300, path=path)

    result = apply_spoolman_import(fetch_spoolman_spools(archived.url), archived.url, path=path)
    assert result["skipped_archived"] == 1
    assert len(list_spools(path=path)) == 1
    assert list_spools(path=path)[0]["id"] == local["id"]

    unavailable = spoolman_server([], status=503)
    with pytest.raises(ValueError, match="HTTP 503"):
        fetch_spoolman_spools(unavailable.url)
    assert list_spools(path=path)[0]["remaining_grams"] == 300.0
