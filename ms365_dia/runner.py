"""Shared entry points used by both the CLI and the web UI."""

from __future__ import annotations

import fcntl
import json
import logging
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import (
    VALID_INSTANCES,
    ConfigError,
    Connection,
    Settings,
    load_connection,
    load_web_options,
)
from .discovery import discover
from .history import History
from .ms365 import Ms365Client
from .policy import MANAGED_DESCRIPTION, foreign_reserved_sequences
from .sdwan import SdwanApi, SdwanError
from .selection import Selection, SelectionError, load_selection
from .snapshots import Snapshot, SnapshotStore
from .sync import LiveSource, SnapshotSource, StateStore, SyncResult, check_traffic_policy, ensure_managed, run_sync
from .vmanage import CloudVManageClient, VManageClient, VManageError

log = logging.getLogger("ms365_dia")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


class Busy(RuntimeError):
    """Another run holds the lock."""


@contextmanager
def run_lock(settings: Settings) -> Iterator[None]:
    with state_lock(settings.state_file):
        yield


@contextmanager
def state_lock(state_file: Path) -> Iterator[None]:
    """The lock shared by syncs and by saving settings, so a run never sees half-saved settings."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with state_file.with_suffix(".lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy("another run is in progress") from exc
        yield


def make_ms365(settings: Settings, client_request_id: str) -> Ms365Client:
    return Ms365Client(settings.ms365_instance, client_request_id, timeout=settings.http_timeout)


def make_client(connection: Connection, timeout: int) -> VManageClient:
    if connection.api_token is not None:
        return CloudVManageClient(connection.api_token.value, connection.api_token.org, timeout=timeout,
                                  login_stamp=connection.login_stamp)
    return VManageClient(connection.url, connection.username, connection.password,
                         verify_ssl=connection.verify_ssl, ca_cert=connection.ca_cert, timeout=timeout)


@contextmanager
def manager_session(connection: Connection, timeout: int = 60) -> Iterator[SdwanApi]:
    client = make_client(connection, timeout)
    client.login()
    try:
        yield SdwanApi(client)
    finally:
        client.logout()


def history_for(settings: Settings) -> History:
    return History(settings.state_file.parent)


def snapshots_for(state_dir: Path) -> SnapshotStore:
    return SnapshotStore(state_dir / "snapshots")


def source_factory(settings: Settings, source: str):
    """`live` asks Microsoft now; `latest` or a snapshot id uses saved data."""
    snapshots = snapshots_for(settings.state_file.parent)
    if source == "live":
        return lambda cid: LiveSource(make_ms365(settings, cid), snapshots, settings.ms365_instance,
                                      settings.ms365_tenant)
    snapshot = snapshots.resolve(source, settings.ms365_instance)
    return lambda _cid: SnapshotSource(snapshot)


def ms365_instance_of(env: dict[str, str]) -> str:
    instance = env.get("MS365_INSTANCE", "").strip() or "Worldwide"
    if instance not in VALID_INSTANCES:
        raise ConfigError(f"MS365_INSTANCE must be one of {', '.join(VALID_INSTANCES)}")
    return instance


def fetch_and_save(env: dict[str, str], trigger: str = "cli") -> tuple[Snapshot, bool]:
    """Fetch from Microsoft and store it locally (no SD-WAN Manager access needed)."""
    options = load_web_options(env)
    instance, tenant = ms365_instance_of(env), env.get("MS365_TENANT", "").strip()
    state_store = StateStore(options.state_file)
    state = state_store.load()
    if not state.get("client_request_id"):
        state["client_request_id"] = str(uuid.uuid4())
        state_store.save(state)
    with History(options.state_file.parent).record(trigger, "fetch") as run:
        run.source = "live"
        ms = Ms365Client(instance, state["client_request_id"])
        version = ms.latest_version()
        snapshot, created = snapshots_for(options.state_file.parent).save(
            instance, tenant, version, ms.endpoints([], tenant))
        run.version, run.snapshot_id = version, snapshot.id
        summary = (f"{'saved new snapshot' if created else 'data unchanged, refreshed'} {snapshot.id}: "
                   f"{snapshot.meta['ipv4']} IPv4 prefixes, {snapshot.meta.get('ipv6', 0)} IPv6 prefixes, "
                   f"{snapshot.meta['urls']} URLs")
        run.changes = [summary]
        log.info("Microsoft 365 %s version %s; %s", instance, version, summary)
        return snapshot, created


def discover_and_save(env: dict[str, str], trigger: str = "cli") -> dict:
    """Collect policy groups, devices, and policies from SD-WAN Manager into <state>/discovery.json."""
    options = load_web_options(env)
    connection = load_connection(env)
    state_dir = options.state_file.parent
    with History(state_dir).record(trigger, "discover") as run:
        data = collect(connection)
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "discovery.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        summary = (f"{len(data['policyGroups'])} policy groups, {len(data['edges'])} WAN edges, "
                   f"Manager {data['managerVersion']}")
        run.changes = [summary]
        log.info("collected %s", summary)
        return data


def run_kind(dry_run: bool, force: bool) -> str:
    return "dry_run" if dry_run else ("force" if force else "apply")


def execute_sync(settings: Settings, dry_run: bool = False, force: bool = False,
                 selection: Selection | None = None, trigger: str = "cli", source: str = "live",
                 reload: Callable[[], Settings] | None = None) -> SyncResult:
    """Log in, run one sync, log out, and record it in the run history.

    `reload` reads the settings again once the lock is held, so a save that was in
    progress is seen whole. Raises SdwanError, VManageError, SelectionError, or Busy
    (Busy is not recorded).
    """
    with run_lock(settings):
        if reload is not None:
            fresh = reload()
            if fresh.state_file != settings.state_file:
                raise ConfigError("STATE_FILE changed while starting; run again")
            settings = fresh
        with history_for(settings).record(trigger, run_kind(dry_run, force)) as run:
            run.source = source
            selection = selection or load_selection(settings)
            factory = source_factory(settings, source)
            with manager_session(settings.connection, settings.http_timeout) as api:
                result = run_sync(settings, selection, api, factory, StateStore(settings.state_file),
                                  dry_run=dry_run, force=force)
            run.changes, run.deployed = result.changes, result.deployed
            run.version, run.snapshot_id = result.version, result.snapshot_id
            return result


def test_connection(connection: Connection, timeout: int = 30) -> str:
    """Log in and return the Manager version."""
    with manager_session(connection, timeout) as api:
        about = api.client.get("/dataservice/client/about") or {}
        return (about.get("data") or {}).get("version", "") if isinstance(about, dict) else ""


def collect(connection: Connection, timeout: int = 60) -> dict:
    with manager_session(connection, timeout) as api:
        return discover(api)


def check_names(settings: Settings, selection: Selection | None = None) -> list[str]:
    """Read-only check that the configured names do not collide with existing objects."""
    selection = selection or load_selection(settings)
    state = StateStore(settings.state_file).load()
    with manager_session(settings.connection, settings.http_timeout) as api:
        group = api.find_policy_group(settings.policy_group)
        object_profile = api.profile_id(group, "policy-object")
        app_profile = api.profile_id(group, "application-priority")
        report = []
        prefix = api.find_parcel("policy-object", object_profile, "data-prefix", settings.prefix_list_name)
        ensure_managed(prefix, "data-prefix list", settings.prefix_list_name, settings.adopt_existing)
        report.append(f"data-prefix {settings.prefix_list_name}: " + ("exists (managed)" if prefix else "free"))
        if selection.ipv6:
            prefix6 = api.find_parcel("policy-object", object_profile, "data-ipv6-prefix",
                                      settings.ipv6_prefix_list_name)
            ensure_managed(prefix6, "data-ipv6-prefix list", settings.ipv6_prefix_list_name, settings.adopt_existing)
            report.append(f"data-ipv6-prefix {settings.ipv6_prefix_list_name}: "
                          + ("exists (managed)" if prefix6 else "free"))
        policy = api.find_parcel("application-priority", app_profile, "traffic-policy", settings.traffic_policy_name)
        check_traffic_policy(settings, policy)
        if settings.traffic_policy_mode == "existing":
            if selection.ipv6:
                managed = prefix6 is not None and (
                    settings.adopt_existing or prefix6.get("payload", {}).get("description") == MANAGED_DESCRIPTION)
                foreign = foreign_reserved_sequences(policy["payload"], {prefix6["parcelId"]} if managed else set())
                if foreign:
                    raise SdwanError(f"traffic policy {settings.traffic_policy_name!r} already has a rule named "
                                     f"{', '.join(sorted(set(foreign)))} that this tool did not add")
            report.append(f"traffic policy {settings.traffic_policy_name}: exists (rules are added to it)")
        else:
            report.append(f"traffic policy {settings.traffic_policy_name}: "
                          + ("exists (managed)" if policy else "free"))
        if selection.wants_urls:
            app = api.check_custom_app_name(settings.custom_app_full_name, settings.custom_app_name,
                                            state.get("custom_app_id", ""), settings.adopt_existing,
                                            state.get("custom_app_submitted"))
            report.append(f"custom application {settings.custom_app_full_name}: "
                          + ("exists (managed)" if app else "free"))
            app_list = api.find_parcel("policy-object", object_profile, "app-list", settings.app_list_name)
            ensure_managed(app_list, "application list", settings.app_list_name, settings.adopt_existing)
            report.append(f"application list {settings.app_list_name}: "
                          + ("exists (managed)" if app_list else "free"))
        return report


__all__ = [
    "Busy", "EXIT_CONFIG", "EXIT_FAILED", "EXIT_OK", "SdwanError", "SelectionError", "VManageError",
    "check_names", "collect", "discover_and_save", "execute_sync", "fetch_and_save", "run_lock", "source_factory", "test_connection",
]
