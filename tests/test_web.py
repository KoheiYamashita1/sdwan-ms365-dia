import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ms365_dia import web
from ms365_dia.config import ConfigError, load_settings, parse_env_file, write_env_file
from ms365_dia.ms365 import parse_endpoint_sets
from ms365_dia.schedule import LaunchdScheduler
from ms365_dia.runner import Busy, run_lock
from ms365_dia.selection import (
    Selection,
    SelectionError,
    apply_selection,
    load_selection_at,
    save_selection,
    url_is_supported,
)
from ms365_dia.sync import SyncResult
from ms365_dia.vmanage import VManageError
from tests.test_sync import ENDPOINTS_V1, ENDPOINTS_V2, ENV
from tests.test_units import FakeLaunchctl, make_token


def traffic_policy(name: str, direction: str, vpns: list[str], managed: bool = False) -> dict:
    return {"id": f"id-{name}", "name": name, "description": "", "direction": direction, "vpns": vpns,
            "sequenceCount": 1, "sequences": [], "hasOwnRules": False, "managed": managed,
            "canAddRules": direction in ("service", "all")}


DISCOVERY = {
    "collectedAt": "2026-12-18T00:00:00+00:00", "managerVersion": "20.18.1",
    "edges": [{"id": "dev-2", "hostName": "BR2", "systemIp": "192.0.2.2", "siteId": "2"}],
    "configGroups": [{"id": "cg", "name": "CG", "serviceVpns": ["Corporate_Users", "Guest"], "deviceIds": ["dev-2"]}],
    "policyGroups": [{
        "id": "pg", "name": "PG", "description": "", "appPriorityProfile": "APP", "hasPolicyObjectProfile": True,
        "devices": [{"id": "dev-2", "hostName": "BR2", "systemIp": "192.0.2.2", "siteId": "2", "upToDate": True}],
        "trafficPolicies": [traffic_policy("AAR", "tunnel", ["Corporate_Users"]),
                            traffic_policy("Guest_Policy", "service", ["Guest"])],
    }],
}


class SelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sets = parse_endpoint_sets(ENDPOINTS_V1)

    def test_url_support(self) -> None:
        for good in ("outlook.office.com", "*.outlook.com", "*cdn.onenote.net"):
            self.assertTrue(url_is_supported(good), good)
        for bad in ("autodiscover.*.onmicrosoft.com", "a b.com", "", "*.*.com", "bad_host!.com"):
            self.assertFalse(url_is_supported(bad), bad)

    def test_all_includes_everything_and_collapses(self) -> None:
        selected = apply_selection(Selection(mode="all"), self.sets)
        self.assertEqual(selected.prefixes, ["13.107.6.152/31", "40.96.0.0/13", "52.108.0.0/14"])
        self.assertEqual(selected.skipped_urls, ["autodiscover.*.onmicrosoft.com"])

    def test_subset_is_per_set_and_separate_for_ips_and_urls(self) -> None:
        selected = apply_selection(Selection(mode="subset", ip_set_ids=[2], url_set_ids=[1]), self.sets)
        self.assertEqual(selected.prefixes, ["40.96.0.0/13"])
        self.assertEqual(selected.urls, ["*.outlook.com", "outlook.office.com"])

    def test_extras_are_added_and_validated(self) -> None:
        selected = apply_selection(
            Selection(mode="subset", extra_prefixes=["198.51.100.7"], extra_urls=["Example.COM"]), self.sets)
        self.assertEqual(selected.prefixes, ["198.51.100.7/32"])
        self.assertEqual(selected.urls, ["example.com"])
        for bad in ({"extra_prefixes": ["2001:db8::/32"]}, {"extra_urls": ["a.*.com"]},
                    {"mode": "bogus"}, {"ip_set_ids": ["1"]}):
            with self.assertRaises(SelectionError):
                Selection.from_json(bad)

    def test_ipv6_is_off_by_default_and_taken_from_the_same_sets_when_on(self) -> None:
        self.assertEqual(apply_selection(Selection(mode="all"), self.sets).ipv6_prefixes, [])
        selected = apply_selection(Selection(mode="subset", ip_set_ids=[1], ipv6=True), self.sets)
        self.assertEqual(selected.prefixes, ["13.107.6.152/31"])
        self.assertEqual(selected.ipv6_prefixes, ["2603:1006::/40"])
        self.assertEqual(apply_selection(Selection(mode="subset", ip_set_ids=[2], ipv6=True), self.sets).ipv6_prefixes, [])

    def test_ipv6_extra_prefixes_need_ipv6_on(self) -> None:
        selection = Selection.from_json({"mode": "subset", "ipv6": True,
                                         "extra_prefixes": ["2001:db8::1", "198.51.100.0/24"]})
        selected = apply_selection(selection, self.sets)
        self.assertEqual((selected.prefixes, selected.ipv6_prefixes), (["198.51.100.0/24"], ["2001:db8::1/128"]))
        with self.assertRaisesRegex(SelectionError, "IPv6"):
            Selection.from_json({"mode": "subset", "extra_prefixes": ["2001:db8::/32"]})
        with self.assertRaises(SelectionError):
            Selection.from_json({"mode": "subset", "ipv6": "yes"})

    def test_signature_is_unchanged_while_ipv6_is_off(self) -> None:
        self.assertNotIn("ipv6", Selection(mode="all").signature())
        self.assertNotEqual(Selection(mode="all").signature(), Selection(mode="all", ipv6=True).signature())
        self.assertTrue(Selection.from_json(Selection(mode="all", ipv6=True).to_json()).ipv6)

    def test_signature_ignores_known_ids_and_ids_in_all_mode(self) -> None:
        a = Selection(mode="subset", ip_set_ids=[1], known_set_ids=[1])
        b = Selection(mode="subset", ip_set_ids=[1], known_set_ids=[1, 2])
        self.assertEqual(a.signature(), b.signature())
        self.assertEqual(Selection(mode="all", ip_set_ids=[1]).signature(), Selection(mode="all").signature())

    def test_web_host_must_be_loopback(self) -> None:
        with self.assertRaises(ConfigError):
            load_settings(dict(ENV, WEB_HOST="0.0.0.0"))


class WebTestBase(unittest.TestCase):
    env_values = ENV

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.env_file = self.root / ".env"
        values = dict(self.env_values, STATE_FILE=str(self.state_dir / "state.json"),
                      SELECTION_FILE=str(self.state_dir / "selection.json"))
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        self.server, self.app = web.make_server(self.env_file, port=0)
        self.port = self.app.options.port
        self.launchctl = FakeLaunchctl()
        self.app.scheduler = LaunchdScheduler(self.launchctl, self.root / "agents", uid=501)
        self.app.project_dir = self.root
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method: str, path: str, body: object = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        send = {"Content-Type": "application/json"} if body is not None else {}
        send.update(headers or {})
        conn.request(method, path, json.dumps(body) if body is not None else None, send)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def get(self, path: str):
        response, data = self.call("GET", path)
        return response.status, json.loads(data) if data else None

    def post(self, path: str, body: object, **headers):
        response, data = self.call("POST", path, body, dict({"X-CSRF-Token": self.app.token}, **headers))
        return response.status, json.loads(data) if data else None

    def save_snapshot(self, records=ENDPOINTS_V1, version="2026113000"):
        snapshot, _ = self.app.snapshots.save("Worldwide", "", version, records)
        return snapshot

    def write_discovery(self, data: dict = DISCOVERY) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "discovery.json").write_text(json.dumps(data), encoding="utf-8")


