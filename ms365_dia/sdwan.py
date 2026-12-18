"""Policy group, feature-profile parcel, preview, and deploy calls."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from .vmanage import VManageError

FP = "/dataservice/v1/feature-profile/sdwan"
CUSTOM_APP = "/dataservice/template/policy/customapp"
APP_REGISTRY = "/dataservice/app-registry/app"
CUSTOM_APP_OK = {"created", "successfully updated"}
PG = "/dataservice/v1/policy-group"
DONE_STATUSES = {"success", "failure", "failed", "skipped"}


class Transport(Protocol):
    def get(self, path: str) -> object: ...
    def post(self, path: str, body: object) -> object: ...
    def put(self, path: str, body: object) -> object: ...


class SdwanError(RuntimeError):
    pass


def custom_app_status(app: dict) -> str:
    """`ok`, `failed`, `pending`, or `unknown` (no status reported) for a custom application."""
    status = str(app.get("sdavcStatus") or "").strip().lower()
    if not status:
        return "unknown"
    if status in CUSTOM_APP_OK:
        return "ok"
    if "fail" in status or "error" in status:
        return "failed"
    return "pending"


class SdwanApi:
    def __init__(self, client: Transport, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.client = client
        self._sleep = sleep
        self._clock = clock

    def find_policy_group(self, name: str) -> dict:
        groups = self.client.get(PG) or []
        matches = [g for g in groups if g.get("name") == name]
        if not matches:
            raise SdwanError(f"policy group {name!r} not found")
        return matches[0]

    @staticmethod
    def profile_id(group: dict, profile_type: str) -> str:
        for profile in group.get("profiles", []):
            if profile.get("type") == profile_type:
                return profile["id"]
        raise SdwanError(f"policy group {group.get('name')!r} has no {profile_type} profile")

    def parcels(self, profile_type: str, profile_id: str) -> list[dict]:
        profile = self.client.get(f"{FP}/{profile_type}/{profile_id}") or {}
        return list(profile.get("associatedProfileParcels", []))

    def find_parcel(self, profile_type: str, profile_id: str, parcel_type: str, name: str) -> dict | None:
        """Return the named parcel with its full payload.

        The profile listing omits each parcel's `data`, so the match is
        re-read individually before it is compared.
        """
        for parcel in self.parcels(profile_type, profile_id):
            if parcel.get("parcelType") == parcel_type and parcel.get("payload", {}).get("name") == name:
                return self.client.get(f"{FP}/{profile_type}/{profile_id}/{parcel_type}/{parcel['parcelId']}")
        return None

    def create_parcel(self, profile_type: str, profile_id: str, parcel_type: str, payload: dict) -> str:
        result = self.client.post(f"{FP}/{profile_type}/{profile_id}/{parcel_type}", payload) or {}
        # policy-object parcels answer {"parcelId"}, traffic-policy answers {"id"}.
        parcel_id = (result.get("parcelId") or result.get("id")) if isinstance(result, dict) else None
        if not parcel_id:
            raise SdwanError(f"creating {parcel_type} returned no parcelId: {result!r}")
        return parcel_id

    def update_parcel(self, profile_type: str, profile_id: str, parcel_type: str, parcel_id: str,
                      payload: dict) -> None:
        self.client.put(f"{FP}/{profile_type}/{profile_id}/{parcel_type}/{parcel_id}", payload)

    def custom_apps(self) -> list[dict]:
        result = self.client.get(CUSTOM_APP) or {}
        return list(result.get("data", []))

    def find_custom_app(self, full_name: str) -> dict | None:
        for app in self.custom_apps():
            if app.get("appName", "").lower() == full_name.lower():
                return app
        return None

    def builtin_app_names(self) -> set[str]:
        result = self.client.get(APP_REGISTRY) or {}
        return {a["appName"].lower() for a in result.get("data", [])
                if a.get("applicationSource") != "custom" and a.get("appName")}

    def check_custom_app_name(self, full_name: str, base_name: str, managed_app_id: str,
                              adopt: bool, submitted: dict | None = None) -> dict | None:
        """Refuse names that collide with a built-in application or an app we did not create.

        vManage silently accepts a custom application whose name equals a built-in
        application, which later breaks policies that reference it. Returns the
        existing app when it is ours (or adopted), otherwise None. `submitted` is a
        create this tool sent whose app id was never seen; an app counts as ours only
        if its name and servers are exactly what that create asked for.
        """
        builtin = self.builtin_app_names()
        for candidate in (full_name.lower(), base_name.lower()):
            if candidate in builtin:
                raise SdwanError(
                    f"custom application name {full_name!r} collides with a built-in application "
                    f"({candidate!r}); set CUSTOM_APP_NAME to something unique")
        existing = self.find_custom_app(full_name)
        if existing is None:
            return None
        if existing.get("appId") == managed_app_id or adopt:
            return existing
        if (submitted and submitted.get("name", "").lower() == full_name.lower()
                and sorted(submitted.get("servers", [])) == sorted(existing.get("serverNames", []))):
            return existing
        raise SdwanError(
            f"a custom application named {full_name!r} already exists and was not created by this "
            "tool; choose another CUSTOM_APP_NAME, or set ADOPT_EXISTING=true to take it over")

    def create_custom_app(self, full_name: str, servers: list[str], timeout: int = 60,
                          interval: float = 3.0) -> str:
        """Send the create and return the new app id once it is listed ("" if not listed in time).

        Only an app with this name and exactly these servers counts as the one created.
        """
        self.client.post(CUSTOM_APP, {"appName": full_name, "serverNames": servers})
        deadline = self._clock() + timeout
        wanted = sorted(servers)
        while True:
            app = self.find_custom_app(full_name)
            if app and app.get("appId") and sorted(app.get("serverNames", [])) == wanted:
                return app["appId"]
            if self._clock() >= deadline:
                return ""
            self._sleep(interval)

    def save_custom_app(self, full_name: str, servers: list[str], app_id: str | None,
                        timeout: int = 180, interval: float = 3.0) -> str:
        """Create or update a custom application and wait until SD-AVC has applied it.

        vManage answers with a task id and applies the change asynchronously.
        """
        body = {"appName": full_name, "serverNames": servers}
        if app_id:
            self.client.put(f"{CUSTOM_APP}/{app_id}", body)
        else:
            self.client.post(CUSTOM_APP, body)
        return self.wait_custom_app(full_name, servers, timeout, interval)

    def wait_custom_app(self, full_name: str, servers: list[str], timeout: int = 180, interval: float = 3.0,
                        fail_fast: bool = False) -> str:
        """Wait until the custom application has these servers and SD-AVC reports it applied.

        Right after a create or update the old status can still be listed, so a
        failed status only ends the wait early when `fail_fast` is set.
        """
        deadline = self._clock() + timeout
        wanted = sorted(servers)
        while True:
            app = self.find_custom_app(full_name)
            if app and sorted(app.get("serverNames", [])) == wanted:
                status = custom_app_status(app)
                if status == "ok":
                    return app["appId"]
                if status == "failed" and fail_fast:
                    raise SdwanError(f"custom application {full_name!r} failed to apply ({app.get('sdavcStatus')})")
            if self._clock() >= deadline:
                status = app.get("sdavcStatus") if app else "not found"
                raise SdwanError(f"custom application {full_name!r} was not applied in {timeout}s ({status})")
            self._sleep(interval)

    def associated_devices(self, group_id: str) -> list[dict]:
        result = self.client.get(f"{PG}/{group_id}/device/associate") or {}
        return list(result.get("devices", []))

    def site_uuids(self, site_ids: set[str]) -> dict[str, str]:
        nodes = self.client.get("/dataservice/v1/network-hierarchy") or []
        found: dict[str, str] = {}
        for node in nodes:
            data = node.get("data") or {}
            site_id = (data.get("hierarchyId") or {}).get("siteId")
            if data.get("label") == "SITE" and site_id is not None and str(site_id) in site_ids:
                found[str(site_id)] = node.get("uuid") or node.get("id")
        missing = site_ids - found.keys()
        if missing:
            raise SdwanError(f"network hierarchy has no site node for site-id {', '.join(sorted(missing))}")
        return found

    def controllers(self) -> list[dict]:
        result = self.client.get("/dataservice/system/device/controllers") or {}
        return [c for c in result.get("data", []) if c.get("deviceType") == "vsmart"]

    def preview(self, group_id: str, device_id: str) -> dict:
        try:
            result = self.client.post(f"{PG}/{group_id}/device/{device_id}/preview", {})
        except VManageError as exc:
            raise SdwanError(f"preview for {device_id} failed: {exc}\n{exc.body}") from exc
        return result if isinstance(result, dict) else {}

    def deploy(self, group_id: str, device_ids: list[str]) -> str:
        body = {"devices": [{"id": d} for d in device_ids]}
        result = self.client.post(f"{PG}/{group_id}/device/deploy", body) or {}
        task_id = result.get("parentTaskId") if isinstance(result, dict) else None
        if not task_id:
            raise SdwanError(f"deploy returned no parentTaskId: {result!r}")
        return task_id

    def wait_for_task(self, task_id: str, timeout: int, interval: float = 10.0) -> list[dict]:
        deadline = self._clock() + timeout
        while True:
            result = self.client.get(f"/dataservice/device/action/status/{task_id}") or {}
            rows = list(result.get("data", []))
            summary = (result.get("summary") or {}).get("status", "")
            row_states = [str(r.get("statusId") or r.get("status", "")).lower() for r in rows]
            if rows and (summary == "done" or all(s in DONE_STATUSES for s in row_states)):
                return rows
            if self._clock() >= deadline:
                raise SdwanError(f"task {task_id} did not finish within {timeout}s")
            self._sleep(interval)
