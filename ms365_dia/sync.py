"""Decide whether anything changed and, if so, update objects and deploy.

A run is a no-op when the Microsoft version, the selection, the objects in
SD-WAN Manager, and the target device set all match what the last successful
run recorded. The deploy fingerprint is only written after a successful deploy,
so a failed preview or deploy is retried on the next run.

Objects owned by this tool (all carry MANAGED_DESCRIPTION, except the custom
application, which is tracked by id in the state file):
  data-prefix       MS365 IPv4 prefixes
  data-ipv6-prefix  MS365 IPv6 prefixes (only when the selection has IPv6 on)
  custom application  MS365 URLs (name ends in -Custom), plus an app-list parcel
  traffic-policy    NAT DIA rules for the prefix list and the app list
                    (TRAFFIC_POLICY_MODE=existing: only this tool's rules, identified by
                    sequence name, inside a policy the operator chose)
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
from .ms365 import EndpointSet, Ms365Client
from .snapshots import Snapshot, SnapshotStore
from .policy import (
    ADD_TO_DIRECTIONS,
    MANAGED_DESCRIPTION,
    app_list_payload,
    data_ipv6_prefix_payload,
    data_prefix_payload,
    foreign_reserved_sequences,
    ipv6_prefixes_from_payload,
    merge_into_existing,
    ms365_sequences,
    payload_matches,
    policy_direction,
    prefixes_from_payload,
    traffic_policy_payload,
)
from .sdwan import SdwanApi, SdwanError, custom_app_status
from .selection import Selection, apply_selection

log = logging.getLogger("ms365_dia")

PLACEHOLDER_ID = "00000000-0000-0000-0000-000000000000"
SUCCESS = "success"
MAX_LOGGED_ITEMS = 40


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
    prefixes: list[str] = field(default_factory=list)
    ipv6_prefixes: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    skipped_urls: list[str] = field(default_factory=list)
    version: str = ""
    snapshot_id: str = ""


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


def ensure_managed(parcel: dict | None, kind: str, name: str, adopt: bool) -> None:
    """Refuse to overwrite a same-named object that this tool did not create."""
    if parcel is None or adopt:
        return
    if parcel.get("payload", {}).get("description") != MANAGED_DESCRIPTION:
        raise SdwanError(
            f"a {kind} named {name!r} already exists and was not created by this tool; "
            "choose another name in .env, or set ADOPT_EXISTING=true to take it over")


def _save_preview(output_dir: Path, label: str, preview: dict) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    diff = difflib.unified_diff(
        preview.get("existingConfig", "").splitlines(),
        preview.get("newConfig", "").splitlines(),
        "existing", "new", lineterm="",
    )
    (output_dir / f"preview-{stamp}-{label}.diff").write_text("\n".join(diff) + "\n", encoding="utf-8")


def _log_diff(label: str, added: list[str], removed: list[str]) -> None:
    for sign, items in (("+", added), ("-", removed)):
        for item in items[:MAX_LOGGED_ITEMS]:
            log.info("  %s %s", sign, item)
        if len(items) > MAX_LOGGED_ITEMS:
            log.info("  %s ... and %d more %s", sign, len(items) - MAX_LOGGED_ITEMS, label)


def check_traffic_policy(settings: Settings, existing_tp: dict | None) -> None:
    """Refuse a traffic policy this run must not write, before anything is written."""
    if settings.traffic_policy_mode == "existing":
        if existing_tp is None:
            raise SdwanError(
                f"traffic policy {settings.traffic_policy_name!r} was not found in policy group "
                f"{settings.policy_group!r}; collect the information again and choose a policy")
        direction = policy_direction(existing_tp["payload"])
        if direction not in ADD_TO_DIRECTIONS:
            raise SdwanError(
                f"traffic policy {settings.traffic_policy_name!r} has direction {direction!r}; "
                "NAT DIA rules can only be added to a policy with direction service or all")
    else:
        ensure_managed(existing_tp, "traffic policy", settings.traffic_policy_name, settings.adopt_existing)


def deploy_plan(settings: Settings, group_id: str, targets: list[dict], site_uuids: list[str],
                prefixes: list[str], urls: list[str], ipv6_prefixes: list[str] | None = None) -> dict:
    """Where and what this run deploys; a pending deploy is only retried for the same plan.

    IPv6 keys are only present when IPv6 prefixes are deployed, so a plan recorded
    before IPv6 support still compares equal.
    """
    plan = {
        "manager": settings.connection.manager_id,
        "policy_group": group_id,
        "devices": sorted(t["id"] for t in targets),
        "sites": {"ids": sorted({str(t.get("site-id")) for t in targets}), "uuids": sorted(site_uuids),
                  "restricted": settings.restrict_to_target_sites},
        "prefixes": sorted(prefixes),
        "urls": sorted(urls),
        "policy": {
            "mode": settings.traffic_policy_mode, "name": settings.traffic_policy_name,
            "service_vpns": sorted(settings.service_vpns), "nat_fallback": settings.nat_fallback,
            "dia_interfaces": list(settings.dia_interfaces),
            "restrict_to_target_sites": settings.restrict_to_target_sites,
            "objects": [settings.prefix_list_name, settings.app_list_name, settings.custom_app_full_name],
        },
    }
    if ipv6_prefixes:
        plan["ipv6_prefixes"] = sorted(ipv6_prefixes)
        plan["policy"]["objects"].append(settings.ipv6_prefix_list_name)
    return plan


def plan_differences(old: dict, new: dict) -> list[str]:
    labels = {"manager": "SD-WAN Manager", "policy_group": "policy group", "devices": "target devices",
              "sites": "target sites",
              "prefixes": "IPv4 prefixes", "ipv6_prefixes": "IPv6 prefixes", "urls": "URLs", "policy": "traffic policy settings"}
    return [label for key, label in labels.items() if old.get(key) != new.get(key)]


class LiveSource:
    """Ask Microsoft now and save what was fetched as a snapshot."""

    includes_ipv6 = True

    def __init__(self, ms: Ms365Client, snapshots: SnapshotStore, instance: str, tenant: str) -> None:
        self.ms, self.snapshots, self.instance, self.tenant = ms, snapshots, instance, tenant
        self.snapshot_id = ""
        self._version = ""

    @property
    def label(self) -> str:
        return f"Microsoft 365 {self.instance} (live)"

    def version(self) -> str:
        self._version = self._version or self.ms.latest_version()
        return self._version

    def endpoint_sets(self) -> list[EndpointSet]:
        records = self.ms.endpoints([], self.tenant)
        snapshot, created = self.snapshots.save(self.instance, self.tenant, self.version(), records)
        self.snapshot_id = snapshot.id
        log.info("%s snapshot %s", "saved new" if created else "data unchanged; reusing", snapshot.id)
        return snapshot.endpoint_sets()


class SnapshotSource:
    """Use Microsoft 365 data saved earlier (no access to Microsoft needed)."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.snapshot_id = snapshot.id
        self.includes_ipv6 = snapshot.includes_ipv6

    @property
    def label(self) -> str:
        return f"saved snapshot {self.snapshot.id} (fetched {self.snapshot.meta.get('fetchedAt')})"

    def version(self) -> str:
        return self.snapshot.version

    def endpoint_sets(self) -> list[EndpointSet]:
        return self.snapshot.endpoint_sets()


