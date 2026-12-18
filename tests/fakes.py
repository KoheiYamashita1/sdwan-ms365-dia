"""In-memory stand-ins for SD-WAN Manager and the Microsoft 365 web service."""

from __future__ import annotations

import copy
import itertools

from ms365_dia.vmanage import VManageError

GROUP_ID = "11111111-1111-1111-1111-111111111111"
APP_PROFILE = "22222222-2222-2222-2222-222222222222"
OBJ_PROFILE = "33333333-3333-3333-3333-333333333333"
SITE_UUID = "44444444-4444-4444-4444-444444444444"
DEVICE_ID = "C8K-00000000-0000-0000-0000-000000000002"
VSMART_UUID = "55555555-5555-5555-5555-555555555555"


class FakeManager:
    def __init__(self) -> None:
        self.ids = (f"aaaaaaaa-0000-0000-0000-{n:012d}" for n in itertools.count(1))
        self.parcels = {"policy-object": [], "application-priority": [
            {"parcelId": "bbbbbbbb-0000-0000-0000-000000000001", "parcelType": "traffic-policy",
             "payload": {"name": "Existing_traffic", "data": {}}},
        ]}
        self.up_to_date = "False"
        self.writes: list[tuple[str, str]] = []
        self.deploy_status = "Success"
        self.preview_error: str | None = None
        self.custom_apps: list[dict] = []
        self.builtin_apps = ["office365", "webex"]
        self.apply_delay = 1  # listings before a new custom app reports "Created"
        self.get_overrides: dict[str, object] = {}
        self.extra_devices: list[dict] = []  # more devices associated with the policy group
        self.deploy_bodies: list[object] = []

    def _profile(self, path: str) -> tuple[str, str] | None:
        prefix = "/dataservice/v1/feature-profile/sdwan/"
        if not path.startswith(prefix):
            return None
        parts = path[len(prefix):].split("/")
        return parts[0], parts[1]

    def get(self, path: str) -> object:
        if path in self.get_overrides:
            return copy.deepcopy(self.get_overrides[path])
        if path == "/dataservice/v1/policy-group":
            return [{"id": GROUP_ID, "name": "PG", "profiles": [
                {"id": APP_PROFILE, "type": "application-priority"},
                {"id": OBJ_PROFILE, "type": "policy-object"},
            ]}]
        if path == f"/dataservice/v1/policy-group/{GROUP_ID}/device/associate":
            return {"devices": [{"id": DEVICE_ID, "host-name": "BR2", "deviceIP": "192.0.2.2",
                                 "site-id": "2", "policyGroupUpToDate": self.up_to_date}]
                    + copy.deepcopy(self.extra_devices)}
        if path == "/dataservice/v1/network-hierarchy":
            return [{"id": "root", "name": "Global", "data": {"label": "GLOBAL"}},
                    {"uuid": SITE_UUID, "name": "SITE_2", "data": {"label": "SITE", "hierarchyId": {"siteId": 2}}}]
        if path == "/dataservice/system/device/controllers":
            return {"data": [{"deviceType": "vsmart", "uuid": VSMART_UUID, "host-name": "vsmart"},
                             {"deviceType": "vbond", "uuid": "x", "host-name": "vbond"}]}
        if path.startswith("/dataservice/device/action/status/"):
            return {"summary": {"status": "done"},
                    "data": [{"host-name": "BR2", "status": self.deploy_status,
                              "statusId": self.deploy_status.lower()}]}
        if path == "/dataservice/app-registry/app":
            return {"data": [{"appName": n, "applicationSource": "inBuiltApps"} for n in self.builtin_apps]
                    + [{"appName": a["appName"], "applicationSource": "custom"} for a in self.custom_apps]}
        if path == "/dataservice/template/policy/customapp":
            listing = []
            for app in self.custom_apps:
                item = {k: v for k, v in app.items() if not k.startswith("_")}
                if app["_pending"] > 0:
                    app["_pending"] -= 1
                    item["sdavcStatus"] = "Processing"
                    if app["_pending"] == 0 and app.get("_then"):
                        app["sdavcStatus"] = app.pop("_then")
                listing.append(item)
            return {"data": listing}
        profile = self._profile(path)
        if profile:
            parts = path.rstrip("/").split("/")
            parcels = self.parcels[profile[0]]
            if len(parts) == 9:
                return copy.deepcopy(next(p for p in parcels if p["parcelId"] == parts[-1]))
            # Like the real Manager, the profile listing omits each parcel's data.
            listing = []
            for parcel in parcels:
                item = copy.deepcopy(parcel)
                item["payload"] = {k: v for k, v in item["payload"].items() if k != "data"}
                listing.append(item)
            return {"associatedProfileParcels": listing}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, body: object) -> object:
        if path.endswith("/preview"):
            if self.preview_error:
                raise VManageError("HTTP 400", 400, self.preview_error)
            return {"existingConfig": "a\n", "newConfig": "a\nb\n"}
        self.writes.append(("POST", path))
        if path == "/dataservice/template/policy/customapp":
            app_id = next(self.ids)
            self.custom_apps.append({"appId": app_id, "appName": body["appName"],
                                     "serverNames": list(body["serverNames"]), "sdavcStatus": "Created",
                                     "_pending": self.apply_delay})
            return {"taskId": "task-1"}
        if path.endswith("/device/deploy"):
            self.deploy_bodies.append(copy.deepcopy(body))
            self.up_to_date = "True"
            return {"parentTaskId": "deploy_policy_group-1"}
        profile_type, _ = self._profile(path)
        parcel_type = path.rsplit("/", 1)[1]
        parcel_id = next(self.ids)
        self.parcels[profile_type].append(
            {"parcelId": parcel_id, "parcelType": parcel_type, "payload": copy.deepcopy(body)})
        self.up_to_date = "False"
        if parcel_type == "traffic-policy":
            return {"id": parcel_id}
        return {"parcelId": parcel_id}

    def put(self, path: str, body: object) -> object:
        self.writes.append(("PUT", path))
        if path.startswith("/dataservice/template/policy/customapp/"):
            app = next(a for a in self.custom_apps if a["appId"] == path.rsplit("/", 1)[1])
            app.update(serverNames=list(body["serverNames"]), sdavcStatus="Successfully Updated",
                       _pending=self.apply_delay)
            return {"taskId": "task-2"}
        profile_type, _ = self._profile(path)
        parcel_id = path.rsplit("/", 1)[1]
        for parcel in self.parcels[profile_type]:
            if parcel["parcelId"] == parcel_id:
                parcel["payload"] = copy.deepcopy(body)
        self.up_to_date = "False"
        return {"parcelId": parcel_id}


class FakeMs365:
    def __init__(self, version: str, endpoints: list[dict]) -> None:
        self.version = version
        self.records = endpoints
        self.endpoint_calls = 0

    def latest_version(self) -> str:
        return self.version

    def endpoints(self, service_areas=(), tenant="") -> list[dict]:
        self.endpoint_calls += 1
        return self.records
