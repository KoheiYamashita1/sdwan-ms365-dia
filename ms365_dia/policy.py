"""Payload builders for the policy-object data-prefix and the traffic policy.

The NAT DIA rules live in an Application Priority & SLA "traffic-policy"
parcel: either a dedicated one this tool owns (direction `service`), or an
existing policy chosen by the operator (direction `service` or `all`), where
they are added in front of the existing rules. One rule matches the MS365
IPv4 destination data prefix, one the MS365 custom-application list, and one
(when IPv6 is selected) the MS365 IPv6 destination data prefix (optionally all
limited to the target sites). Both use the NAT VPN action, so
SD-WAN Manager renders them into the centralized data policy as `nat use-vpn 0`.
"""

from __future__ import annotations

import copy
import ipaddress
import json

MANAGED_DESCRIPTION = "Managed by sdwan-ms365-dia. Manual edits are overwritten."
SEQUENCE_ID = 1
URL_SEQUENCE_ID = 11
IPV6_SEQUENCE_ID = 21
COUNTER_NAME = "ms365_dia"
URL_COUNTER_NAME = "ms365_dia_urls"
IPV6_COUNTER_NAME = "ms365_dia_ipv6"
SEQUENCE_NAME = "ms365-dia"
URL_SEQUENCE_NAME = "ms365-dia-urls"
IPV6_SEQUENCE_NAME = "ms365-dia-ipv6"
OWN_SEQUENCE_NAMES = (SEQUENCE_NAME, URL_SEQUENCE_NAME, IPV6_SEQUENCE_NAME)
ADD_TO_DIRECTIONS = ("service", "all")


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


def data_ipv6_prefix_payload(name: str, prefixes: list[str]) -> dict:
    if not prefixes:
        raise ValueError("refusing to build an empty data-ipv6-prefix list")
    entries = []
    for prefix in prefixes:
        network = ipaddress.IPv6Network(prefix)
        entries.append({
            "ipv6Address": _global(str(network.network_address)),
            "ipv6PrefixLength": _global(network.prefixlen),
        })
    return {"name": name, "description": MANAGED_DESCRIPTION, "data": {"entries": entries}}


def prefixes_from_payload(payload: dict) -> list[str]:
    networks = []
    for entry in payload.get("data", {}).get("entries", []):
        address = entry["ipv4Address"]["value"]
        length = entry["ipv4PrefixLength"]["value"]
        networks.append(ipaddress.IPv4Network(f"{address}/{length}", strict=False))
    return [str(n) for n in sorted(set(networks))]


def ipv6_prefixes_from_payload(payload: dict) -> list[str]:
    networks = []
    for entry in payload.get("data", {}).get("entries", []):
        address = entry["ipv6Address"]["value"]
        length = entry["ipv6PrefixLength"]["value"]
        networks.append(ipaddress.IPv6Network(f"{address}/{length}", strict=False))
    return [str(n) for n in sorted(set(networks))]


def app_list_payload(name: str, custom_app_full_name: str) -> dict:
    return {
        "name": name,
        "description": MANAGED_DESCRIPTION,
        "data": {"entries": [{"app": _global(custom_app_full_name)}], "saasApp": False},
    }


def _nat_action(nat_fallback: bool, dia_interfaces: list[str]) -> dict:
    nat: dict = {"useVpn": _global(True), "fallback": _global(nat_fallback)}
    if dia_interfaces:
        nat["diaInterface"] = _global(dia_interfaces)
    return {"nat": nat}


def ms365_sequences(prefix_parcel_id: str | None, app_list_parcel_id: str | None, site_uuids: list[str],
                    nat_fallback: bool, dia_interfaces: list[str],
                    ipv6_prefix_parcel_id: str | None = None) -> list[dict]:
    """The NAT DIA rules: destination data-prefix (MS365 IPv4 / IPv6) and app list (MS365 URLs)."""
    if not prefix_parcel_id and not app_list_parcel_id and not ipv6_prefix_parcel_id:
        raise ValueError("a traffic policy needs a data-prefix, an application list, or both")
    site_match = [{"hierarchyUuid": _global(sorted(site_uuids))}] if site_uuids else []
    sequences = []
    if prefix_parcel_id:
        sequences.append({
            "sequenceId": _global(SEQUENCE_ID),
            "sequenceName": _global(SEQUENCE_NAME),
            "sequenceIpType": _global("ipv4"),
            "baseAction": _global("accept"),
            "match": {"entries": [{"destinationDataPrefixList": {"refId": _global(prefix_parcel_id)}}] + site_match},
            "actions": [_nat_action(nat_fallback, dia_interfaces), {"count": _global(COUNTER_NAME)}],
        })
    if app_list_parcel_id:
        sequences.append({
            "sequenceId": _global(URL_SEQUENCE_ID),
            "sequenceName": _global(URL_SEQUENCE_NAME),
            "sequenceIpType": _global("all"),
            "baseAction": _global("accept"),
            "match": {"entries": [{"appList": {"refId": _global(app_list_parcel_id)}}] + site_match},
            "actions": [_nat_action(nat_fallback, dia_interfaces), {"count": _global(URL_COUNTER_NAME)}],
        })
    if ipv6_prefix_parcel_id:
        sequences.append({
            "sequenceId": _global(IPV6_SEQUENCE_ID),
            "sequenceName": _global(IPV6_SEQUENCE_NAME),
            "sequenceIpType": _global("ipv6"),
            "baseAction": _global("accept"),
            "match": {"entries": [{"destinationDataIpv6PrefixList": {"refId": _global(ipv6_prefix_parcel_id)}}]
                      + site_match},
            "actions": [_nat_action(nat_fallback, dia_interfaces), {"count": _global(IPV6_COUNTER_NAME)}],
        })
    return sequences


