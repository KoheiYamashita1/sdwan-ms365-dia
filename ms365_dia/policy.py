"""Payload builders for the policy-object data-prefix and the traffic policy.

The traffic policy is an Application Priority & SLA "traffic-policy" parcel
with direction `service`. Its single rule matches the MS365 destination data
prefix (optionally limited to the target sites) and uses the NAT VPN action, so
SD-WAN Manager renders it into the centralized data policy as `nat use-vpn 0`.
"""

from __future__ import annotations

import ipaddress
import json

MANAGED_DESCRIPTION = "Managed by sdwan-ms365-dia. Manual edits are overwritten."
SEQUENCE_ID = 1
COUNTER_NAME = "ms365_dia"


def _global(value: object) -> dict:
    return {"optionType": "global", "value": value}


def data_prefix_payload(name: str, prefixes: list[str]) -> dict:
    if not prefixes:
        raise ValueError("refusing to build an empty data-prefix list")
    entries = []
    for prefix in prefixes:
        network = ipaddress.IPv4Network(prefix)
        entries.append({
            "ipv4Address": _global(str(network.network_address)),
            "ipv4PrefixLength": _global(network.prefixlen),
        })
    return {"name": name, "description": MANAGED_DESCRIPTION, "data": {"entries": entries}}


def prefixes_from_payload(payload: dict) -> list[str]:
    networks = []
    for entry in payload.get("data", {}).get("entries", []):
        address = entry["ipv4Address"]["value"]
        length = entry["ipv4PrefixLength"]["value"]
        networks.append(ipaddress.IPv4Network(f"{address}/{length}", strict=False))
    return [str(n) for n in sorted(set(networks))]


def traffic_policy_payload(name: str, vpns: list[str], prefix_parcel_id: str, site_uuids: list[str],
                           nat_fallback: bool, dia_interfaces: list[str]) -> dict:
    match_entries: list[dict] = [{"destinationDataPrefixList": {"refId": _global(prefix_parcel_id)}}]
    if site_uuids:
        match_entries.append({"hierarchyUuid": _global(sorted(site_uuids))})

    nat: dict = {"useVpn": _global(True), "fallback": _global(nat_fallback)}
    if dia_interfaces:
        nat["diaInterface"] = _global(dia_interfaces)

    sequence = {
        "sequenceId": _global(SEQUENCE_ID),
        "sequenceName": _global("ms365-dia"),
        "sequenceIpType": _global("ipv4"),
        "baseAction": _global("accept"),
        "match": {"entries": match_entries},
        "actions": [{"nat": nat}, {"count": _global(COUNTER_NAME)}],
    }
    data = {
        "dataDefaultAction": _global("accept"),
        "simpleFlow": _global(True),
        "hasCorViaSig": _global(False),
        "target": {"vpn": _global(sorted(vpns)), "direction": _global("service")},
        "sequences": [sequence],
    }
    return {"name": name, "description": MANAGED_DESCRIPTION, "data": data}


def _sort_key(item: object) -> str:
    return json.dumps(item, sort_keys=True)


def _canonical(value: object) -> object:
    """Normalise list order so semantically equal payloads compare equal."""
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        items = [_canonical(v) for v in value]
        if all(not isinstance(v, (dict, list)) for v in items):
            return sorted(items, key=_sort_key)
        if all(isinstance(v, dict) and "sequenceId" not in v for v in items):
            return sorted(items, key=_sort_key)
        return items
    return value


def _contains(existing: object, desired: object) -> bool:
    """True when every key/value in `desired` is present in `existing`."""
    if isinstance(desired, dict):
        if not isinstance(existing, dict):
            return False
        return all(k in existing and _contains(existing[k], v) for k, v in desired.items())
    if isinstance(desired, list):
        if not isinstance(existing, list) or len(existing) != len(desired):
            return False
        return all(_contains(e, d) for e, d in zip(existing, desired))
    return existing == desired


def payload_matches(existing: dict | None, desired: dict) -> bool:
    if existing is None:
        return False
    if existing.get("name") != desired["name"]:
        return False
    return _contains(_canonical(existing.get("data", {})), _canonical(desired["data"]))