class PagesAndSecurityTest(WebTestBase):
    def test_root_goes_to_apply_once_connected(self) -> None:
        response, _ = self.call("GET", "/")
        self.assertEqual((response.status, response.getheader("Location")), (302, "/apply"))

    def test_every_page_embeds_token_and_sets_security_headers(self) -> None:
        for path in web.PAGES:
            response, body = self.call("GET", path)
            self.assertEqual(response.status, 200, path)
            self.assertIn(self.app.token.encode(), body)
            self.assertNotIn(b"__CSRF_TOKEN__", body)
            self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
            self.assertEqual(response.getheader("X-Frame-Options"), "DENY")

    def test_assets_are_served_and_unknown_paths_are_404(self) -> None:
        for path, content_type in web.ASSETS.items():
            response, body = self.call("GET", path)
            self.assertEqual((response.status, response.getheader("Content-Type")), (200, content_type), path)
            self.assertTrue(body)
        self.assertEqual(self.call("GET", "/static/../web.py")[0].status, 404)
        self.assertEqual(self.call("GET", "/api/nope")[0].status, 404)

    def test_foreign_host_header_is_rejected(self) -> None:
        response, _ = self.call("GET", "/api/status", headers={"Host": "evil.example.com"})
        self.assertEqual(response.status, 403)

    def test_post_needs_token_and_matching_origin(self) -> None:
        self.save_snapshot()
        body = {"selection": {"mode": "all"}}
        self.assertEqual(self.call("POST", "/api/preview", body)[0].status, 403)
        self.assertEqual(self.post("/api/preview", body, Origin="http://evil.example.com")[0], 403)
        self.assertEqual(self.post("/api/preview", body, Origin=f"http://127.0.0.1:{self.port}")[0], 200)

    def test_oversized_body_is_rejected_without_reading_it(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/preview")
        for key, value in {"Content-Type": "application/json", "Content-Length": str(10**7),
                           "X-CSRF-Token": self.app.token}.items():
            conn.putheader(key, value)
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_status_never_contains_the_password(self) -> None:
        response, body = self.call("GET", "/api/status")
        self.assertEqual(response.status, 200)
        self.assertNotIn(ENV["VMANAGE_PASSWORD"].encode(), body)
        status = json.loads(body)
        self.assertTrue(status["connection"]["passwordSet"])
        self.assertTrue(status["ready"])


class UnconfiguredTest(WebTestBase):
    env_values = {}

    def test_root_goes_to_setup_and_status_reports_missing(self) -> None:
        response, _ = self.call("GET", "/")
        self.assertEqual(response.getheader("Location"), "/setup")
        status, data = self.get("/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(data["connection"]["configured"])
        self.assertFalse(data["ready"])

    def test_connection_is_tested_then_saved_without_echoing_the_password(self) -> None:
        with mock.patch.object(web, "test_connection", return_value="20.18.1") as tested:
            status, data = self.post("/api/connection", {"url": "https://manager.example.com/", "username": "admin",
                                                         "password": "s3cret pass", "verifySsl": False})
        self.assertEqual((status, data["managerVersion"]), (200, "20.18.1"))
        self.assertNotIn("s3cret", json.dumps(data))
        self.assertEqual(tested.call_args[0][0].url, "https://manager.example.com")
        saved = parse_env_file(self.env_file)
        self.assertEqual((saved["VMANAGE_URL"], saved["VMANAGE_PASSWORD"]), ("https://manager.example.com", "s3cret pass"))

        with mock.patch.object(web, "test_connection", return_value="20.18.1") as tested:
            status, _ = self.post("/api/connection", {"url": "https://manager.example.com:443/", "username": "admin"})
        self.assertEqual(status, 200)
        self.assertEqual(tested.call_args[0][0].password, "s3cret pass", "a blank password keeps the saved one")

    def test_saved_password_is_never_sent_to_another_manager_or_user(self) -> None:
        write_env_file(self.env_file, {"VMANAGE_URL": "https://manager.example.com",
                                       "VMANAGE_USERNAME": "admin", "VMANAGE_PASSWORD": "s3cret pass"})
        before = self.env_file.read_text(encoding="utf-8")
        for label, body in {"host": {"url": "https://evil.example.com", "username": "admin"},
                            "port": {"url": "https://manager.example.com:8443", "username": "admin"},
                            "user": {"url": "https://manager.example.com", "username": "admin2"}}.items():
            with mock.patch.object(web, "test_connection", return_value="20.18.1") as tested:
                status, data = self.post("/api/connection", body)
            self.assertEqual(status, 400, label)
            self.assertIn("パスワード", data["error"])
            tested.assert_not_called()
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), before)

    def test_connection_changed_during_the_test_is_not_overwritten(self) -> None:
        write_env_file(self.env_file, {"VMANAGE_URL": "https://a.example.com", "VMANAGE_USERNAME": "admin",
                                       "VMANAGE_PASSWORD": "password-a"})
        inner = []

        def slow_test(connection):
            if connection.url == "https://a.example.com":
                inner.append(self.post("/api/connection", {"url": "https://b.example.com", "username": "admin",
                                                           "password": "password-b"})[0])
            return "20.18.1"
        with mock.patch.object(web, "test_connection", side_effect=slow_test):
            status, data = self.post("/api/connection", {"url": "https://a.example.com", "username": "admin"})
        self.assertEqual((status, inner), (409, [200]), data)
        saved = parse_env_file(self.env_file)
        self.assertEqual((saved["VMANAGE_URL"], saved["VMANAGE_PASSWORD"]), ("https://b.example.com", "password-b"))

    def test_failed_login_saves_nothing(self) -> None:
        with mock.patch.object(web, "test_connection", side_effect=VManageError("HTTP 401", 401, "")):
            status, data = self.post("/api/connection", {"url": "https://m.example.com", "username": "a", "password": "b"})
        self.assertEqual(status, 400)
        self.assertNotIn("VMANAGE_URL", parse_env_file(self.env_file))

    def test_cloud_login_is_saved_beside_the_dedicated_one_without_echoing_the_token(self) -> None:
        write_env_file(self.env_file, {"VMANAGE_URL": "https://manager.example.com",
                                       "VMANAGE_USERNAME": "admin", "VMANAGE_PASSWORD": "s3cret pass"})
        self.assertEqual(self.get("/api/status")[1]["connection"]["mode"], "dedicated")
        token = make_token()
        with mock.patch.object(web, "test_connection", return_value="20.18.5") as tested:
            status, data = self.post("/api/connection", {"mode": "cloud", "apiToken": json.dumps({"token": token})})
        self.assertEqual((status, data["managerChanged"]), (200, True), data)
        self.assertEqual(tested.call_args[0][0].api_token.value, token)
        self.assertEqual(data["connection"]["apiToken"]["org"], "example-org - 123456")
        self.assertNotIn(token, json.dumps(data) + json.dumps(self.get("/api/status")[1]))
        saved = parse_env_file(self.env_file)
        self.assertEqual((saved["VMANAGE_LOGIN_MODE"], saved["VMANAGE_API_TOKEN"], saved["VMANAGE_PASSWORD"]),
                         ("cloud", token, "s3cret pass"))
        self.assertEqual(self.get("/api/status")[1]["connection"]["label"], "example-org - 123456")

        with mock.patch.object(web, "test_connection", return_value="20.18.5") as tested:
            status, data = self.post("/api/connection", {"mode": "cloud"})
        self.assertEqual((status, data["managerChanged"]), (200, False))
        self.assertEqual(tested.call_args[0][0].api_token.value, token, "a blank token keeps the saved one")

        with mock.patch.object(web, "test_connection", return_value="20.15.1"):
            status, _ = self.post("/api/connection", {"mode": "dedicated", "url": "https://manager.example.com",
                                                      "username": "admin"})
        saved = parse_env_file(self.env_file)
        self.assertEqual((status, saved["VMANAGE_LOGIN_MODE"], saved["VMANAGE_API_TOKEN"]), (200, "dedicated", token))

    def test_bad_cloud_input_is_refused_before_connecting(self) -> None:
        before = self.env_file.read_text(encoding="utf-8")
        with mock.patch.object(web, "test_connection") as tested:
            for body in ({"mode": "cloud"}, {"mode": "cloud", "apiToken": "abc"}, {"mode": "bogus"},
                         {"mode": "cloud", "apiToken": make_token(exp=1)}):
                self.assertEqual(self.post("/api/connection", body)[0], 400, body)
        tested.assert_not_called()
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), before)

    def test_catalog_without_snapshot_is_409(self) -> None:
        self.assertEqual(self.get("/api/catalog")[0], 409)


