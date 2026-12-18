import json
import tempfile
import unittest
from pathlib import Path

from ms365_dia.config import load_settings
from ms365_dia.sdwan import SdwanApi, SdwanError
from ms365_dia.selection import Selection, default_selection
from ms365_dia.snapshots import SnapshotStore
from ms365_dia.sync import LiveSource, SnapshotSource, StateStore, run_sync
from tests.fakes import DEVICE_ID, GROUP_ID, SITE_UUID, FakeManager, FakeMs365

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
        self.snapshots = SnapshotStore(Path(self.tmp.name) / "snapshots")
        self.source = "live"

    def settings_with(self, **extra):
        return load_settings(dict(ENV, STATE_FILE=str(Path(self.tmp.name) / "state.json"), **extra))

    def run_once(self, selection: Selection | None = None, **kwargs):
        selection = selection or default_selection(self.settings)
        return run_sync(self.settings, selection, self.api, self.make_source, self.store, **kwargs)

    def make_source(self, _client_request_id: str):
        if self.source == "live":
            return LiveSource(self.ms, self.snapshots, "Worldwide", "")
        return SnapshotSource(self.snapshots.resolve(self.source, "Worldwide"))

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
        self.assertEqual(len(result.changes), 1)
        self.assertTrue(result.changes[0].startswith("deploy (left pending by an earlier run"), result.changes)
        self.assertNotIn("pending_deploy", self.store.load())

    def test_restored_object_whose_deploy_failed_is_deployed_next_run(self) -> None:
        self.run_once()
        self.object_parcel()["payload"]["data"]["entries"].pop()
        self.manager.deploy_status = "Failure"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.assertIn("pending_deploy", self.store.load())
        self.manager.deploy_status = "Success"
        self.manager.up_to_date = "False"
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertNotIn("pending_deploy", self.store.load())

    def fail_first_deploy_then_add_br3(self) -> None:
        self.manager.extra_devices = [{"id": "BR3-ID", "host-name": "BR3", "deviceIP": "192.0.2.3",
                                       "site-id": "2", "policyGroupUpToDate": "True"}]
        self.manager.deploy_status = "Failure"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.manager.deploy_status = "Success"

    def test_unfinished_deploy_for_other_devices_stops_before_writing(self) -> None:
        self.fail_first_deploy_then_add_br3()
        writes, deploys = len(self.manager.writes), len(self.manager.deploy_bodies)
        self.settings = self.settings_with(TARGET_DEVICES="BR3")
        for dry_run in (True, False):
            with self.assertRaisesRegex(SdwanError, "target devices"):
                self.run_once(dry_run=dry_run)
        self.assertEqual((len(self.manager.writes), len(self.manager.deploy_bodies)), (writes, deploys))
        self.assertIn("pending_deploy", self.store.load())

    def test_force_deploys_only_the_current_targets_and_drops_the_unfinished_deploy(self) -> None:
        self.fail_first_deploy_then_add_br3()
        self.settings = self.settings_with(TARGET_DEVICES="BR3")
        result = self.run_once(force=True)
        self.assertTrue(result.deployed)
        self.assertEqual([d["id"] for d in self.manager.deploy_bodies[-1]["devices"]], ["BR3-ID"])
        self.assertNotIn("pending_deploy", self.store.load())

    def test_unfinished_deploy_stops_when_a_target_moved_to_another_site(self) -> None:
        self.manager.deploy_status = "Failure"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.manager.deploy_status = "Success"
        writes = len(self.manager.writes)
        listing = self.manager.get("/dataservice/v1/network-hierarchy")
        listing[1]["data"]["hierarchyId"]["siteId"] = 3
        self.manager.get_overrides["/dataservice/v1/network-hierarchy"] = listing
        associate = f"/dataservice/v1/policy-group/{GROUP_ID}/device/associate"
        devices = self.manager.get(associate)
        devices["devices"][0]["site-id"] = "3"
        self.manager.get_overrides[associate] = devices
        with self.assertRaisesRegex(SdwanError, "target sites"):
            self.run_once()
        self.assertEqual(len(self.manager.writes), writes)

    def test_unfinished_deploy_recorded_by_an_older_version_stops(self) -> None:
        self.run_once()
        state = self.store.load()
        state["pending_deploy"] = {"since": "2026-12-18T00:00:00+00:00", "devices": [DEVICE_ID], "changes": ["x"]}
        self.store.save(state)
        self.manager.up_to_date = "False"
        with self.assertRaisesRegex(SdwanError, "Nothing was written"):
            self.run_once()

    def test_unfinished_deploy_with_other_content_stops(self) -> None:
        self.manager.deploy_status = "Failure"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.manager.deploy_status = "Success"
        self.settings = self.settings_with(NAT_FALLBACK="false")
        with self.assertRaisesRegex(SdwanError, "traffic policy settings"):
            self.run_once()

    def test_changes_made_by_others_alone_are_not_deployed(self) -> None:
        self.run_once()
        self.manager.up_to_date = "False"
        writes = len(self.manager.writes)
        result = self.run_once()
        self.assertFalse(result.deployed)
        self.assertEqual(len(self.manager.writes), writes)

    def test_unknown_site_is_refused_before_any_write(self) -> None:
        self.manager.get_overrides["/dataservice/v1/network-hierarchy"] = []
        with self.assertRaises(SdwanError):
            self.run_once()
        self.assertEqual(self.manager.writes, [])

    def test_foreign_traffic_policy_is_refused_before_any_write(self) -> None:
        self.manager.parcels["application-priority"].append({
            "parcelId": "cccccccc-0000-0000-0000-000000000002", "parcelType": "traffic-policy",
            "payload": {"name": "MS365_DIA", "description": "someone else", "data": {}}})
        with self.assertRaises(SdwanError):
            self.run_once(Selection(mode="all"))
        self.assertEqual(self.manager.writes, [])
        self.assertEqual(self.manager.custom_apps, [])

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

    def test_failed_custom_app_is_reapplied_even_if_urls_match(self) -> None:
        self.run_once()
        self.manager.custom_apps[0]["sdavcStatus"] = "Failed"
        result = self.run_once()
        self.assertEqual(result.changes, ["re-apply custom application MS365DIA-urls-Custom (SD-AVC status Failed)"])
        self.assertEqual(self.manager.custom_apps[0]["sdavcStatus"], "Successfully Updated")
        self.assertFalse(result.deployed)

    def test_custom_app_without_a_status_is_not_taken_as_applied(self) -> None:
        find = self.api.find_custom_app

        def without_status(name):
            app = find(name)
            if app:
                app.pop("sdavcStatus", None)
            return app
        self.api.find_custom_app = without_status
        self.api._clock = iter(range(0, 10000, 200)).__next__
        with self.assertRaisesRegex(SdwanError, "was not applied"):
            self.run_once(Selection(mode="all"))
        self.assertEqual(self.manager.deploy_bodies, [])

    def test_run_after_a_create_that_timed_out_finishes_the_job(self) -> None:
        self.manager.apply_delay = 50
        self.api._clock = iter(range(0, 100000, 200)).__next__
        with self.assertRaisesRegex(SdwanError, "was not applied"):
            self.run_once()
        self.assertEqual(self.store.load()["custom_app_id"], self.manager.custom_apps[0]["appId"])
        self.assertEqual(self.manager.deploy_bodies, [])
        self.manager.custom_apps[0]["_pending"] = 0
        self.assertTrue(self.run_once().deployed)

    def submit_create_that_is_never_listed(self) -> None:
        find = self.api.find_custom_app
        self.api.find_custom_app = lambda name: None
        self.api._clock = iter(range(0, 100000, 200)).__next__
        with self.assertRaisesRegex(SdwanError, "was not applied"):
            self.run_once()
        self.api.find_custom_app = find
        self.assertNotIn("custom_app_id", self.store.load())
        self.assertIn("custom_app_submitted", self.store.load())

    def test_app_matching_the_submitted_create_is_taken_as_ours(self) -> None:
        self.submit_create_that_is_never_listed()
        self.assertTrue(self.run_once().deployed)
        state = self.store.load()
        self.assertEqual(state["custom_app_id"], self.manager.custom_apps[0]["appId"])
        self.assertNotIn("custom_app_submitted", state)

    def test_same_name_with_other_servers_is_still_foreign(self) -> None:
        self.submit_create_that_is_never_listed()
        self.manager.custom_apps[0]["serverNames"] = ["other.example.com"]
        with self.assertRaisesRegex(SdwanError, "not created by this tool"):
            self.run_once()

    def test_other_app_listed_right_after_our_create_is_never_recorded_as_ours(self) -> None:
        post = self.manager.post

        def create_still_queued(path, body):
            if not path.endswith("/customapp"):
                return post(path, body)
            self.manager.custom_apps.append({"appId": "other", "appName": body["appName"], "_pending": 0,
                                             "serverNames": ["other.example.com"], "sdavcStatus": "Created"})
            return {"taskId": "queued"}
        self.manager.post = create_still_queued
        self.api._clock = iter(range(0, 100000, 200)).__next__
        with self.assertRaises(SdwanError):
            self.run_once()
        self.assertNotEqual(self.store.load().get("custom_app_id"), "other")
        self.manager.post = post
        with self.assertRaisesRegex(SdwanError, "not created by this tool"):
            self.run_once()
        self.assertFalse(any(path.endswith("/customapp/other") for _, path in self.manager.writes))

    def test_custom_app_still_processing_is_waited_for(self) -> None:
        self.run_once()
        app = self.manager.custom_apps[0]
        app["sdavcStatus"], app["_pending"] = "Successfully Updated", 3
        self.assertEqual(self.run_once().changes, [])
        self.assertEqual(app["_pending"], 0)

    def test_custom_app_that_fails_while_waiting_is_an_error(self) -> None:
        self.run_once()
        app = self.manager.custom_apps[0]
        app["sdavcStatus"], app["_pending"], app["_then"] = "Successfully Updated", 2, "Failed"
        with self.assertRaisesRegex(SdwanError, "failed to apply"):
            self.run_once()

    def test_failure_after_creating_custom_app_still_records_ownership(self) -> None:
        self.manager.preview_error = "boom"
        with self.assertRaises(SdwanError):
            self.run_once()
        self.manager.preview_error = None
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(len(self.manager.custom_apps), 1)


