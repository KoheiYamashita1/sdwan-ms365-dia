"""Shared entry points used by both the CLI and the web UI."""

from __future__ import annotations

import fcntl
import logging
import uuid
from contextlib import contextmanager
from collections.abc import Iterator

from .config import Settings
from .ms365 import EndpointSet, Ms365Client
from .sdwan import SdwanApi, SdwanError
from .selection import Selection, SelectionError, load_selection
from .sync import StateStore, SyncResult, ensure_managed, fetch_endpoint_sets, run_sync
from .vmanage import VManageClient, VManageError

log = logging.getLogger("ms365_dia")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


class Busy(RuntimeError):
    """Another run holds the lock."""


@contextmanager
def run_lock(settings: Settings) -> Iterator[None]:
    settings.state_file.parent.mkdir(parents=True, exist_ok=True)
    with settings.state_file.with_suffix(".lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy("another run is in progress") from exc
        yield


def make_ms365(settings: Settings, client_request_id: str) -> Ms365Client:
    return Ms365Client(settings.ms365_instance, client_request_id, timeout=settings.http_timeout)


def make_client(settings: Settings) -> VManageClient:
    return VManageClient(
        settings.vmanage_url, settings.vmanage_username, settings.vmanage_password,
        verify_ssl=settings.vmanage_verify_ssl, ca_cert=settings.vmanage_ca_cert,
        timeout=settings.http_timeout,
    )


def execute_sync(settings: Settings, dry_run: bool = False, force: bool = False,
                 selection: Selection | None = None) -> SyncResult:
    """Log in, run one sync, log out. Raises SdwanError, VManageError, SelectionError, or Busy."""
    selection = selection or load_selection(settings)
    with run_lock(settings):
        client = make_client(settings)
        client.login()
        try:
            return run_sync(settings, selection, SdwanApi(client), lambda cid: make_ms365(settings, cid),
                            StateStore(settings.state_file), dry_run=dry_run, force=force)
        finally:
            client.logout()


def check_names(settings: Settings, selection: Selection | None = None) -> list[str]:
    """Read-only check that the configured names do not collide with existing objects."""
    selection = selection or load_selection(settings)
    state = StateStore(settings.state_file).load()
    client = make_client(settings)
    client.login()
    try:
        api = SdwanApi(client)
        group = api.find_policy_group(settings.policy_group)
        object_profile = api.profile_id(group, "policy-object")
        app_profile = api.profile_id(group, "application-priority")
        report = []
        prefix = api.find_parcel("policy-object", object_profile, "data-prefix", settings.prefix_list_name)
        ensure_managed(prefix, "data-prefix list", settings.prefix_list_name, settings.adopt_existing)
        report.append(f"data-prefix {settings.prefix_list_name}: " + ("exists (managed)" if prefix else "free"))
        policy = api.find_parcel("application-priority", app_profile, "traffic-policy", settings.traffic_policy_name)
        ensure_managed(policy, "traffic policy", settings.traffic_policy_name, settings.adopt_existing)
        report.append(f"traffic policy {settings.traffic_policy_name}: " + ("exists (managed)" if policy else "free"))
        app = api.check_custom_app_name(settings.custom_app_full_name, settings.custom_app_name,
                                        state.get("custom_app_id", ""), settings.adopt_existing)
        report.append(f"custom application {settings.custom_app_full_name}: " + ("exists (managed)" if app else "free"))
        app_list = api.find_parcel("policy-object", object_profile, "app-list", settings.app_list_name)
        ensure_managed(app_list, "application list", settings.app_list_name, settings.adopt_existing)
        report.append(f"application list {settings.app_list_name}: " + ("exists (managed)" if app_list else "free"))
        return report
    finally:
        client.logout()


def fetch_catalog(settings: Settings) -> tuple[str, list[EndpointSet]]:
    """Microsoft's current version and all endpoint sets (no SD-WAN Manager access needed)."""
    state = StateStore(settings.state_file).load()
    ms = make_ms365(settings, state.get("client_request_id") or str(uuid.uuid4()))
    return ms.latest_version(), fetch_endpoint_sets(settings, ms, Selection(mode="all"))


__all__ = [
    "Busy", "EXIT_CONFIG", "EXIT_FAILED", "EXIT_OK", "SdwanError", "SelectionError",
    "VManageError", "check_names", "execute_sync", "fetch_catalog", "run_lock",
]