class TargetTest(WebTestBase):
    def base(self, **extra) -> dict:
        return dict({"policyGroup": "PG", "devices": ["BR2"], "mode": "dedicated", "policyName": "MS365_DIA",
                     "serviceVpns": ["Corporate_Users"], "restrictToSites": True, "natFallback": False,
                     "diaInterfaces": ["GigabitEthernet1"]}, **extra)

    def test_needs_discovery_first(self) -> None:
        self.assertEqual(self.post("/api/settings", {"target": self.base()})[0], 409)

    def test_dedicated_target_is_written_to_env(self) -> None:
        self.write_discovery()
        status, data = self.post("/api/settings", {"target": self.base()})
        self.assertEqual(status, 200, data)
        saved = parse_env_file(self.env_file)
        self.assertEqual((saved["TRAFFIC_POLICY_MODE"], saved["SERVICE_VPNS"], saved["NAT_FALLBACK"]),
                         ("dedicated", "Corporate_Users", "false"))
        self.assertEqual(saved["VMANAGE_PASSWORD"], ENV["VMANAGE_PASSWORD"], "other keys are kept")
        self.assertEqual(self.get("/api/target")[1]["diaInterfaces"], ["GigabitEthernet1"])

    def test_status_reports_a_target_left_from_another_manager(self) -> None:
        self.assertEqual(self.get("/api/status")[1]["targetProblem"], "", "nothing collected yet")
        self.write_discovery()
        self.assertEqual(self.post("/api/settings", {"target": self.base()})[0], 200)
        self.assertEqual(self.get("/api/status")[1]["targetProblem"], "")
        write_env_file(self.env_file, {"TARGET_DEVICES": "BR2,RT01"})
        self.assertIn("RT01", self.get("/api/status")[1]["targetProblem"])
        write_env_file(self.env_file, {"POLICY_GROUP_NAME": "Old-Group"})
        self.assertIn("Old-Group", self.get("/api/status")[1]["targetProblem"])

    def test_existing_target(self) -> None:
        self.write_discovery()
        status, _ = self.post("/api/settings", {"target": self.base(mode="existing", policyName="Guest_Policy")})
        self.assertEqual(status, 200)
        self.assertEqual(parse_env_file(self.env_file)["TRAFFIC_POLICY_NAME"], "Guest_Policy")

    def test_invalid_targets_are_refused(self) -> None:
        self.write_discovery()
        cases = {
            "unknown group": self.base(policyGroup="Nope"),
            "device not in group": self.base(devices=["BR9"]),
            "tunnel policy": self.base(mode="existing", policyName="AAR"),
            "unmanaged same name": self.base(policyName="Guest_Policy", serviceVpns=["Corporate_Users"]),
            "overlapping service policy": self.base(serviceVpns=["Guest"]),
            "no vpn": self.base(serviceVpns=[]),
            "bad interface": self.base(diaInterfaces=["Gi1; rm"]),
        }
        before = self.env_file.read_text(encoding="utf-8")
        for label, body in cases.items():
            self.assertEqual(self.post("/api/settings", {"target": body})[0], 400, label)
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), before)