class Ipv6SyncTest(SyncTestBase):
    """IPv6 prefixes go into their own data-ipv6-prefix list and NAT DIA rule, only when selected."""

    def ipv6_parcels(self) -> list[dict]:
        return [p for p in self.manager.parcels["policy-object"] if p["parcelType"] == "data-ipv6-prefix"]

    def sequence_names(self) -> list[str]:
        return [q["sequenceName"]["value"] for q in self.traffic_parcel()["payload"]["data"]["sequences"]]

    def test_ipv6_off_writes_nothing_for_ipv6(self) -> None:
        result = self.run_once()
        self.assertEqual(self.ipv6_parcels(), [])
        self.assertEqual(self.sequence_names(), ["ms365-dia"])
        self.assertEqual(result.ipv6_prefixes, [])

    def test_state_from_before_ipv6_support_needs_no_redeploy(self) -> None:
        self.run_once()
        state = self.store.load()
        del state["ipv6_prefixes"]
        self.store.save(state)
        writes = len(self.manager.writes)
        result = self.run_once()
        self.assertEqual((result.changes, result.deployed), ([], False))
        self.assertEqual(len(self.manager.writes), writes)

    def test_ipv6_on_creates_the_list_and_rule(self) -> None:
        self.settings = self.settings_with(INCLUDE_IPV6="true")
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertIn("create data-ipv6-prefix MS365_DIA_IPV6 (1 prefixes)", result.changes)
        parcel = self.ipv6_parcels()[0]
        entry = parcel["payload"]["data"]["entries"][0]
        self.assertEqual((entry["ipv6Address"]["value"], entry["ipv6PrefixLength"]["value"]), ("2603:1006::", 40))
        self.assertEqual(self.sequence_names(), ["ms365-dia", "ms365-dia-ipv6"])
        seq = self.traffic_parcel()["payload"]["data"]["sequences"][1]
        self.assertEqual(seq["sequenceIpType"]["value"], "ipv6")
        self.assertEqual(seq["match"]["entries"][0]["destinationDataIpv6PrefixList"]["refId"]["value"], parcel["parcelId"])
        self.assertEqual(seq["match"]["entries"][1]["hierarchyUuid"]["value"], [SITE_UUID])
        self.assertTrue(seq["actions"][0]["nat"]["useVpn"]["value"])
        self.assertEqual(self.store.load()["ipv6_prefixes"], ["2603:1006::/40"])
        writes = len(self.manager.writes)
        self.assertEqual(self.run_once().changes, [])
        self.assertEqual(len(self.manager.writes), writes)

    def test_turning_ipv6_on_and_off_later(self) -> None:
        self.run_once()
        self.settings = self.settings_with(INCLUDE_IPV6="true")
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["create data-ipv6-prefix MS365_DIA_IPV6 (1 prefixes)",
                                          "update traffic-policy MS365_DIA"])
        self.settings = self.settings_with()
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["update traffic-policy MS365_DIA"])
        self.assertEqual(self.sequence_names(), ["ms365-dia"])
        self.assertEqual(len(self.ipv6_parcels()), 1, "the unused list is left in place")

    def test_manual_edit_of_ipv6_list_is_reverted(self) -> None:
        self.settings = self.settings_with(INCLUDE_IPV6="true")
        self.run_once()
        self.ipv6_parcels()[0]["payload"]["data"]["entries"].clear()
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes, ["update data-ipv6-prefix MS365_DIA_IPV6 (+1 -0)"])

    def test_foreign_ipv6_list_with_same_name_is_refused(self) -> None:
        self.manager.parcels["policy-object"].append(
            {"parcelId": "cccccccc-0000-0000-0000-000000000006", "parcelType": "data-ipv6-prefix",
             "payload": {"name": "MS365_DIA_IPV6", "description": "someone else", "data": {"entries": []}}})
        self.settings = self.settings_with(INCLUDE_IPV6="true")
        with self.assertRaisesRegex(SdwanError, "data-ipv6-prefix"):
            self.run_once()
        self.assertEqual(self.manager.writes, [])

    def test_snapshot_fetched_without_ipv6_is_refused_when_ipv6_is_on(self) -> None:
        old, _ = self.snapshots.save("Worldwide", "", "2026113000", ENDPOINTS_V1)
        meta_path = self.snapshots.dir / f"{old.id}.meta.json"
        meta = json.loads(meta_path.read_text())
        del meta["includesIpv6"]
        meta_path.write_text(json.dumps(meta))
        self.ms, self.source = OfflineMs365(), "latest"
        self.settings = self.settings_with(INCLUDE_IPV6="true")
        with self.assertRaisesRegex(SdwanError, "without IPv6"):
            self.run_once()
        self.assertEqual(self.manager.writes, [])
        self.settings = self.settings_with()
        self.assertTrue(self.run_once().deployed, "IPv4-only runs still use the old snapshot")


