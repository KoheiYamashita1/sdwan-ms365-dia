"""Decide whether anything changed and, if so, update objects and deploy.

A run is a no-op when the Microsoft version, the data-prefix contents, the
traffic policy, and the target device set all match what the last successful
deploy recorded. The fingerprint is only written after a successful deploy, so
a failed preview or deploy is retried on the next run.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .ms365 import Ms365Client, select_ipv4_prefixes
from .policy import data_prefix_payload, payload_matches, prefixes_from_payload, traffic_policy_payload
from .sdwan import SdwanApi, SdwanError

log = logging.getLogger("ms365_dia")

PLACEHOLDER_ID = "00000000-0000-0000-0000-000000000000"
SUCCESS = "success"


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict:
        if not self.path.is_file():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class SyncResult:
    deployed: bool = False
    changes: list[str] = field(default_factory=list)
    task_id: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fingerprint(prefixes: list[str], traffic_policy: dict, device_ids: list[str]) -> str:
    blob = json.dumps(
        {"prefixes": prefixes, "trafficPolicy": traffic_policy, "devices": sorted(device_ids)},
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def resolve_targets(devices: list[dict], wanted: list[str], group_name: str) -> list[dict]:
    targets = []
    for name in wanted:
        match = next(
            (d for d in devices if name in (d.get("host-name"), d.get("deviceIP"), d.get("id"))),
            None,
        )
        if match is None:
            raise SdwanError(
                f"target {name!r} is not associated with policy group {group_name!r}; "
                "associate it in SD-WAN Manager first"
            )
        targets.append(match)
    return targets


def _save_preview(output_dir: Path, label: str, preview: dict) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    diff = difflib.unified_diff(
        preview.get("existingConfig", "").splitlines(),
        preview.get("newConfig", "").splitlines(),
        "existing", "new", lineterm="",
    )
    (output_dir / f"preview-{stamp}-{label}.diff").write_text("\n".join(diff) + "\n", encoding="utf-8")


def run_sync(settings: Settings, api: SdwanApi, ms_factory, store: StateStore,
             dry_run: bool = False, force: bool = False) -> SyncResult:
    result = SyncResult()
    state = store.load()
    client_request_id = state.get("client_request_id") or str(uuid.uuid4())
    ms: Ms365Client = ms_factory(client_request_id)

    version = ms.latest_version()
    log.info("Microsoft 365 %s version: %s (last applied: %s)",
             settings.ms365_instance, version, state.get("ms365_version", "none"))

    group = api.find_policy_group(settings.policy_group)
    group_id = group["id"]
    app_profile = api.profile_id(group, "application-priority")
    object_profile = api.profile_id(group, "policy-object")

    targets = resolve_targets(api.associated_devices(group_id), settings.target_devices, settings.policy_group)
    target_ids = [t["id"] for t in targets]
    log.info("targets: %s", ", ".join(f"{t.get('host-name')} (site {t.get('site-id')})" for t in targets))

    existing_prefix = api.find_parcel("policy-object", object_profile, "data-prefix", settings.prefix_list_name)
    existing_prefixes = prefixes_from_payload(existing_prefix["payload"]) if existing_prefix else None

    selection = {
        "instance": settings.ms365_instance,
        "categories": sorted(settings.ms365_categories),
        "serviceAreas": sorted(settings.ms365_service_areas),
        "tenant": settings.ms365_tenant,
        "extraPrefixes": sorted(settings.extra_prefixes),
    }
    need_fetch = (
        force
        or existing_prefix is None
        or state.get("ms365_version") != version
        or state.get("selection") != selection
        or existing_prefixes != state.get("prefixes")
    )
    if need_fetch:
        endpoints = ms.endpoints(settings.ms365_service_areas, settings.ms365_tenant)
        prefixes = select_ipv4_prefixes(endpoints, settings.ms365_categories, settings.extra_prefixes)
        log.info("fetched %d IPv4 prefixes (categories: %s)", len(prefixes), ",".join(settings.ms365_categories))
    else:
        prefixes = list(state["prefixes"])
    if not prefixes:
        raise SdwanError("the Microsoft 365 selection produced no IPv4 prefixes; refusing to continue")

    prefix_payload = data_prefix_payload(settings.prefix_list_name, prefixes)
    if existing_prefix is None:
        result.changes.append(f"create data-prefix {settings.prefix_list_name} ({len(prefixes)} prefixes)")
        prefix_id = PLACEHOLDER_ID if dry_run else api.create_parcel(
            "policy-object", object_profile, "data-prefix", prefix_payload)
    else:
        prefix_id = existing_prefix["parcelId"]
        if not payload_matches(existing_prefix["payload"], prefix_payload):
            added = sorted(set(prefixes) - set(existing_prefixes or []))
            removed = sorted(set(existing_prefixes or []) - set(prefixes))
            result.changes.append(
                f"update data-prefix {settings.prefix_list_name} (+{len(added)} -{len(removed)})")
            for p in added:
                log.info("  + %s", p)
            for p in removed:
                log.info("  - %s", p)
            if not dry_run:
                api.update_parcel("policy-object", object_profile, "data-prefix", prefix_id, prefix_payload)

    site_uuids: list[str] = []
    if settings.restrict_to_target_sites:
        site_uuids = sorted(api.site_uuids({str(t.get("site-id")) for t in targets}).values())

    tp_payload = traffic_policy_payload(
        settings.traffic_policy_name, settings.service_vpns, prefix_id, site_uuids,
        settings.nat_fallback, settings.dia_interfaces)
    existing_tp = api.find_parcel("application-priority", app_profile, "traffic-policy",
                                  settings.traffic_policy_name)
    if existing_tp is None:
        result.changes.append(f"create traffic-policy {settings.traffic_policy_name}")
        if not dry_run:
            api.create_parcel("application-priority", app_profile, "traffic-policy", tp_payload)
    elif not payload_matches(existing_tp["payload"], tp_payload):
        result.changes.append(f"update traffic-policy {settings.traffic_policy_name}")
        if not dry_run:
            api.update_parcel("application-priority", app_profile, "traffic-policy",
                              existing_tp["parcelId"], tp_payload)

    current = fingerprint(prefixes, tp_payload, target_ids)
    need_deploy = force or bool(result.changes) or state.get("deployed_fingerprint") != current
    stale = [t.get("host-name") for t in targets if str(t.get("policyGroupUpToDate")).lower() == "false"]

    new_state = dict(state, client_request_id=client_request_id, last_checked=_now())
    if not need_deploy:
        if stale:
            log.warning("no MS365 change, but %s are not up to date with %s (changes made outside this tool)",
                        ", ".join(stale), settings.policy_group)
        log.info("no change; nothing to do")
        if not dry_run:
            store.save(dict(new_state, ms365_version=version, selection=selection))
        return result

    if not result.changes:
        result.changes.append("deploy (objects already current, last deploy not recorded)")
    for change in result.changes:
        log.info("plan: %s", change)
    if dry_run:
        log.info("dry run: no changes were made")
        return result

    preview_targets = [(t["id"], t.get("host-name") or t["id"]) for t in targets]
    preview_targets += [(c["uuid"], c.get("host-name") or c["uuid"]) for c in api.controllers()]
    for device_id, label in preview_targets:
        preview = api.preview(group_id, device_id)
        log.info("preview ok: %s", label)
        if settings.output_dir is not None:
            _save_preview(settings.output_dir, label, preview)

    task_id = api.deploy(group_id, target_ids)
    result.task_id = task_id
    log.info("deploy started: %s", task_id)
    rows = api.wait_for_task(task_id, settings.deploy_timeout)
    failed = [r for r in rows if str(r.get("statusId") or r.get("status", "")).lower() != SUCCESS]
    if failed:
        detail = "; ".join(f"{r.get('host-name', r.get('deviceID', '?'))}: {r.get('status')}" for r in failed)
        store.save(new_state)
        raise SdwanError(f"deploy {task_id} failed: {detail}")

    result.deployed = True
    log.info("deploy succeeded on %s", ", ".join(r.get("host-name", r.get("deviceID", "?")) for r in rows))
    store.save(dict(new_state, ms365_version=version, selection=selection, prefixes=prefixes,
                    deployed_fingerprint=current, last_deployed=_now(), last_task_id=task_id))
    return result
