"""Client for the Microsoft 365 IP Address and URL web service.

Microsoft asks callers to poll the version method (at most hourly), to fetch
endpoints only when the version changes, and to reuse one clientrequestid GUID.
"""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Callable, Iterable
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
        params = {"clientrequestid": self.client_request_id, "NoIPv6": "true"}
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


def select_ipv4_prefixes(endpoints: Iterable[dict], categories: Iterable[str],
                         extra_prefixes: Iterable[str] = ()) -> list[str]:
    """Return the collapsed, sorted IPv4 prefixes for the wanted categories."""
    wanted = set(categories)
    networks: list[ipaddress.IPv4Network] = []
    for record in endpoints:
        if record.get("category") not in wanted:
            continue
        for value in record.get("ips", []):
            network = ipaddress.ip_network(value, strict=False)
            if network.version == 4:
                networks.append(network)
    for value in extra_prefixes:
        network = ipaddress.ip_network(value, strict=False)
        if network.version != 4:
            raise ValueError(f"EXTRA_PREFIXES accepts IPv4 only: {value}")
        networks.append(network)
    return [str(n) for n in ipaddress.collapse_addresses(networks)]