class SettingsTogetherTest(WebTestBase):
    base = TargetTest.base

    def test_bad_selection_saves_no_target_and_bad_target_saves_no_selection(self) -> None:
        self.write_discovery()
        self.save_snapshot()
        env_before = self.env_file.read_text(encoding="utf-8")
        status, _ = self.post("/api/settings", {"target": self.base(policyName="Other"),
                                                "selection": {"mode": "subset", "extra_urls": ["a.*.com"]}})
        self.assertEqual(status, 400)
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), env_before)
        status, _ = self.post("/api/settings", {"target": self.base(devices=["BR9"]), "selection": {"mode": "all"}})
        self.assertEqual(status, 400)
        self.assertFalse(self.app.options.selection_file.exists())
        status, data = self.post("/api/settings", {"target": self.base(policyName="Other"), "selection": {"mode": "all"}})
        self.assertEqual(status, 200, data)
        self.assertEqual(parse_env_file(self.env_file)["TRAFFIC_POLICY_NAME"], "Other")
        self.assertTrue(self.app.options.selection_file.exists())

    def test_selection_is_rolled_back_when_env_cannot_be_written(self) -> None:
        self.write_discovery()
        self.save_snapshot()
        with mock.patch.object(web, "write_env_text", side_effect=PermissionError("read-only")):
            status, _ = self.post("/api/settings", {"target": self.base(), "selection": {"mode": "all"}})
        self.assertEqual(status, 502)
        self.assertFalse(self.app.options.selection_file.exists())

    def test_value_that_cannot_go_into_env_saves_nothing(self) -> None:
        self.write_discovery()
        self.save_snapshot()
        save_selection(self.app.options.selection_file, Selection(mode="subset", ip_set_ids=[1]))
        selection_before = self.app.options.selection_file.read_bytes()
        env_before = self.env_file.read_text(encoding="utf-8")
        for name in ("Line1\nLine2", "Tab\tName"):
            status, _ = self.post("/api/settings", {"target": self.base(policyName=name), "selection": {"mode": "all"}})
            self.assertEqual(status, 400, repr(name))
        with mock.patch.object(web, "validate_target", return_value={"TRAFFIC_POLICY_NAME": "a\nb"}):
            status, _ = self.post("/api/settings", {"target": self.base(), "selection": {"mode": "all"}})
        self.assertEqual(status, 400, "a value .env cannot hold is refused before anything is written")
        self.assertEqual(self.app.options.selection_file.read_bytes(), selection_before)
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), env_before)

    def test_save_holds_the_run_lock(self) -> None:
        self.write_discovery()
        self.save_snapshot()
        seen = []
        original = web.write_env_text

        def during_save(path, text):
            try:
                with run_lock(self.app.settings()):
                    seen.append("a run got in during the save")
            except Busy:
                seen.append("busy")
            original(path, text)
        with mock.patch.object(web, "write_env_text", side_effect=during_save):
            status, _ = self.post("/api/settings", {"target": self.base(policyName="Other"), "selection": {"mode": "all"}})
        self.assertEqual((status, seen), (200, ["busy"]))

    def test_save_while_a_run_is_in_progress_is_refused(self) -> None:
        self.write_discovery()
        self.save_snapshot()
        env_before = self.env_file.read_text(encoding="utf-8")
        with run_lock(self.app.settings()):
            status, data = self.post("/api/settings", {"target": self.base(policyName="Other"), "selection": {"mode": "all"}})
        self.assertEqual(status, 409, data)
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), env_before)
        self.assertFalse(self.app.options.selection_file.exists())

    def test_name_check_uses_page_values_and_saves_nothing(self) -> None:
        self.write_discovery()
        self.save_snapshot()
        env_before = self.env_file.read_text(encoding="utf-8")
        with mock.patch.object(web, "check_names", return_value=["ok"]) as checked:
            status, data = self.post("/api/names", {"target": self.base(policyName="Other"),
                                                    "selection": {"mode": "all"}})
        self.assertEqual((status, data["report"]), (200, ["ok"]))
        settings, selection = checked.call_args[0]
        self.assertEqual((settings.traffic_policy_name, selection.mode), ("Other", "all"))
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), env_before)
        self.assertFalse(self.app.options.selection_file.exists())
        with mock.patch.object(web, "check_names") as checked:
            self.assertEqual(self.post("/api/names", {"target": self.base(devices=["BR9"])})[0], 400)
        checked.assert_not_called()


