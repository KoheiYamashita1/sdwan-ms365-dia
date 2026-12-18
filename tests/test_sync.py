import tempfile
import unittest
from pathlib import Path

from ms365_dia.config import load_settings
from ms365_dia.sdwan import SdwanApi, SdwanError
from ms365_dia.sync import StateStore, run_sync
from tests.fakes import SITE_UUID, FakeManager, FakeMs365

ENDPOINTS_V1 = [
    {"id": 1, "category": "Optimize", "ips": ["13.107.6.152/31", "2603:1006::/40"]},
    {"id": 2, "category": "Allow", "ips": ["40.96.0.0/13"]},
    {"id": 3, "category": "Default", "ips": ["52.108.0.0/14"]},
]
ENDPOINTS_V2 = ENDPOINTS_V1 + [{"id": 4, "category": "Optimize", "ips": ["52.120.0.0/14"]}]


class SyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = load_settings({
            "VMANAGE_URL": "https://manager.example.com",
            "VMANAGE_USERNAME": "user",
            "VMANAGE_PASSWORD": "not-a-real-password",
            "POLICY_GROUP_NAME": "PG",
            "TARGET_DEVICES": "BR2",
            "SERVICE_VPNS": "Corporate_Users",
            "STATE_FILE": str(Path(self.tmp.name) / "state.json"),
        })
        self.manager = FakeManager()
        self.api = SdwanApi(self.manager, sleep=lambda _: None)
        self.store = StateStore(self.settings.state_file)
        self.ms = FakeMs365("2026113000", ENDPOINTS_V1)

    def run_once(self, **kwargs):
        return run_sync(self.settings, self.api, lambda _cid: self.ms, self.store, **kwargs)

    def object_parcel(self) -> dict:
        return next(p for p in self.manager.parcels["policy-object"] if p["parcelType"] == "data-prefix")

    def traffic_parcel(self) -> dict:
        return next(p for p in self.manager.parcels["application-priority"]
                    if p["payload"]["name"] == "MS365_DIA")

    def test_first_run_creates_objects_and_deploys(self) -> None:
        result = self.run_once()
        self.assertTrue(result.deployed)
        entries = self.object_parcel()["payload"]["data"]["entries"]
        self.assertEqual([e["ipv4Address"]["value"] for e in entries], ["13.107.6.152", "40.96.0.0"])
        data = self.traffic_parcel()["payload"]["data"]
        self.assertEqual(data["target"]["direction"]["value"], "service")
        seq = data["sequences"][0]
        self.assertEqual(seq["match"]["entries"][0]["destinationDataPrefixList"]["refId"]["value"],
                         self.object_parcel()["parcelId"])
        self.assertEqual(seq["match"]["entries"][1]["hierarchyUuid"]["value"], [SITE_UUID])
        self.assertTrue(seq["actions"][0]["nat"]["useVpn"]["value"])
        self.assertIn(("POST", "/dataservice/v1/policy-group/11111111-1111-1111-1111-111111111111/device/deploy"),
                      self.manager.writes)
        self.assertEqual(self.store.load()["ms365_version"], "2026113000")

    def test_second_run_without_change_does_nothing(self) -> None:
        self.run_once()
        writes = len(self.manager.writes)
        result = self.run_once()
        self.assertFalse(result.deployed)
        self.assertEqual(result.changes, [])
        self.assertEqual(len(self.manager.writes), writes)
        self.assertEqual(self.ms.endpoint_calls, 1, "endpoints must not be refetched when the version is unchanged")

    def test_new_version_with_new_prefix_updates_and_redeploys(self) -> None:
        self.run_once()
        self.ms.version, self.ms.records = "2026123000", ENDPOINTS_V2
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["update data-prefix MS365_DIA_IPV4 (+1 -0)"])
        self.assertEqual(len([e for e in self.object_parcel()["payload"]["data"]["entries"]]), 3)

    def test_new_version_with_same_prefixes_does_not_deploy(self) -> None:
        self.run_once()
        writes = len(self.manager.writes)
        self.ms.version = "2026123000"
        result = self.run_once()
        self.assertFalse(result.deployed)
        self.assertEqual(len(self.manager.writes), writes)
        self.assertEqual(self.store.load()["ms365_version"], "2026123000")

    def test_changed_selection_refetches_without_version_change(self) -> None:
        self.run_once()
        self.settings = load_settings(dict(
            VMANAGE_URL="https://manager.example.com", VMANAGE_USERNAME="u", VMANAGE_PASSWORD="p",
            POLICY_GROUP_NAME="PG", TARGET_DEVICES="BR2", SERVICE_VPNS="Corporate_Users",
            EXTRA_PREFIXES="198.51.100.0/24", STATE_FILE=str(self.settings.state_file)))
        result = self.run_once()
        self.assertEqual(self.ms.endpoint_calls, 2)
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["update data-prefix MS365_DIA_IPV4 (+1 -0)"])

    def test_manual_edit_of_prefix_list_is_reverted(self) -> None:
        self.run_once()
        self.object_parcel()["payload"]["data"]["entries"].pop()
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertTrue(result.changes[0].startswith("update data-prefix"))

    def test_failed_deploy_is_retried_next_run(self) -> None:
        self.manager.deploy_status = "Failure"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.assertNotIn("deployed_fingerprint", self.store.load())
        self.manager.deploy_status = "Success"
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["deploy (objects already current, last deploy not recorded)"])

    def test_preview_error_stops_before_deploy(self) -> None:
        self.manager.preview_error = "GNGRP0012 syntax error"
        with self.assertRaises(SdwanError) as ctx:
            self.run_once()
        self.assertIn("GNGRP0012", str(ctx.exception))
        self.assertFalse(any(path.endswith("/device/deploy") for _, path in self.manager.writes))

    def test_dry_run_writes_nothing(self) -> None:
        result = self.run_once(dry_run=True)
        self.assertFalse(result.deployed)
        self.assertEqual(len(result.changes), 2)
        self.assertEqual(self.manager.writes, [])
        self.assertFalse(self.settings.state_file.exists())

    def test_unknown_target_is_an_error(self) -> None:
        self.settings = load_settings(dict(
            VMANAGE_URL="https://m.example.com", VMANAGE_USERNAME="u", VMANAGE_PASSWORD="p",
            POLICY_GROUP_NAME="PG", TARGET_DEVICES="BR9", SERVICE_VPNS="v",
            STATE_FILE=str(self.settings.state_file)))
        with self.assertRaises(SdwanError):
            self.run_once()


if __name__ == "__main__":
    unittest.main()
