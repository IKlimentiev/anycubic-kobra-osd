"""Passive DNS-SD discovery of advertised Anycubic/Kobra endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from time import monotonic, sleep


@dataclass(frozen=True)
class PrinterCandidate:
    name: str
    service_type: str
    addresses: tuple[str, ...]
    port: int


def discover_printers(timeout: float = 5.0) -> tuple[PrinterCandidate, ...]:
    """Resolve mDNS/DNS-SD advertisements without scanning or connecting to printers."""
    if not 1.0 <= timeout <= 30.0:
        raise ValueError("discovery timeout must be between 1 and 30 seconds")
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf, ZeroconfServiceTypes
    except ImportError as exc:
        raise RuntimeError("install discovery support with: pip install 'kobra-s1-osd[discovery]'") from exc

    lock = Lock()
    results: dict[tuple[str, str], PrinterCandidate] = {}

    class Listener(ServiceListener):
        def add_service(self, zc: Zeroconf, service_type: str, name: str) -> None:
            try:
                info = zc.get_service_info(service_type, name, timeout=800)
                if info is None:
                    return
                searchable = f"{service_type} {name} {info.server or ''}".lower()
                if "anycubic" not in searchable and "kobra" not in searchable:
                    return
                addresses = tuple(sorted(set(info.parsed_addresses()))[:8])
                if info.port is None:
                    return
                candidate = PrinterCandidate(name, service_type, addresses, int(info.port))
            except Exception:
                return
            with lock:
                results[(service_type, name)] = candidate

        def update_service(self, zc: Zeroconf, service_type: str, name: str) -> None:
            self.add_service(zc, service_type, name)

        def remove_service(self, zc: Zeroconf, service_type: str, name: str) -> None:
            with lock:
                results.pop((service_type, name), None)

    zc = Zeroconf()
    browsers = []
    listener = Listener()
    deadline = monotonic() + timeout
    try:
        type_timeout = min(2.0, max(0.5, timeout * 0.25))
        service_types = list(ZeroconfServiceTypes.find(zc, timeout=type_timeout))[:128]
        # A few common service types cover printers that omit the brand from their service type.
        service_types.extend(("_http._tcp.local.", "_printer._tcp.local.", "_ipp._tcp.local."))
        for service_type in sorted(set(service_types)):
            browsers.append(ServiceBrowser(zc, service_type, listener))
        sleep(max(0.0, deadline - monotonic()))
    finally:
        for browser in browsers:
            browser.cancel()
        zc.close()
    with lock:
        return tuple(sorted(results.values(), key=lambda item: (item.name.lower(), item.service_type)))
