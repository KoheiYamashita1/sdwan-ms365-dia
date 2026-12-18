"""Client for the Microsoft 365 IP Address and URL web service.

Microsoft asks callers to poll the version method (at most hourly), to fetch
endpoints only when the version changes, and to reuse one clientrequestid GUID.
"""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://endpoints.office.com"

Fetcher = Callable[[str], object]


def http_get_json(url: str, timeout: int = 60) -> object:
    request = Request(url, headers={"Accept": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class Ms365Client:
    def __init__(self, instance: str, client_request_id: str, fetch: Fetcher | None = None,
                 timeout: int = 60) -> None:
        self.instance = instance
        self.client_request_id = client_request_id
        self._fetch = fetch or (lambda url: http_get_json(url, timeout))

    def latest_version(self) -> str:
        url = f"{BASE_URL}/version/{quote(self.instance)}?" + urlencode(
            {"clientrequestid": self.client_request_id}
        )
        data = self._fetch(url)
        if not isinstance(data, dict) or not data.get("latest"):
            raise ValueError(f"unexpected version response: {data!r}")
        return str(data["latest"])

    def endpoints(self, service_areas: Iterable[str] = (), tenant: str = "") -> list[dict]:
        params = {"clientrequestid": self.client_request_id}
        areas = list(service_areas)
        if areas:
            params["ServiceAreas"] = ",".join(areas)
        if tenant:
            params["TenantName"] = tenant
        url = f"{BASE_URL}/endpoints/{quote(self.instance)}?" + urlencode(params)
        data = self._fetch(url)
        if not isinstance(data, list):
            raise ValueError("unexpected endpoints response (expected a JSON list)")
        return data


@dataclass(frozen=True)
class EndpointSet:
    """One Microsoft endpoint set: an app (service area), a category, and its IPs and URLs."""

    id: int
    service_area: str
    app_name: str
    category: str
    required: bool
    express_route: bool
    tcp_ports: str
    udp_ports: str
    notes: str
    ips: tuple[str, ...]
    urls: tuple[str, ...]
    ipv6: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "serviceArea": self.service_area,
            "appName": self.app_name,
            "category": self.category,
            "required": self.required,
            "expressRoute": self.express_route,
            "tcpPorts": self.tcp_ports,
            "udpPorts": self.udp_ports,
            "notes": self.notes,
            "ips": list(self.ips),
            "ipv6": list(self.ipv6),
            "urls": list(self.urls),
        }


def parse_endpoint_sets(records: Iterable[dict]) -> list[EndpointSet]:
    """Turn the web service records into EndpointSets (IPv4 and IPv6 apart), ordered by app, then id."""
    sets = []
    for record in records:
        ips, ipv6 = [], []
        for value in record.get("ips", []):
            network = ipaddress.ip_network(value, strict=False)
            (ips if network.version == 4 else ipv6).append(str(network))
        service_area = str(record.get("serviceArea", ""))
        sets.append(EndpointSet(
            id=int(record["id"]),
            service_area=service_area,
            app_name=str(record.get("serviceAreaDisplayName") or service_area),
            category=str(record.get("category", "")),
            required=bool(record.get("required", False)),
            express_route=bool(record.get("expressRoute", False)),
            tcp_ports=str(record.get("tcpPorts", "")),
            udp_ports=str(record.get("udpPorts", "")),
            notes=str(record.get("notes", "")),
            ips=tuple(ips),
            ipv6=tuple(ipv6),
            urls=tuple(str(u) for u in record.get("urls", [])),
        ))
    return sorted(sets, key=lambda s: (s.app_name, s.id))


def _collapse(values: Iterable[str], version: int) -> list[str]:
    networks = []
    for value in values:
        network = ipaddress.ip_network(value, strict=False)
        if network.version != version:
            raise ValueError(f"IPv{version} only: {value}")
        networks.append(network)
    return [str(n) for n in ipaddress.collapse_addresses(networks)]


def collapse_ipv4(values: Iterable[str]) -> list[str]:
    return _collapse(values, 4)


def collapse_ipv6(values: Iterable[str]) -> list[str]:
    return _collapse(values, 6)
