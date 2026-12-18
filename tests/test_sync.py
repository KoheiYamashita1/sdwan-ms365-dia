import tempfile
import unittest
from pathlib import Path

from ms365_dia.config import load_settings
from ms365_dia.sdwan import SdwanApi, SdwanError
from ms365_dia.selection import Selection, default_selection
from ms365_dia.sync import StateStore, run_sync
from tests.fakes import SITE_UUID, FakeManager, FakeMs365

ENDPOINTS_V1 = [
    {"id": 1, "serviceArea": "Exchange", "serviceAreaDisplayName": "Exchange Online", "category": "Optimize",
     "ips": ["13.107.6.152/31", "2603:1006::/40"], "urls": ["outlook.office.com", "*.outlook.com"]},
    {"id": 2, "serviceArea": "SharePoint", "serviceAreaDisplayName": "SharePoint Online", "category": "Allow",
     "ips": ["40.96.0.0/13"], "urls": ["*.sharepoint.com"]},
    {"id": 3, "serviceArea": "Common", "serviceAreaDisplayName": "Microsoft 365 Common", "category": "Default",
     "ips": ["52.108.0.0/14"], "urls": ["*.office.net", "autodiscover.*.onmicrosoft.com"]},
]
ENDPOINTS_V2 = ENDPOINTS_V1 + [
    {"id": 4, "serviceArea": "Exchange", "serviceAreaDisplayName": "Exchange Online", "category": "Optimize",
     "ips": ["52.120.0.0/14"], "urls": []}]
ENV = dict(
    VMANAGE_URL="https://manager.example.com", VMANAGE_USERNAME="user", VMANAGE_PASSWORD="not-a-real-password",
    POLICY_GROUP_NAME="PG", TARGET_DEVICES="BR2", SERVICE_VPNS="Corporate_Users")


class SyncTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = self.settings_with()
        self.manager = FakeManager()
        self.api = SdwanApi(self.manager, sleep=lambda _: None)
        self.store = StateStore(self.settings.state_file)
        self.ms = FakeMs365("2026113000", ENDPOINTS_V1)

    def settings_with(self, **extra):
        return load_settings(dict(ENV, STATE_FILE=str(Path(self.tmp.name) / "state.json"), **extra))

    def run_once(self, selection: Selection | None = None, **kwargs):
        selection = selection or default_selection(self.settings)
        return run_sync(self.settings, selection, self.api, lambda _cid: self.ms, self.store, **kwargs)

    def parcel(self, parcel_type: str) -> dict:
        return next(p for p in self.manager.parcels["policy-object"] if p["parcelType"] == parcel_type)

    def object_parcel(self) -> dict:
        return next(p for p in self.manager.parcels["policy-object"] if p["parcelType"] == "data-prefix")

    def traffic_parcel(self) -> dict:
        return next(p for p in self.manager.parcels["application-priority"]
                    if p["payload"]["name"] == "MS365_DIA")



class IpSyncTest(SyncTestBase):
    """IP-only behaviour with the .env filter selection."""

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
        self.settings = self.settings_with(EXTRA_PREFIXES="198.51.100.0/24")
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
        self.assertEqual(self.manager.custom_apps, [])
        self.assertFalse(self.settings.state_file.exists())

    def test_unknown_target_is_an_error(self) -> None:
        self.settings = self.settings_with(TARGET_DEVICES="BR9")
        with self.assertRaises(SdwanError):
            self.run_once()


