"""Locally stored Microsoft 365 endpoint data, so fetching and deploying can happen at different times.

A PC that can reach endpoints.office.com may not be able to reach SD-WAN
Manager, and the other way round. Each fetch is saved as a snapshot
(<id>.json with the raw records, <id>.meta.json with a summary). A fetch whose
records equal the newest snapshot only updates that snapshot's last-checked time.

Snapshots saved before IPv6 support were fetched with NoIPv6=true; only those
whose meta has `includesIpv6` hold Microsoft's IPv6 prefixes.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .ms365 import EndpointSet, collapse_ipv4, collapse_ipv6, parse_endpoint_sets

SNAPSHOT_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[A-Za-z0-9]{1,20}$")


class SnapshotError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def records_digest(records: list[dict]) -> str:
    ordered = sorted(records, key=lambda r: int(r.get("id", 0)))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True).encode()).hexdigest()


def summarize(records: list[dict]) -> dict:
    sets = parse_endpoint_sets(records)
    return {
        "sets": len(sets),
        "apps": len({s.app_name for s in sets}),
        "ipv4": len(collapse_ipv4([ip for s in sets for ip in s.ips])),
        "ipv6": len(collapse_ipv6([ip for s in sets for ip in s.ipv6])),
        "urls": len({u.lower() for s in sets for u in s.urls}),
    }


@dataclass
class Snapshot:
    meta: dict
    records: list[dict]

    @property
    def id(self) -> str:
        return self.meta["id"]

    @property
    def version(self) -> str:
        return self.meta["version"]

    @property
    def includes_ipv6(self) -> bool:
        return bool(self.meta.get("includesIpv6"))

    def endpoint_sets(self) -> list[EndpointSet]:
        return parse_endpoint_sets(self.records)


class SnapshotStore:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def _paths(self, snapshot_id: str) -> tuple[Path, Path]:
        if not SNAPSHOT_ID_RE.match(snapshot_id):
            raise SnapshotError(f"invalid snapshot id: {snapshot_id!r}")
        return self.dir / f"{snapshot_id}.json", self.dir / f"{snapshot_id}.meta.json"

    def list(self) -> list[dict]:
        if not self.dir.is_dir():
            return []
        metas = []
        for path in self.dir.glob("*.meta.json"):
            try:
                metas.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return sorted(metas, key=lambda m: m["id"], reverse=True)

    def load(self, snapshot_id: str) -> Snapshot:
        data_path, meta_path = self._paths(snapshot_id)
        if not data_path.is_file() or not meta_path.is_file():
            raise SnapshotError(f"snapshot not found: {snapshot_id}")
        return Snapshot(json.loads(meta_path.read_text(encoding="utf-8")),
                        json.loads(data_path.read_text(encoding="utf-8")))

    def latest(self, instance: str | None = None) -> Snapshot | None:
        for meta in self.list():
            if instance is None or meta.get("instance") == instance:
                return self.load(meta["id"])
        return None

    def resolve(self, ref: str, instance: str) -> Snapshot:
        """`latest` or a snapshot id."""
        snapshot = self.latest(instance) if ref == "latest" else self.load(ref)
        if snapshot is None:
            raise SnapshotError(f"no saved Microsoft 365 data for {instance}; fetch it first")
        if snapshot.meta.get("instance") != instance:
            raise SnapshotError(f"snapshot {snapshot.id} is for {snapshot.meta.get('instance')}, not {instance}")
        return snapshot

    def save(self, instance: str, tenant: str, version: str, records: list[dict]) -> tuple[Snapshot, bool]:
        """Store a fetch. Returns (snapshot, created); identical data only refreshes lastCheckedAt."""
        digest = records_digest(records)
        latest = self.latest(instance)
        now = _now()
        if latest and latest.meta.get("digest") == digest and latest.meta.get("tenant") == tenant:
            latest.meta.update(lastCheckedAt=now, version=version)
            self._write(self._paths(latest.id)[1], latest.meta)
            return latest, False
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_version = re.sub(r"[^A-Za-z0-9]", "", version)[:20] or "unknown"
        snapshot_id = f"{stamp}-{safe_version}"
        meta = {"id": snapshot_id, "fetchedAt": now, "lastCheckedAt": now, "instance": instance,
                "tenant": tenant, "version": version, "digest": digest, "includesIpv6": True,
                **summarize(records)}
        data_path, meta_path = self._paths(snapshot_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._write(data_path, records)
        self._write(meta_path, meta)
        return Snapshot(meta, records), True

    def delete(self, snapshot_id: str) -> None:
        for path in self._paths(snapshot_id):
            path.unlink(missing_ok=True)

    @staticmethod
    def _write(path: Path, data: object) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


def _set_fields(item: EndpointSet) -> dict:
    return {"category": item.category, "required": item.required, "tcpPorts": item.tcp_ports,
            "udpPorts": item.udp_ports, "appName": item.app_name}


def _list_diff(old: list[str], new: list[str]) -> dict:
    old_set, new_set = set(old), set(new)
    return {"added": sorted(new_set - old_set), "removed": sorted(old_set - new_set)}


def diff_endpoint_sets(old: list[EndpointSet], new: list[EndpointSet]) -> dict:
    """Per endpoint set and in total: what was added, removed, or changed between two snapshots."""
    old_by_id, new_by_id = {s.id: s for s in old}, {s.id: s for s in new}
    entries = []
    for set_id in sorted(set(old_by_id) | set(new_by_id)):
        before, after = old_by_id.get(set_id), new_by_id.get(set_id)
        item = after or before
        ips = _list_diff(list(before.ips) if before else [], list(after.ips) if after else [])
        ipv6 = _list_diff(list(before.ipv6) if before else [], list(after.ipv6) if after else [])
        urls = _list_diff([u.lower() for u in before.urls] if before else [],
                          [u.lower() for u in after.urls] if after else [])
        fields = {}
        if before and after:
            old_fields, new_fields = _set_fields(before), _set_fields(after)
            fields = {k: {"from": old_fields[k], "to": new_fields[k]} for k in old_fields
                      if old_fields[k] != new_fields[k]}
        status = "added" if before is None else "removed" if after is None else (
            "changed" if fields or any(ips.values()) or any(ipv6.values()) or any(urls.values()) else "same")
        if status == "same":
            continue
        entries.append({"id": set_id, "appName": item.app_name, "category": item.category, "status": status,
                        "ips": ips, "ipv6": ipv6, "urls": urls, "fields": fields})
    return {
        "sets": entries,
        "ipv4": _list_diff(collapse_ipv4([ip for s in old for ip in s.ips]),
                           collapse_ipv4([ip for s in new for ip in s.ips])),
        "ipv6": _list_diff(collapse_ipv6([ip for s in old for ip in s.ipv6]),
                           collapse_ipv6([ip for s in new for ip in s.ipv6])),
        "urls": _list_diff(sorted({u.lower() for s in old for u in s.urls}),
                           sorted({u.lower() for s in new for u in s.urls})),
    }


def diff_lists(old_prefixes: list[str], new_prefixes: list[str], old_urls: list[str], new_urls: list[str],
               old_ipv6: list[str] | None = None, new_ipv6: list[str] | None = None) -> dict:
    return {"prefixes": _list_diff(old_prefixes, new_prefixes), "urls": _list_diff(old_urls, new_urls),
            "ipv6Prefixes": _list_diff(old_ipv6 or [], new_ipv6 or [])}