class OfflineMs365:
    """Stands in for Microsoft when the PC cannot reach it."""

    def latest_version(self) -> str:
        raise AssertionError("Microsoft must not be contacted")

    endpoints = latest_version


class SnapshotSyncTest(SyncTestBase):
    """Deploying Microsoft 365 data that was fetched and saved earlier."""

    def entries(self) -> list[str]:
        return [e["ipv4Address"]["value"] for e in self.object_parcel()["payload"]["data"]["entries"]]

    def test_live_run_saves_a_snapshot_and_records_it(self) -> None:
        result = self.run_once()
        saved = self.snapshots.list()
        self.assertEqual(len(saved), 1)
        self.assertEqual(result.snapshot_id, saved[0]["id"])
        self.assertEqual(self.store.load()["snapshot_id"], saved[0]["id"])

    def test_saved_snapshot_deploys_without_microsoft(self) -> None:
        self.snapshots.save("Worldwide", "", "2026113000", ENDPOINTS_V1)
        self.ms, self.source = OfflineMs365(), "latest"
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(self.entries(), ["13.107.6.152", "40.96.0.0"])

    def test_choosing_an_older_snapshot_rolls_back(self) -> None:
        old, _ = self.snapshots.save("Worldwide", "", "2026113000", ENDPOINTS_V1)
        self.snapshots.save("Worldwide", "", "2026123000", ENDPOINTS_V2)
        self.source = "latest"
        self.run_once()
        self.assertEqual(len(self.entries()), 3)
        self.source = old.id
        result = self.run_once()
        self.assertEqual(result.changes, ["update data-prefix MS365_DIA_IPV4 (+0 -1)"])
        self.assertEqual(self.store.load()["snapshot_id"], old.id)

    def test_same_snapshot_again_changes_nothing(self) -> None:
        self.snapshots.save("Worldwide", "", "2026113000", ENDPOINTS_V1)
        self.source = "latest"
        self.run_once()
        writes = len(self.manager.writes)
        self.assertEqual(self.run_once().changes, [])
        self.assertEqual(len(self.manager.writes), writes)