class UrlSyncTest(SyncTestBase):
    """Custom application (URL) behaviour and the all/subset selection modes."""

    def run_once(self, selection: Selection | None = None, **kwargs):
        return super().run_once(selection or Selection(mode="all"), **kwargs)

    def traffic(self) -> dict:
        return self.traffic_parcel()["payload"]["data"]

    def test_all_mode_creates_app_list_policy_and_custom_app(self) -> None:
        result = self.run_once()
        self.assertTrue(result.deployed)
        app = self.manager.custom_apps[0]
        self.assertEqual(app["appName"], "MS365DIA-urls-Custom")
        self.assertEqual(app["serverNames"], ["*.office.net", "*.outlook.com", "*.sharepoint.com", "outlook.office.com"])
        self.assertEqual(result.skipped_urls, ["autodiscover.*.onmicrosoft.com"])
        app_list = self.parcel("app-list")["payload"]["data"]["entries"][0]["app"]["value"]
        self.assertEqual(app_list, "MS365DIA-urls-Custom")
        sequences = self.traffic()["sequences"]
        self.assertEqual([q["sequenceId"]["value"] for q in sequences], [1, 11])
        self.assertEqual(sequences[1]["match"]["entries"][0]["appList"]["refId"]["value"],
                         self.parcel("app-list")["parcelId"])
        self.assertTrue(sequences[1]["actions"][0]["nat"]["useVpn"]["value"])
        self.assertEqual(self.store.load()["custom_app_id"], app["appId"])

    def test_all_mode_second_run_does_nothing(self) -> None:
        self.run_once()
        writes = len(self.manager.writes)
        result = self.run_once()
        self.assertEqual(result.changes, [])
        self.assertEqual(len(self.manager.writes), writes)

    def test_subset_takes_only_ticked_apps_for_ips_and_urls_separately(self) -> None:
        selection = Selection(mode="subset", ip_set_ids=[1], url_set_ids=[2, 3])
        result = self.run_once(selection)
        self.assertEqual(result.prefixes, ["13.107.6.152/31"])
        self.assertEqual(result.urls, ["*.office.net", "*.sharepoint.com"])

    def test_switching_an_app_off_removes_its_prefixes(self) -> None:
        self.run_once(Selection(mode="subset", ip_set_ids=[1, 2]))
        result = self.run_once(Selection(mode="subset", ip_set_ids=[1]))
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["update data-prefix MS365_DIA_IPV4 (+0 -1)"])
        self.assertEqual(self.ms.endpoint_calls, 2)

    def test_url_only_change_updates_custom_app_without_deploy(self) -> None:
        self.run_once(Selection(mode="subset", ip_set_ids=[1], url_set_ids=[1]))
        deploys = [w for w in self.manager.writes if w[1].endswith("/device/deploy")]
        result = self.run_once(Selection(mode="subset", ip_set_ids=[1], url_set_ids=[1, 2]))
        self.assertFalse(result.deployed)
        self.assertEqual(result.changes, ["update custom application MS365DIA-urls-Custom (+1 -0)"])
        self.assertIn("*.sharepoint.com", self.manager.custom_apps[0]["serverNames"])
        self.assertEqual([w for w in self.manager.writes if w[1].endswith("/device/deploy")], deploys)

    def test_urls_only_selection_has_no_prefix_rule(self) -> None:
        self.run_once(Selection(mode="subset", url_set_ids=[1]))
        self.assertEqual([q["sequenceId"]["value"] for q in self.traffic()["sequences"]], [11])
        self.assertFalse(any(p["parcelType"] == "data-prefix" for p in self.manager.parcels["policy-object"]))

    def test_dropping_urls_removes_the_url_rule(self) -> None:
        self.run_once()
        result = self.run_once(Selection(mode="subset", ip_set_ids=[1, 2, 3]))
        self.assertTrue(result.deployed)
        self.assertEqual([q["sequenceId"]["value"] for q in self.traffic()["sequences"]], [1])

    def test_empty_selection_is_refused(self) -> None:
        with self.assertRaises(SdwanError):
            self.run_once(Selection(mode="subset"))
        self.assertEqual(self.manager.writes, [])

    def test_builtin_name_collision_is_refused_even_in_dry_run(self) -> None:
        self.settings = self.settings_with(CUSTOM_APP_NAME="office365")
        with self.assertRaises(SdwanError) as ctx:
            self.run_once(dry_run=True)
        self.assertIn("built-in", str(ctx.exception))
        self.assertEqual(self.manager.writes, [])

    def test_foreign_custom_app_with_same_name_is_refused_unless_adopted(self) -> None:
        self.manager.custom_apps.append({"appId": "foreign", "appName": "MS365DIA-urls-Custom",
                                         "serverNames": ["x.example.com"], "sdavcStatus": "Created", "_pending": 0})
        with self.assertRaises(SdwanError) as ctx:
            self.run_once()
        self.assertIn("not created by this tool", str(ctx.exception))
        self.settings = self.settings_with(ADOPT_EXISTING="true")
        self.run_once()
        self.assertEqual(self.manager.custom_apps[0]["serverNames"][0], "*.office.net")

    def test_foreign_prefix_list_with_same_name_is_refused(self) -> None:
        self.manager.parcels["policy-object"].append({
            "parcelId": "cccccccc-0000-0000-0000-000000000001", "parcelType": "data-prefix",
            "payload": {"name": "MS365_DIA_IPV4", "description": "someone else", "data": {"entries": []}}})
        with self.assertRaises(SdwanError):
            self.run_once()

    def test_failure_after_creating_custom_app_still_records_ownership(self) -> None:
        self.manager.preview_error = "boom"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.manager.preview_error = None
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(len(self.manager.custom_apps), 1)


if __name__ == "__main__":
    unittest.main()