def traffic_policy_payload(name: str, vpns: list[str], prefix_parcel_id: str | None,
                           app_list_parcel_id: str | None, site_uuids: list[str],
                           nat_fallback: bool, dia_interfaces: list[str],
                           ipv6_prefix_parcel_id: str | None = None) -> dict:
    """A dedicated traffic policy owned by this tool (direction `service`)."""
    data = {
        "dataDefaultAction": _global("accept"),
        "simpleFlow": _global(True),
        "hasCorViaSig": _global(False),
        "target": {"vpn": _global(sorted(vpns)), "direction": _global("service")},
        "sequences": ms365_sequences(prefix_parcel_id, app_list_parcel_id, site_uuids, nat_fallback, dia_interfaces,
                                     ipv6_prefix_parcel_id),
    }
    return {"name": name, "description": MANAGED_DESCRIPTION, "data": data}


def sequence_name(sequence: dict) -> str:
    return str((sequence.get("sequenceName") or {}).get("value", ""))


def _ipv6_list_refs(sequence: dict) -> set[str]:
    entries = (sequence.get("match") or {}).get("entries", [])
    return {str(((e.get("destinationDataIpv6PrefixList") or {}).get("refId") or {}).get("value"))
            for e in entries if "destinationDataIpv6PrefixList" in e}


def is_own_sequence(sequence: dict, ipv6_list_ids: frozenset[str] | set[str] = frozenset()) -> bool:
    """Whether a sequence in someone else's policy is one of this tool's rules.

    `ms365-dia-ipv6` was not a reserved name before IPv6 support, so a sequence
    with that name only counts as ours when it matches one of `ipv6_list_ids`
    (data-ipv6-prefix lists this tool manages).
    """
    name = sequence_name(sequence)
    if name == IPV6_SEQUENCE_NAME:
        refs = _ipv6_list_refs(sequence)
        return bool(refs) and refs <= set(ipv6_list_ids)
    return name in OWN_SEQUENCE_NAMES


def foreign_reserved_sequences(payload: dict, ipv6_list_ids: frozenset[str] | set[str] = frozenset()) -> list[str]:
    """Sequences that carry one of this tool's rule names but are not this tool's rules."""
    return [sequence_name(q) for q in payload.get("data", {}).get("sequences", [])
            if sequence_name(q) in OWN_SEQUENCE_NAMES and not is_own_sequence(q, ipv6_list_ids)]


def policy_direction(payload: dict) -> str:
    return str(payload.get("data", {}).get("target", {}).get("direction", {}).get("value", ""))


def policy_vpns(payload: dict) -> list[str]:
    value = payload.get("data", {}).get("target", {}).get("vpn", {}).get("value", [])
    return list(value) if isinstance(value, list) else [str(value)]


def merge_into_existing(existing: dict, own: list[dict],
                        ipv6_list_ids: frozenset[str] | set[str] = frozenset()) -> dict:
    """Put this tool's rules first in someone else's policy and leave every other rule as it is.

    Data policy sequences are evaluated in sequence-number order, so the rules are
    renumbered 1, 11, 21, ... (the numbering SD-WAN Manager's UI uses). Earlier
    copies of this tool's rules, found by sequence name (and, for the IPv6 rule,
    by the managed list it matches), are replaced.
    """
    if policy_direction(existing) not in ADD_TO_DIRECTIONS:
        raise ValueError(
            f"traffic policy {existing.get('name')!r} has direction {policy_direction(existing)!r}; "
            "NAT DIA rules can only be added to a policy with direction service or all")
    payload = copy.deepcopy(existing)
    others = [q for q in payload.get("data", {}).get("sequences", []) if not is_own_sequence(q, ipv6_list_ids)]
    clash = sorted({sequence_name(q) for q in own} & {sequence_name(q) for q in others})
    if clash:
        raise ValueError(f"traffic policy {existing.get('name')!r} already has rules named {', '.join(clash)} "
                         "that were not added by this tool")
    merged = copy.deepcopy(own) + others
    for index, sequence in enumerate(merged):
        sequence["sequenceId"] = _global(index * 10 + 1)
    payload["data"]["sequences"] = merged
    return payload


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