def foreign_sequence(seq_id: int, name: str) -> dict:
    return {"sequenceId": {"optionType": "global", "value": seq_id},
            "sequenceName": {"optionType": "global", "value": name},
            "baseAction": {"optionType": "global", "value": "accept"},
            "match": {"entries": [{"dscp": {"optionType": "global", "value": [46]}}]}, "actions": []}


class ExistingPolicyTest(SyncTestBase):
    """TRAFFIC_POLICY_MODE=existing: add the rules to a policy the operator chose."""

    def setUp(self) -> None:
        super().setUp()
        self.settings = self.settings_with(TRAFFIC_POLICY_MODE="existing", TRAFFIC_POLICY_NAME="Corp_Policy")
        self.manager.parcels["application-priority"].append({
            "parcelId": "dddddddd-0000-0000-0000-000000000001", "parcelType": "traffic-policy",
            "payload": {"name": "Corp_Policy", "description": "owned by the network team", "data": {
                "target": {"direction": {"optionType": "global", "value": "service"},
                           "vpn": {"optionType": "global", "value": ["Corporate_Users"]}},
                "sequences": [foreign_sequence(1, "voice"), foreign_sequence(11, "video")]}}})

    def policy(self) -> dict:
        return next(p for p in self.manager.parcels["application-priority"]
                    if p["payload"]["name"] == "Corp_Policy")["payload"]

    def layout(self) -> list[tuple[int, str]]:
        return [(q["sequenceId"]["value"], q["sequenceName"]["value"]) for q in self.policy()["data"]["sequences"]]

    def test_rules_go_first_and_others_are_kept_and_renumbered(self) -> None:
        result = self.run_once()
        self.assertTrue(result.deployed)
        self.assertEqual(result.changes[-1], "add MS365 rules to traffic-policy Corp_Policy")
        self.assertEqual(self.layout(), [(1, "ms365-dia"), (11, "voice"), (21, "video")])
        self.assertEqual(self.policy()["description"], "owned by the network team")
        self.assertFalse(any(p["payload"]["name"] == "MS365_DIA" for p in self.manager.parcels["application-priority"]))

    def test_second_run_changes_nothing(self) -> None:
        self.run_once()
        writes = len(self.manager.writes)
        self.assertEqual(self.run_once().changes, [])
        self.assertEqual(len(self.manager.writes), writes)

    def test_url_rule_is_added_and_removed_with_the_selection(self) -> None:
        self.run_once(Selection(mode="all"))
        self.assertEqual(self.layout(), [(1, "ms365-dia"), (11, "ms365-dia-urls"), (21, "voice"), (31, "video")])
        self.run_once(Selection(mode="subset", ip_set_ids=[1]))
        self.assertEqual(self.layout(), [(1, "ms365-dia"), (11, "voice"), (21, "video")])

    def test_ipv6_rule_is_one_of_ours(self) -> None:
        self.run_once(Selection(mode="all", ipv6=True))
        self.assertEqual(self.layout(), [(1, "ms365-dia"), (11, "ms365-dia-urls"), (21, "ms365-dia-ipv6"),
                                         (31, "voice"), (41, "video")])
        self.run_once(Selection(mode="all"))
        self.assertEqual(self.layout(), [(1, "ms365-dia"), (11, "ms365-dia-urls"), (21, "voice"), (31, "video")])

    def test_operator_rule_named_like_the_ipv6_rule_is_not_ours(self) -> None:
        theirs = foreign_sequence(21, "ms365-dia-ipv6")
        self.policy()["data"]["sequences"].append(theirs)
        self.run_once(Selection(mode="all"))
        kept = [q for q in self.policy()["data"]["sequences"] if q["sequenceName"]["value"] == "ms365-dia-ipv6"]
        self.assertEqual([q["match"] for q in kept], [theirs["match"]])

    def test_ipv6_on_with_an_operator_rule_of_the_same_name_stops_before_writing(self) -> None:
        self.policy()["data"]["sequences"].append(foreign_sequence(21, "ms365-dia-ipv6"))
        with self.assertRaisesRegex(SdwanError, "ms365-dia-ipv6"):
            self.run_once(Selection(mode="all", ipv6=True))
        self.assertEqual(self.manager.writes, [])

    def test_ipv6_rule_matching_a_list_we_do_not_manage_is_not_ours(self) -> None:
        self.manager.parcels["policy-object"].append(
            {"parcelId": "cccccccc-0000-0000-0000-000000000006", "parcelType": "data-ipv6-prefix",
             "payload": {"name": "MS365_DIA_IPV6", "description": "someone else", "data": {"entries": []}}})
        theirs = foreign_sequence(21, "ms365-dia-ipv6")
        theirs["match"] = {"entries": [{"destinationDataIpv6PrefixList": {
            "refId": {"optionType": "global", "value": "cccccccc-0000-0000-0000-000000000006"}}}]}
        self.policy()["data"]["sequences"].append(theirs)
        self.run_once(Selection(mode="all"))
        self.assertIn((41, "ms365-dia-ipv6"), self.layout())

    def test_ipv6_off_after_renaming_the_list_still_removes_our_rule(self) -> None:
        self.run_once(Selection(mode="all", ipv6=True))
        self.settings = self.settings_with(TRAFFIC_POLICY_MODE="existing", TRAFFIC_POLICY_NAME="Corp_Policy",
                                           IPV6_PREFIX_LIST_NAME="Renamed_IPv6")
        result = self.run_once(Selection(mode="all"))
        self.assertTrue(result.deployed)
        self.assertNotIn("ms365-dia-ipv6", [name for _, name in self.layout()])

    def test_unclear_ipv6_rule_after_renaming_stops_before_writing(self) -> None:
        self.run_once(Selection(mode="all", ipv6=True))
        state = self.store.load()
        del state["ipv6_prefix_list"]  # as recorded before the list id was kept
        self.store.save(state)
        self.manager.writes.clear()
        self.settings = self.settings_with(TRAFFIC_POLICY_MODE="existing", TRAFFIC_POLICY_NAME="Corp_Policy",
                                           IPV6_PREFIX_LIST_NAME="Renamed_IPv6")
        with self.assertRaisesRegex(SdwanError, "earlier settings"):
            self.run_once(Selection(mode="all"))
        self.assertEqual(self.manager.writes, [])
        self.assertEqual(self.store.load(), state)

    def test_rule_added_by_operator_later_is_kept(self) -> None:
        self.run_once()
        self.policy()["data"]["sequences"].append(foreign_sequence(31, "added-later"))
        result = self.run_once()
        self.assertEqual(result.changes, [])
        self.assertEqual(self.layout()[-1], (31, "added-later"))

    def test_tunnel_policy_is_refused(self) -> None:
        self.policy()["data"]["target"]["direction"]["value"] = "tunnel"
        with self.assertRaisesRegex(SdwanError, "direction"):
            self.run_once(Selection(mode="all"))
        self.assertEqual(self.manager.writes, [])

    def test_missing_policy_is_refused_before_any_write(self) -> None:
        self.settings = self.settings_with(TRAFFIC_POLICY_MODE="existing", TRAFFIC_POLICY_NAME="Nope")
        with self.assertRaisesRegex(SdwanError, "not found"):
            self.run_once(Selection(mode="all"))
        self.assertEqual(self.manager.writes, [])
        self.assertEqual(self.manager.custom_apps, [])


if __name__ == "__main__":
    unittest.main()