class SelectionApiTest(WebTestBase):
    def test_catalog_shows_env_filter_as_ticks(self) -> None:
        snapshot = self.save_snapshot()
        status, data = self.get("/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(data["snapshot"]["id"], snapshot.id)
        self.assertEqual(data["selection"]["mode"], "subset")
        self.assertEqual(data["selection"]["ip_set_ids"], [1, 2])
        self.assertFalse(data["saved"])

    def test_preview_and_save_use_the_chosen_snapshot(self) -> None:
        old = self.save_snapshot()
        self.save_snapshot(ENDPOINTS_V2, "2026123000")
        selection = {"mode": "subset", "ip_set_ids": [1, 4], "url_set_ids": [3]}
        status, result = self.post("/api/preview", {"selection": selection})
        self.assertEqual(result["prefixes"], ["13.107.6.152/31", "52.120.0.0/14"])
        self.assertEqual(result["skippedUrls"], ["autodiscover.*.onmicrosoft.com"])
        status, result = self.post("/api/preview", {"selection": selection, "snapshot": old.id})
        self.assertEqual(result["prefixes"], ["13.107.6.152/31"])
        self.assertEqual(self.post("/api/settings", {"selection": selection, "snapshot": old.id})[0], 200)
        saved = load_selection_at(self.app.options.selection_file, Selection())
        self.assertEqual((saved.ip_set_ids, saved.known_set_ids), ([1, 4], [1, 2, 3]))

    def test_preview_lists_ipv6_prefixes_when_ipv6_is_on(self) -> None:
        self.save_snapshot()
        status, result = self.post("/api/preview", {"selection": {"mode": "subset", "ip_set_ids": [1], "ipv6": True}})
        self.assertEqual(status, 200)
        self.assertEqual(result["ipv6Prefixes"], ["2603:1006::/40"])
        status, data = self.get("/api/catalog")
        self.assertEqual(next(s for s in data["sets"] if s["id"] == 1)["ipv6"], ["2603:1006::/40"])
        self.assertTrue(data["snapshot"]["includesIpv6"])

    def test_invalid_input_is_400_and_not_saved(self) -> None:
        self.save_snapshot()
        status, _ = self.post("/api/settings", {"selection": {"mode": "subset", "extra_urls": ["a.*.com"]}})
        self.assertEqual(status, 400)
        self.assertFalse(self.app.options.selection_file.exists())
        self.assertEqual(self.post("/api/preview", {"selection": {"mode": "all"}, "snapshot": "live"})[0], 400)
        self.assertEqual(self.post("/api/preview", {"selection": {"mode": "all"}, "snapshot": "../x"})[0], 400)


class SnapshotApiTest(WebTestBase):
    def test_list_diff_and_delete(self) -> None:
        old = self.save_snapshot()
        new = self.save_snapshot(ENDPOINTS_V2, "2026123000")
        status, data = self.get("/api/snapshots")
        self.assertEqual([s["id"] for s in data["snapshots"]], [new.id, old.id])
        status, diff = self.get(f"/api/diff?from={old.id}&to=latest")
        self.assertEqual(status, 200)
        self.assertEqual([(s["id"], s["status"]) for s in diff["sets"]["sets"]], [(4, "added")])
        self.assertEqual(diff["selection"]["prefixes"]["added"], ["52.120.0.0/14"])
        self.assertEqual(self.get("/api/diff?from=applied&to=latest")[0], 409)
        self.assertEqual(self.post("/api/snapshots/delete", {"id": old.id})[0], 200)
        self.assertEqual(len(self.get("/api/snapshots")[1]["snapshots"]), 1)
        self.assertEqual(self.post("/api/snapshots/delete", {"id": "../../.env"})[0], 400)

    def test_diff_to_a_snapshot_without_ipv6_is_marked_not_deployable(self) -> None:
        old = self.save_snapshot()
        meta_path = self.app.snapshots.dir / f"{old.id}.meta.json"
        meta = json.loads(meta_path.read_text())
        del meta["includesIpv6"]
        meta_path.write_text(json.dumps(meta))
        new = self.save_snapshot(ENDPOINTS_V2, "2026123000")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "state.json").write_text(json.dumps(
            {"prefixes": ["13.107.6.152/31"], "ipv6_prefixes": ["2603:1006::/40"], "urls": []}))
        save_selection(self.app.options.selection_file, Selection(mode="all", ipv6=True))
        status, diff = self.get(f"/api/diff?from=applied&to={old.id}")
        self.assertEqual(status, 200)
        self.assertFalse(diff["deployable"])
        self.assertTrue(diff["warnings"])
        status, diff = self.get(f"/api/diff?from={old.id}&to={new.id}")
        self.assertTrue(diff["deployable"])
        self.assertEqual(len(diff["warnings"]), 1, "the older side has no IPv6, so its IPv6 additions are not real")
        save_selection(self.app.options.selection_file, Selection(mode="all"))
        status, diff = self.get(f"/api/diff?from=applied&to={old.id}")
        self.assertEqual((diff["deployable"], diff["warnings"]), (True, []))

    def test_diff_against_what_was_applied(self) -> None:
        self.save_snapshot(ENDPOINTS_V2, "2026123000")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "state.json").write_text(json.dumps(
            {"prefixes": ["13.107.6.152/31", "40.96.0.0/13"], "urls": [], "ms365_version": "2026113000"}))
        status, diff = self.get("/api/diff?from=applied&to=latest")
        self.assertEqual(status, 200)
        self.assertIsNone(diff["sets"])
        self.assertEqual(diff["selection"]["prefixes"], {"added": ["52.120.0.0/14"], "removed": []})


