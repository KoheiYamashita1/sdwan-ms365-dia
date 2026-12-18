"""Policy group, feature-profile parcel, preview, and deploy calls."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from .vmanage import VManageError

FP = "/dataservice/v1/feature-profile/sdwan"
PG = "/dataservice/v1/policy-group"
DONE_STATUSES = {"success", "failure", "failed", "skipped"}


class Transport(Protocol):
    def get(self, path: str) -> object: ...
    def post(self, path: str, body: object) -> object: ...
    def put(self, path: str, body: object) -> object: ...


class SdwanError(RuntimeError):
    pass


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