def run_sync(settings: Settings, selection: Selection, api: SdwanApi, source_factory, store: StateStore,
             dry_run: bool = False, force: bool = False) -> SyncResult:
    result = SyncResult()
    state = store.load()
    client_request_id = state.get("client_request_id") or str(uuid.uuid4())
    source = source_factory(client_request_id)

    version = source.version()
    log.info("data source: %s", source.label)
    log.info("Microsoft 365 %s version: %s (last applied: %s)",
             settings.ms365_instance, version, state.get("ms365_version", "none"))
    log.info("selection mode: %s%s", selection.mode, " (with IPv6)" if selection.ipv6 else "")
    if selection.ipv6 and not source.includes_ipv6:
        raise SdwanError(
            f"{source.label} was fetched without IPv6 prefixes (before IPv6 support); fetch Microsoft 365 "
            "data again, or turn IPv6 off in the selection")

    group = api.find_policy_group(settings.policy_group)
    group_id = group["id"]
    app_profile = api.profile_id(group, "application-priority")
    object_profile = api.profile_id(group, "policy-object")

    targets = resolve_targets(api.associated_devices(group_id), settings.target_devices, settings.policy_group)
    target_ids = [t["id"] for t in targets]
    log.info("targets: %s", ", ".join(f"{t.get('host-name')} (site {t.get('site-id')})" for t in targets))

    # --- what exists in SD-WAN Manager now -----------------------------------------------
    existing_prefix = api.find_parcel("policy-object", object_profile, "data-prefix", settings.prefix_list_name)
    ensure_managed(existing_prefix, "data-prefix list", settings.prefix_list_name, settings.adopt_existing)
    existing_prefixes = prefixes_from_payload(existing_prefix["payload"]) if existing_prefix else []

    # In an existing policy the IPv6 rule is only ours if it matches our list, so look the list up
    # even with IPv6 off.
    existing_ipv6_prefix = None
    own_ipv6_list_ids: set[str] = set()
    if selection.ipv6 or settings.traffic_policy_mode == "existing":
        existing_ipv6_prefix = api.find_parcel("policy-object", object_profile, "data-ipv6-prefix",
                                               settings.ipv6_prefix_list_name)
        if existing_ipv6_prefix is not None and (
                settings.adopt_existing
                or existing_ipv6_prefix.get("payload", {}).get("description") == MANAGED_DESCRIPTION):
            own_ipv6_list_ids.add(existing_ipv6_prefix["parcelId"])
        # The list an earlier run used still identifies its rule if IPV6_PREFIX_LIST_NAME changed since.
        recorded_list = state.get("ipv6_prefix_list") or {}
        if (recorded_list.get("manager") == settings.connection.manager_id and recorded_list.get("policy_group") == group_id
                and recorded_list.get("parcel_id") not in own_ipv6_list_ids):
            listed = next((p for p in api.parcels("policy-object", object_profile)
                           if p.get("parcelId") == recorded_list["parcel_id"]
                           and p.get("parcelType") == "data-ipv6-prefix"), None)
            if listed is not None and listed.get("payload", {}).get("description") == MANAGED_DESCRIPTION:
                own_ipv6_list_ids.add(listed["parcelId"])
    if selection.ipv6:
        ensure_managed(existing_ipv6_prefix, "data-ipv6-prefix list", settings.ipv6_prefix_list_name,
                       settings.adopt_existing)
    else:
        existing_ipv6_prefix = None
    existing_ipv6 = ipv6_prefixes_from_payload(existing_ipv6_prefix["payload"]) if existing_ipv6_prefix else []

    existing_app = existing_app_list = None
    if selection.wants_urls:
        existing_app = api.check_custom_app_name(
            settings.custom_app_full_name, settings.custom_app_name,
            state.get("custom_app_id", ""), settings.adopt_existing, state.get("custom_app_submitted"))
        existing_app_list = api.find_parcel("policy-object", object_profile, "app-list", settings.app_list_name)
        ensure_managed(existing_app_list, "application list", settings.app_list_name, settings.adopt_existing)
    existing_urls = sorted(s.lower() for s in (existing_app or {}).get("serverNames", []))

    existing_tp = api.find_parcel("application-priority", app_profile, "traffic-policy",
                                  settings.traffic_policy_name)
    check_traffic_policy(settings, existing_tp)
    if settings.traffic_policy_mode == "existing":
        foreign = foreign_reserved_sequences(existing_tp["payload"], own_ipv6_list_ids)
        if foreign and selection.ipv6:
            raise SdwanError(
                f"traffic policy {settings.traffic_policy_name!r} already has a rule named "
                f"{', '.join(sorted(set(foreign)))} that this tool did not add; rename that rule in SD-WAN Manager "
                "before turning IPv6 on")
        if foreign and state.get("ipv6_prefixes"):
            raise SdwanError(
                f"traffic policy {settings.traffic_policy_name!r} has a rule named {', '.join(sorted(set(foreign)))} "
                "that may be this tool's IPv6 rule from an earlier run, but it no longer matches a data-ipv6-prefix "
                "list this tool manages (IPV6_PREFIX_LIST_NAME or the policy group changed?). Nothing was written. "
                "Turn IPv6 off with the earlier settings first, or remove that rule in SD-WAN Manager")
    site_uuids: list[str] = []
    if settings.restrict_to_target_sites:
        site_uuids = sorted(api.site_uuids({str(t.get("site-id")) for t in targets}).values())

    # --- what Microsoft says and what the selection takes from it ------------------------
    signature = dict(selection.signature(), instance=settings.ms365_instance, tenant=settings.ms365_tenant)
    need_fetch = (
        force
        or state.get("ms365_version") != version
        or (bool(source.snapshot_id) and state.get("snapshot_id") != source.snapshot_id)
        or state.get("selection_signature") != signature
        or existing_prefixes != state.get("prefixes")
        or existing_ipv6 != state.get("ipv6_prefixes", [])
        or existing_urls != state.get("urls", [])
    )
    if need_fetch:
        sets = source.endpoint_sets()
        selected = apply_selection(selection, sets)
        prefixes, urls, skipped = selected.prefixes, selected.urls, selected.skipped_urls
        ipv6_prefixes = selected.ipv6_prefixes
        log.info("selected %d IPv4 prefixes and %d URLs (%d URLs skipped as unsupported)",
                 len(prefixes), len(urls), len(skipped))
        if selection.ipv6:
            log.info("selected %d IPv6 prefixes", len(ipv6_prefixes))
        for url in skipped:
            log.info("  skipped unsupported URL: %s", url)
    else:
        prefixes, urls, skipped = list(state["prefixes"]), list(state.get("urls", [])), list(state.get("skipped_urls", []))
        ipv6_prefixes = list(state.get("ipv6_prefixes", []))
    result.prefixes, result.urls, result.skipped_urls = prefixes, urls, skipped
    result.ipv6_prefixes = ipv6_prefixes
    result.version, result.snapshot_id = version, source.snapshot_id or state.get("snapshot_id", "")
    if not prefixes and not urls and not ipv6_prefixes:
        raise SdwanError("the selection produced no IP prefixes and no URLs; refusing to continue")

    plan = deploy_plan(settings, group_id, targets, site_uuids, prefixes, urls, ipv6_prefixes)
    pending = state.get("pending_deploy")
    if pending:
        differences = plan_differences(pending.get("plan", {}), plan)
        if differences and not force:
            raise SdwanError(
                f"an earlier run wrote objects for {', '.join(pending.get('plan', {}).get('devices', [])) or '?'} "
                f"but its deploy did not finish (since {pending.get('since')}); this run differs in: "
                f"{', '.join(differences)}. Nothing was written. Run again with the earlier settings to finish "
                "that deploy, or run with --force (web UI: 強制再デプロイ) to deploy the current settings "
                "and drop it")
        if differences:
            log.warning("dropping the unfinished deploy of an earlier run (differs in: %s); deploying the current "
                        "settings instead", ", ".join(differences))
            state.pop("pending_deploy")
            pending = None

    deploy_changes: list[str] = []

    def before_deploy_write(change: str) -> None:
        """Remember that our own write still needs a deploy, so a failed deploy is retried."""
        marker = state.setdefault("pending_deploy", {"since": _now(), "changes": []})
        marker["plan"] = plan
        marker["changes"].append(change)
        store.save(state)

    # --- data-prefix ---------------------------------------------------------------------
    prefix_id: str | None = None
    if prefixes:
        prefix_payload = data_prefix_payload(settings.prefix_list_name, prefixes)
        if existing_prefix is None:
            deploy_changes.append(f"create data-prefix {settings.prefix_list_name} ({len(prefixes)} prefixes)")
            if dry_run:
                prefix_id = PLACEHOLDER_ID
            else:
                before_deploy_write(deploy_changes[-1])
                prefix_id = api.create_parcel("policy-object", object_profile, "data-prefix", prefix_payload)
        else:
            prefix_id = existing_prefix["parcelId"]
            if not payload_matches(existing_prefix["payload"], prefix_payload):
                added = sorted(set(prefixes) - set(existing_prefixes))
                removed = sorted(set(existing_prefixes) - set(prefixes))
                deploy_changes.append(
                    f"update data-prefix {settings.prefix_list_name} (+{len(added)} -{len(removed)})")
                _log_diff("prefixes", added, removed)
                if not dry_run:
                    before_deploy_write(deploy_changes[-1])
                    api.update_parcel("policy-object", object_profile, "data-prefix", prefix_id, prefix_payload)
    elif existing_prefix is not None:
        log.info("IP prefixes are not selected; data-prefix %s is left unused", settings.prefix_list_name)

    # --- data-ipv6-prefix ----------------------------------------------------------------
    ipv6_prefix_id: str | None = None
    if ipv6_prefixes:
        ipv6_payload = data_ipv6_prefix_payload(settings.ipv6_prefix_list_name, ipv6_prefixes)
        if existing_ipv6_prefix is None:
            deploy_changes.append(
                f"create data-ipv6-prefix {settings.ipv6_prefix_list_name} ({len(ipv6_prefixes)} prefixes)")
            if dry_run:
                ipv6_prefix_id = PLACEHOLDER_ID
            else:
                before_deploy_write(deploy_changes[-1])
                ipv6_prefix_id = api.create_parcel("policy-object", object_profile, "data-ipv6-prefix", ipv6_payload)
        else:
            ipv6_prefix_id = existing_ipv6_prefix["parcelId"]
            if not payload_matches(existing_ipv6_prefix["payload"], ipv6_payload):
                added = sorted(set(ipv6_prefixes) - set(existing_ipv6))
                removed = sorted(set(existing_ipv6) - set(ipv6_prefixes))
                deploy_changes.append(
                    f"update data-ipv6-prefix {settings.ipv6_prefix_list_name} (+{len(added)} -{len(removed)})")
                _log_diff("IPv6 prefixes", added, removed)
                if not dry_run:
                    before_deploy_write(deploy_changes[-1])
                    api.update_parcel("policy-object", object_profile, "data-ipv6-prefix", ipv6_prefix_id,
                                      ipv6_payload)
    elif existing_ipv6_prefix is not None:
        log.info("no IPv6 prefixes are selected; data-ipv6-prefix %s is left unused", settings.ipv6_prefix_list_name)
    elif state.get("ipv6_prefixes"):
        log.info("IPv6 is not selected; data-ipv6-prefix %s is left unused", settings.ipv6_prefix_list_name)

    if ipv6_prefix_id and not dry_run:
        state["ipv6_prefix_list"] = {"manager": settings.connection.manager_id, "policy_group": group_id,
                                     "parcel_id": ipv6_prefix_id, "name": settings.ipv6_prefix_list_name}

    # --- custom application (URLs) and its application list ------------------------------
    app_list_id: str | None = None
    custom_app_id = state.get("custom_app_id", "")
    info_changes: list[str] = []
    if urls:
        full_name = settings.custom_app_full_name
        if existing_app is None:
            info_changes.append(f"create custom application {full_name} ({len(urls)} URLs)")
            if not dry_run:
                # Remember the create before sending it, and the id as soon as it is listed, so a
                # timeout or later failure does not leave an app the next run would refuse as foreign.
                state["custom_app_submitted"] = {"name": full_name, "servers": sorted(urls), "at": _now()}
                store.save(state)
                custom_app_id = api.create_custom_app(full_name, urls)
                if custom_app_id:
                    state["custom_app_id"] = custom_app_id
                    state.pop("custom_app_submitted")
                    store.save(state)
                custom_app_id = api.wait_custom_app(full_name, urls)
                if state.pop("custom_app_submitted", None) is not None:
                    state["custom_app_id"] = custom_app_id
                    store.save(state)
        else:
            custom_app_id = existing_app["appId"]
            if custom_app_id != state.get("custom_app_id") and state.get("custom_app_submitted"):
                log.info("custom application %s matches the create sent at %s; recording it as ours",
                         full_name, state["custom_app_submitted"].get("at"))
                state["custom_app_id"] = custom_app_id
                state.pop("custom_app_submitted")
                if not dry_run:
                    store.save(state)
            if existing_urls != urls:
                added = sorted(set(urls) - set(existing_urls))
                removed = sorted(set(existing_urls) - set(urls))
                info_changes.append(f"update custom application {full_name} (+{len(added)} -{len(removed)})")
                _log_diff("URLs", added, removed)
                if not dry_run:
                    api.save_custom_app(full_name, urls, custom_app_id)
            else:
                status = custom_app_status(existing_app)
                if status == "failed":
                    info_changes.append(
                        f"re-apply custom application {full_name} (SD-AVC status {existing_app.get('sdavcStatus')})")
                    if not dry_run:
                        api.save_custom_app(full_name, urls, custom_app_id)
                elif status in ("pending", "unknown") and not dry_run:
                    log.info("custom application %s is still being applied (%s); waiting",
                             full_name, existing_app.get("sdavcStatus"))
                    api.wait_custom_app(full_name, urls, fail_fast=True)

        list_payload = app_list_payload(settings.app_list_name, full_name)
        if existing_app_list is None:
            deploy_changes.append(f"create application list {settings.app_list_name}")
            if dry_run:
                app_list_id = PLACEHOLDER_ID
            else:
                before_deploy_write(deploy_changes[-1])
                app_list_id = api.create_parcel("policy-object", object_profile, "app-list", list_payload)
        else:
            app_list_id = existing_app_list["parcelId"]
            if not payload_matches(existing_app_list["payload"], list_payload):
                deploy_changes.append(f"update application list {settings.app_list_name}")
                if not dry_run:
                    before_deploy_write(deploy_changes[-1])
                    api.update_parcel("policy-object", object_profile, "app-list", app_list_id, list_payload)
    elif selection.wants_urls is False and state.get("custom_app_id"):
        log.info("URLs are not selected; custom application %s is left unused", settings.custom_app_full_name)

    # --- traffic policy ------------------------------------------------------------------
    if settings.traffic_policy_mode == "existing":
        own = ms365_sequences(prefix_id, app_list_id, site_uuids, settings.nat_fallback, settings.dia_interfaces,
                              ipv6_prefix_id)
        if ipv6_prefix_id:
            own_ipv6_list_ids.add(ipv6_prefix_id)
        tp_payload = merge_into_existing(existing_tp["payload"], own, own_ipv6_list_ids)
        verb = "add MS365 rules to"
        # The operator's own rules are theirs to deploy; only ours decide whether we deploy.
        deployed_policy = {"name": settings.traffic_policy_name, "sequences": own}
    else:
        tp_payload = traffic_policy_payload(
            settings.traffic_policy_name, settings.service_vpns, prefix_id, app_list_id, site_uuids,
            settings.nat_fallback, settings.dia_interfaces, ipv6_prefix_id)
        verb = "update"
        deployed_policy = tp_payload
    if existing_tp is None:
        deploy_changes.append(f"create traffic-policy {settings.traffic_policy_name}")
        if not dry_run:
            before_deploy_write(deploy_changes[-1])
            api.create_parcel("application-priority", app_profile, "traffic-policy", tp_payload)
    elif not payload_matches(existing_tp["payload"], tp_payload):
        deploy_changes.append(f"{verb} traffic-policy {settings.traffic_policy_name}")
        if not dry_run:
            before_deploy_write(deploy_changes[-1])
            api.update_parcel("application-priority", app_profile, "traffic-policy",
                              existing_tp["parcelId"], tp_payload)

    result.changes = info_changes + deploy_changes
    current = fingerprint(prefixes + ipv6_prefixes, deployed_policy, target_ids)
    need_deploy = force or bool(deploy_changes) or bool(pending) or state.get("deployed_fingerprint") != current
    stale = [t.get("host-name") for t in targets if str(t.get("policyGroupUpToDate")).lower() == "false"]

    recorded = dict(
        state, client_request_id=client_request_id, last_checked=_now(), ms365_version=version,
        snapshot_id=source.snapshot_id or state.get("snapshot_id", ""),
        selection_signature=signature, prefixes=prefixes, ipv6_prefixes=ipv6_prefixes, urls=urls,
        skipped_urls=skipped,
        custom_app_id=custom_app_id)
    if not need_deploy:
        if stale:
            log.warning("no MS365 change, but %s are not up to date with %s (changes made outside this tool)",
                        ", ".join(stale), settings.policy_group)
        if info_changes:
            for change in info_changes:
                log.info("done: %s (applied by SD-AVC; no policy deploy needed)", change)
        else:
            log.info("no change; nothing to do")
        if not dry_run:
            store.save(recorded)
        return result

    if not deploy_changes and pending:
        result.changes.append(f"deploy (left pending by an earlier run since {pending.get('since')}: "
                              f"{'; '.join(pending.get('changes', []))})")
    elif not deploy_changes:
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
        store.save(dict(state, client_request_id=client_request_id, last_checked=_now(),
                        custom_app_id=custom_app_id))
        raise SdwanError(f"deploy {task_id} failed: {detail}")

    result.deployed = True
    log.info("deploy succeeded on %s", ", ".join(r.get("host-name", r.get("deviceID", "?")) for r in rows))
    recorded.pop("pending_deploy", None)
    store.save(dict(recorded, deployed_fingerprint=current, last_deployed=_now(), last_task_id=task_id))
    return result
