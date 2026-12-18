"""What to take from Microsoft's data: everything, or chosen parts per app.

Selection modes
  all     every IP prefix and every URL Microsoft publishes
  subset  only the endpoint sets ticked for IPs (`ip_set_ids`) and for URLs
          (`url_set_ids`); an endpoint set is one app (service area) in one
          category, so each app can be switched on or off for IPs and URLs
  filter  the older .env behaviour: IPs only, by category and service area

IPv6 prefixes are taken from the same endpoint sets as IPv4 only when `ipv6`
is on (off by default, so existing setups keep their IPv4-only objects).

The web UI edits the selection file; the CLI reads it. Without a selection
file the settings from .env apply (filter mode, IPs only).
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings
from .ms365 import EndpointSet, collapse_ipv4, collapse_ipv6

MODES = ("all", "subset", "filter")
SELECTION_VERSION = 1
HOSTNAME_RE = re.compile(r"^(\*\.?)?[A-Za-z0-9]([A-Za-z0-9_-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9_-]*[A-Za-z0-9])?)*$")


class SelectionError(ValueError):
    pass


def url_is_supported(url: str) -> bool:
    """SD-AVC accepts a leading wildcard only; `autodiscover.*.example.com` is rejected."""
    if not url or len(url) > 253 or " " in url:
        return False
    if "*" in url and not url.startswith("*"):
        return False
    if url.count("*") > 1:
        return False
    return bool(HOSTNAME_RE.match(url))


@dataclass
class Selection:
    mode: str = "filter"
    ip_set_ids: list[int] = field(default_factory=list)
    url_set_ids: list[int] = field(default_factory=list)
    known_set_ids: list[int] = field(default_factory=list)
    extra_prefixes: list[str] = field(default_factory=list)
    extra_urls: list[str] = field(default_factory=list)
    ipv6: bool = False
    # filter mode only (from .env)
    categories: list[str] = field(default_factory=list)
    service_areas: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if self.mode not in MODES:
            raise SelectionError(f"mode must be one of {', '.join(MODES)}")
        if not isinstance(self.ipv6, bool):
            raise SelectionError("ipv6 must be true or false")
        for name in ("ip_set_ids", "url_set_ids", "known_set_ids"):
            values = getattr(self, name)
            if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in values):
                raise SelectionError(f"{name} must be a list of positive integers")
        for value in self.extra_prefixes:
            try:
                network = ipaddress.ip_network(value, strict=False)
            except ValueError as exc:
                raise SelectionError(f"invalid extra prefix: {value!r}") from exc
            if network.version == 6 and not self.ipv6:
                raise SelectionError(f"turn IPv6 on to add an IPv6 extra prefix: {value}")
        for value in self.extra_urls:
            if not url_is_supported(value):
                raise SelectionError(f"unsupported extra URL: {value!r}")

    def to_json(self) -> dict:
        return {
            "version": SELECTION_VERSION,
            "mode": self.mode,
            "ip_set_ids": sorted(set(self.ip_set_ids)),
            "url_set_ids": sorted(set(self.url_set_ids)),
            "known_set_ids": sorted(set(self.known_set_ids)),
            "extra_prefixes": list(self.extra_prefixes),
            "extra_urls": list(self.extra_urls),
            "ipv6": self.ipv6,
        }

    def signature(self) -> dict:
        """Everything that changes what is fetched or selected; compared with the last run."""
        data = self.to_json()
        data.pop("known_set_ids")
        if not self.ipv6:  # keeps the signature of selections saved before IPv6 support
            data.pop("ipv6")
        if self.mode == "all":  # per-app ticks are remembered but have no effect
            data["ip_set_ids"] = data["url_set_ids"] = []
        if self.mode == "filter":
            data["categories"] = sorted(self.categories)
            data["service_areas"] = sorted(self.service_areas)
        return data

    @classmethod
    def from_json(cls, data: object) -> "Selection":
        if not isinstance(data, dict):
            raise SelectionError("selection must be a JSON object")
        if data.get("version", SELECTION_VERSION) != SELECTION_VERSION:
            raise SelectionError(f"unsupported selection version: {data.get('version')!r}")

        def strings(key: str) -> list[str]:
            values = data.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise SelectionError(f"{key} must be a list of strings")
            return [v.strip() for v in values if v.strip()]

        selection = cls(
            mode=str(data.get("mode", "subset")),
            ip_set_ids=list(data.get("ip_set_ids", [])),
            url_set_ids=list(data.get("url_set_ids", [])),
            known_set_ids=list(data.get("known_set_ids", [])),
            extra_prefixes=strings("extra_prefixes"),
            extra_urls=strings("extra_urls"),
            ipv6=data.get("ipv6", False),
        )
        selection.validate()
        return selection

    @property
    def wants_urls(self) -> bool:
        return self.mode == "all" or bool(self.url_set_ids) or bool(self.extra_urls)


def default_selection(settings: Settings) -> Selection:
    """The selection implied by .env alone: IPs filtered by category and service area."""
    selection = Selection(
        mode="filter",
        extra_prefixes=list(settings.extra_prefixes),
        ipv6=settings.include_ipv6,
        categories=list(settings.ms365_categories),
        service_areas=list(settings.ms365_service_areas),
    )
    selection.validate()
    return selection


def load_selection_at(path: Path, fallback: Selection) -> Selection:
    if not path.is_file():
        return fallback
    try:
        return Selection.from_json(json.loads(path.read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise SelectionError(f"{path} is not valid JSON: {exc}") from exc


def load_selection(settings: Settings) -> Selection:
    return load_selection_at(settings.selection_file, default_selection(settings))


def save_selection(path: Path, selection: Selection) -> None:
    selection.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(selection.to_json(), indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


@dataclass
class Selected:
    prefixes: list[str]
    urls: list[str]
    skipped_urls: list[str]
    ipv6_prefixes: list[str] = field(default_factory=list)


def _ordered_unique(values: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        seen.setdefault(value.lower(), None)
    return sorted(seen)


def apply_selection(selection: Selection, sets: list[EndpointSet]) -> Selected:
    if selection.mode == "all":
        ip_sets, url_sets = sets, sets
    elif selection.mode == "subset":
        ip_ids, url_ids = set(selection.ip_set_ids), set(selection.url_set_ids)
        ip_sets = [s for s in sets if s.id in ip_ids]
        url_sets = [s for s in sets if s.id in url_ids]
    else:
        wanted_areas = set(selection.service_areas)
        ip_sets = [
            s for s in sets
            if s.category in selection.categories and (not wanted_areas or s.service_area in wanted_areas)
        ]
        url_sets = []

    extra_v4 = [p for p in selection.extra_prefixes if ipaddress.ip_network(p, strict=False).version == 4]
    extra_v6 = [p for p in selection.extra_prefixes if ipaddress.ip_network(p, strict=False).version == 6]
    prefixes = collapse_ipv4([ip for s in ip_sets for ip in s.ips] + extra_v4)
    ipv6_prefixes = collapse_ipv6([ip for s in ip_sets for ip in s.ipv6] + extra_v6) if selection.ipv6 else []

    candidates = [u for s in url_sets for u in s.urls] + selection.extra_urls
    urls, skipped = [], []
    for url in _ordered_unique(candidates):
        (urls if url_is_supported(url) else skipped).append(url)
    return Selected(prefixes=prefixes, urls=urls, skipped_urls=skipped, ipv6_prefixes=ipv6_prefixes)