class RunAndScheduleTest(WebTestBase):
    def wait_for_job(self) -> dict:
        for _ in range(100):
            job = self.get("/api/job")[1]
            if not job["running"]:
                return job
            time.sleep(0.05)
        self.fail("job did not finish")

    def test_run_job_is_single_and_reports_result(self) -> None:
        self.save_snapshot()
        gate = threading.Event()
        seen = {}

        def fake_execute(settings, dry_run=False, force=False, trigger="cli", source="live", reload=None):
            seen.update(dry_run=dry_run, trigger=trigger, source=source)
            web.log.info("working dry_run=%s", dry_run)
            gate.wait(5)
            return SyncResult(changes=["update x"])

        with mock.patch.object(web, "execute_sync", fake_execute):
            self.assertEqual(self.post("/api/run", {"kind": "dry_run", "source": "latest"})[0], 200)
            self.assertEqual(self.post("/api/run", {"kind": "apply", "source": "latest"})[0], 409)
            gate.set()
            job = self.wait_for_job()
        self.assertEqual((job["ok"], job["changes"]), (True, ["update x"]))
        self.assertEqual(seen, {"dry_run": True, "trigger": "web", "source": "latest"})
        self.assertTrue(any("dry_run=True" in line for line in job["lines"]))

    def test_run_input_is_validated(self) -> None:
        self.assertEqual(self.post("/api/run", {"kind": "rm -rf"})[0], 400)
        self.assertEqual(self.post("/api/run", {"kind": "apply", "source": "../../x"})[0], 400)
        self.assertEqual(self.post("/api/run", {"kind": "apply", "source": "latest"})[0], 400, "no snapshot yet")

    def test_history_lists_runs_and_serves_logs(self) -> None:
        history = web.History(self.state_dir)
        with history.record("cli", "fetch"):
            web.log.warning("fetched something")
        status, data = self.get("/api/history")
        run_id = data["runs"][0]["id"]
        status, log_data = self.get(f"/api/history/log?id={run_id}")
        self.assertIn("fetched something", log_data["text"])
        self.assertEqual(self.get("/api/history/log?id=../state")[0], 400)

    def test_schedule_register_and_remove(self) -> None:
        status, data = self.get("/api/schedule")
        self.assertEqual((status, data["status"]["installed"]), (200, False))
        self.assertEqual(self.post("/api/schedule", {"intervalHours": 5, "minute": 0})[0], 400)
        self.assertEqual(self.post("/api/schedule", {"intervalHours": 6, "minute": 7, "action": "rm"})[0], 400)
        status, data = self.post("/api/schedule", {"intervalHours": 6, "minute": 7, "action": "fetch-only"})
        self.assertEqual(status, 200, data)
        self.assertEqual((data["status"]["intervalHours"], data["status"]["action"]), (6, "fetch-only"))
        self.assertEqual(self.get("/api/status")[1]["schedule"]["intervalHours"], 6)
        status, data = self.post("/api/schedule/remove", {})
        self.assertEqual((status, data["status"]["installed"]), (200, False))


if __name__ == "__main__":
    unittest.main()
