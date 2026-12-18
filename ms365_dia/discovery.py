"""Collect what the operator needs to choose where the MS365 rules go.

Read-only: policy groups with their devices and traffic policies, WAN edges,
and the service VPN names defined in configuration groups.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from .policy import (
    ADD_TO_DIRECTIONS,
    MANAGED_DESCRIPTION,
    is_own_sequence,
    policy_direction,
    policy_vpns,
    sequence_name,
)
from .sdwan import FP, SdwanApi
from .vmanage import VManageError

log = logging.getLogger("ms365_dia")

EDGE_PERSONALITY = "vedge"


def _rows(result: object, key: str = "data") -> list[dict]:
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        value = result.get(key, [])
        return value if isinstance(value, list) else []
    return []


def _devices_of(api: SdwanApi, kind: str, group_id: str) -> list[dict]:
    try:
        return _rows(api.client.get(f"/dataservice/v1/{kind}/{group_id}/device/associate"), "devices")
    except VManageError as exc:
        log.warning("could not read devices of %s %s: %s", kind, group_id, exc)
        return []


def _managed_ipv6_lists(api: SdwanApi, profile_id: str) -> set[str]:
    return {item["parcelId"] for item in api.parcels("policy-object", profile_id)
            if item.get("parcelType") == "data-ipv6-prefix"
            and item.get("payload", {}).get("description") == MANAGED_DESCRIPTION}


def _traffic_policies(api: SdwanApi, profile_id: str, ipv6_list_ids: set[str]) -> list[dict]:
    policies = []
    for item in api.parcels("application-priority", profile_id):
        if item.get("parcelType") != "traffic-policy":
            continue
        full = api.client.get(f"{FP}/application-priority/{profile_id}/traffic-policy/{item['parcelId']}")
        payload = full.get("payload", {})
        sequences = payload.get("data", {}).get("sequences", [])
        direction = policy_direction(payload)
        policies.append({
            "id": item["parcelId"],
            "name": payload.get("name", ""),
            "description": payload.get("description", ""),
            "direction": direction,
            "vpns": policy_vpns(payload),
            "sequenceCount": len(sequences),
            "sequences": [{"id": (q.get("sequenceId") or {}).get("value"), "name": sequence_name(q),
                           "own": is_own_sequence(q, ipv6_list_ids)} for q in sequences],
            "hasOwnRules": any(is_own_sequence(q, ipv6_list_ids) for q in sequences),
            "managed": payload.get("description") == MANAGED_DESCRIPTION,
            "canAddRules": direction in ADD_TO_DIRECTIONS,
        })
    return sorted(policies, key=lambda p: p["name"].lower())


def _service_vpns(api: SdwanApi, profile_id: str) -> list[str]:
    names = []
    for item in api.parcels("service", profile_id):
        if item.get("parcelType") in ("lan/vpn", "vpn"):
            name = item.get("payload", {}).get("name")
            if name:
                names.append(name)
    return names


def discover(api: SdwanApi) -> dict:
    about = api.client.get("/dataservice/client/about") or {}
    version = (about.get("data") or {}).get("version", "") if isinstance(about, dict) else ""

    edges = []
    for device in _rows(api.client.get("/dataservice/device")):
        if device.get("personality") != EDGE_PERSONALITY:
            continue
        edges.append({
            "id": device.get("uuid"),
            "hostName": device.get("host-name"),
            "systemIp": device.get("system-ip"),
            "siteId": str(device.get("site-id", "")),
            "model": device.get("device-model"),
            "version": device.get("version"),
            "reachability": device.get("reachability"),
        })

    config_groups = []
    for group in _rows(api.client.get("/dataservice/v1/config-group")):
        vpns: list[str] = []
        for profile in group.get("profiles", []):
            if profile.get("type") == "service":
                vpns.extend(_service_vpns(api, profile["id"]))
        devices = _devices_of(api, "config-group", group["id"])
        config_groups.append({
            "id": group["id"], "name": group.get("name", ""),
            "serviceVpns": sorted(set(vpns)),
            "deviceIds": [d.get("id") for d in devices if d.get("id")],
        })

    policy_groups = []
    for group in _rows(api.client.get("/dataservice/v1/policy-group")):
        profiles = {p.get("type"): p for p in group.get("profiles", [])}
        app_profile = profiles.get("application-priority")
        object_profile = profiles.get("policy-object")
        ipv6_lists = _managed_ipv6_lists(api, object_profile["id"]) if object_profile else set()
        devices = _devices_of(api, "policy-group", group["id"])
        policy_groups.append({
            "id": group["id"],
            "name": group.get("name", ""),
            "description": group.get("description", ""),
            "appPriorityProfile": app_profile.get("name") if app_profile else None,
            "hasPolicyObjectProfile": "policy-object" in profiles,
            "devices": [{
                "id": d.get("id"), "hostName": d.get("host-name"), "systemIp": d.get("deviceIP"),
                "siteId": str(d.get("site-id", "")), "upToDate": str(d.get("policyGroupUpToDate")).lower() == "true",
            } for d in devices],
            "trafficPolicies": _traffic_policies(api, app_profile["id"], ipv6_lists) if app_profile else [],
        })

    membership = {}
    for group in policy_groups:
        for device in group["devices"]:
            membership[device["id"]] = group["name"]
    for edge in edges:
        edge["policyGroup"] = membership.get(edge["id"])
        edge["configGroups"] = [g["name"] for g in config_groups if edge["id"] in g["deviceIds"]]

    return {
        "collectedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "managerVersion": version,
        "edges": sorted(edges, key=lambda e: (e["hostName"] or "")),
        "policyGroups": sorted(policy_groups, key=lambda g: g["name"].lower()),
        "configGroups": sorted(config_groups, key=lambda g: g["name"].lower()),
    }
