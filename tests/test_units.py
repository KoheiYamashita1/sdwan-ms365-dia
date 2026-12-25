import base64
import io
import json
import logging
import plistlib
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from ms365_dia.config import (
    ConfigError,
    load_connection,
    load_settings,
    parse_api_token,
    parse_env_file,
    write_env_file,
)
from ms365_dia.history import History
from ms365_dia.ms365 import Ms365Client, parse_endpoint_sets
from ms365_dia.policy import (
    data_ipv6_prefix_payload,
    data_prefix_payload,
    ipv6_prefixes_from_payload,
    is_own_sequence,
    merge_into_existing,
    ms365_sequences,
    payload_matches,
    traffic_policy_payload,
)
from ms365_dia import runner, vmanage
from ms365_dia.schedule import Job, LaunchdScheduler, ScheduleError, cron_line
from ms365_dia.snapshots import SnapshotError, SnapshotStore, diff_endpoint_sets, diff_lists

REQUIRED = {
    "VMANAGE_URL": "https://manager.example.com",
    "VMANAGE_USERNAME": "user",
    "VMANAGE_PASSWORD": "not-a-real-password",
    "POLICY_GROUP_NAME": "PG",
    "TARGET_DEVICES": "BR1, BR2",
    "SERVICE_VPNS": "Corporate_Users",
}


class ConfigTest(unittest.TestCase):
    def test_env_file_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('# c\nexport A=1\nB="x y"\nC=z # comment\nD=\n', encoding="utf-8")
            self.assertEqual(parse_env_file(path), {"A": "1", "B": "x y", "C": "z", "D": ""})

    def test_defaults(self) -> None:
        s = load_settings(REQUIRED)
        self.assertEqual(s.target_devices, ["BR1", "BR2"])
        self.assertFalse(s.connection.verify_ssl)
        self.assertEqual(s.ms365_categories, ["Optimize", "Allow"])
        self.assertTrue(s.restrict_to_target_sites)
        self.assertFalse(s.include_ipv6)
        self.assertEqual(s.ipv6_prefix_list_name, "MS365_DIA_IPV6")
        self.assertNotIn("not-a-real-password", repr(s))

    def test_missing_and_invalid(self) -> None:
        with self.assertRaisesRegex(ConfigError, "VMANAGE_URL"):
            load_settings({k: v for k, v in REQUIRED.items() if k != "VMANAGE_URL"})
        with self.assertRaises(ConfigError):
            load_settings(dict(REQUIRED, VMANAGE_URL="http://manager.example.com"))
        with self.assertRaises(ConfigError):
            load_settings(dict(REQUIRED, MS365_CATEGORIES="Optimize,Bogus"))
        with self.assertRaises(ConfigError):
            load_settings(dict(REQUIRED, PREFIX_LIST_NAME="has space"))
        with self.assertRaises(ConfigError):
            load_settings(dict(REQUIRED, TRAFFIC_POLICY_MODE="bogus"))
        with self.assertRaisesRegex(ConfigError, "IPV6_PREFIX_LIST_NAME"):
            load_settings(dict(REQUIRED, IPV6_PREFIX_LIST_NAME="MS365_DIA_IPV4"))
        with self.assertRaisesRegex(ConfigError, "INCLUDE_IPV6"):
            load_settings(dict(REQUIRED, INCLUDE_IPV6="maybe"))

    def test_existing_mode_needs_no_vpns_and_keeps_any_policy_name(self) -> None:
        env = {k: v for k, v in REQUIRED.items() if k != "SERVICE_VPNS"}
        with self.assertRaisesRegex(ConfigError, "SERVICE_VPNS"):
            load_settings(env)
        s = load_settings(dict(env, TRAFFIC_POLICY_MODE="existing", TRAFFIC_POLICY_NAME="Corp policy & more"))
        self.assertEqual(s.traffic_policy_mode, "existing")
        self.assertEqual(s.traffic_policy_name, "Corp policy & more")

    def test_write_env_file_keeps_comments_and_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# connection\nVMANAGE_URL=https://old.example.com\nOTHER=1\n", encoding="utf-8")
            write_env_file(path, {"VMANAGE_URL": "https://new.example.com", "VMANAGE_PASSWORD": "p a#s's\"x"})
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# connection\nVMANAGE_URL=https://new.example.com\nOTHER=1\n"))
            self.assertEqual(parse_env_file(path)["VMANAGE_PASSWORD"], "p a#s's\"x")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with self.assertRaises(ConfigError):
                write_env_file(path, {"A": "two\nlines"})


def make_token(**claims) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    body = {"sub": "user@example.com", "tenant": "example-org - 123456", "exp": 4102444800, **claims}
    return f"{part({'alg': 'RS256'})}.{part({k: v for k, v in body.items() if v is not None})}.c2ln"


class CloudConfigTest(unittest.TestCase):
    def test_default_is_dedicated_and_ignores_the_token(self) -> None:
        connection = load_connection(dict(REQUIRED, VMANAGE_API_TOKEN="broken"))
        self.assertIsNone(connection.api_token)
        self.assertEqual(connection.manager_id, REQUIRED["VMANAGE_URL"])
        with self.assertRaisesRegex(ConfigError, "VMANAGE_LOGIN_MODE"):
            load_connection(dict(REQUIRED, VMANAGE_LOGIN_MODE="saas"))

    def test_cloud_needs_only_a_token_and_never_shows_it(self) -> None:
        token = make_token()
        env = {k: v for k, v in REQUIRED.items() if not k.startswith("VMANAGE_")}
        with self.assertRaisesRegex(ConfigError, "VMANAGE_API_TOKEN"):
            load_settings(dict(env, VMANAGE_LOGIN_MODE="cloud"))
        settings = load_settings(dict(env, VMANAGE_LOGIN_MODE="cloud", VMANAGE_API_TOKEN=token))
        self.assertEqual(settings.connection.manager_id, "cloud:example-org - 123456")
        self.assertNotIn(token, repr(settings))
        self.assertIsInstance(runner.make_client(settings.connection, 5), vmanage.CloudVManageClient)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "api_token.txt"
            path.write_text(token + "\n", encoding="utf-8")
            connection = load_connection({"VMANAGE_LOGIN_MODE": "cloud", "VMANAGE_API_TOKEN_FILE": str(path)})
        self.assertEqual(connection.api_token.value, token)

    def test_token_parsing(self) -> None:
        token = make_token()
        self.assertEqual(parse_api_token(json.dumps({"token": token, "aud": "vmanage"})).value, token)
        for text, message in {"abc": "JWT", "{broken": "JSON", make_token(tenant=None): "tenant",
                              make_token(exp=1): "expired", "a.!.c": "JWT"}.items():
            with self.assertRaisesRegex(ConfigError, message):
                parse_api_token(text)


class FakeGateway:
    """Stands in for the urllib opener; answers are taken in order, the last one repeats."""

    def __init__(self, answers: dict[str, list]) -> None:
        self.answers = answers
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        queue = self.answers[request.selector]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, int):
            body = json.dumps({"error": "x", "echo": TOKEN}).encode()
            raise HTTPError(request.full_url, answer, "error", {}, io.BytesIO(body))
        return io.BytesIO(answer.encode())

    def paths(self) -> list[str]:
        return [r.selector for r in self.requests]


TOKEN = make_token()
INFO, XSRF = "/ssp/api/v6/apigw/info/", "/dataservice/client/token"
GATEWAY = json.dumps({"gateway_url": "gw.example.com"})


class DedicatedClientTest(unittest.TestCase):
    def test_login_and_calls_are_unchanged_by_the_cloud_mode(self) -> None:
        client = runner.make_client(load_connection(REQUIRED), 5)
        self.assertIs(type(client), vmanage.VManageClient)
        client._opener = gateway = FakeGateway({"/j_security_check": [""], XSRF: ["xsrf"], "/dataservice/x": ["{}"],
                                                "/logout?nocache=1": [""]})
        client.login()
        client.get("/dataservice/x")
        client.logout()
        self.assertEqual(gateway.paths(), ["/j_security_check", XSRF, "/dataservice/x", "/logout?nocache=1"])
        self.assertEqual({r.host for r in gateway.requests}, {"manager.example.com"})
        self.assertEqual(gateway.requests[0].data, b"j_username=user&j_password=not-a-real-password")
        self.assertEqual(gateway.requests[2].get_header("X-xsrf-token"), "xsrf")
        self.assertIsNone(gateway.requests[2].get_header("Authorization"))


class CloudClientTest(unittest.TestCase):
    def client(self, stamp: Path | None = None, **answers):
        self.slept: list[float] = []
        client = vmanage.CloudVManageClient(TOKEN, "example-org - 123456", login_stamp=stamp,
                                            sleep=self.slept.append, clock=lambda: 0.0)
        client._opener = FakeGateway({INFO: [GATEWAY], XSRF: ["xsrf"], **answers})
        return client, client._opener

    def long_waits(self) -> list[float]:
        return [s for s in self.slept if s > vmanage.CLOUD_MIN_INTERVAL]

    def test_login_finds_the_gateway_and_authenticates_calls(self) -> None:
        client, gateway = self.client(**{"/dataservice/x": ["{}"]})
        client.login()
        client.get("/dataservice/x")
        client.logout()
        self.assertEqual(gateway.paths(), [INFO, XSRF, "/dataservice/x"], "logout must not end the token")
        first, _, call = gateway.requests
        self.assertEqual((first.host, first.get_header("Authorization")), ("ssp.sdwan.cisco.com", None))
        self.assertEqual(json.loads(first.data),
                         {"org": "example-org - 123456", "apikey": TOKEN, "is_redirect": False})
        self.assertEqual((call.host, call.get_header("Authorization"), call.get_header("X-xsrf-token")),
                         ("gw.example.com", f"Bearer {TOKEN}", "xsrf"))

    def test_login_is_retried_with_growing_pauses(self) -> None:
        client, gateway = self.client(**{XSRF: [401, "<html>login</html>", "xsrf"]})
        client.login()
        self.assertEqual(self.long_waits(), [5.0, 10.0])
        self.assertEqual(gateway.paths(), [INFO, XSRF] * 3)
        client, _ = self.client(**{XSRF: [503]})
        with self.assertRaises(vmanage.VManageError) as caught:
            client.login()
        self.assertEqual(self.long_waits(), [5.0, 10.0, 20.0])
        self.assertNotIn(TOKEN, caught.exception.body)

    def test_a_refused_token_is_not_retried_or_repeated_in_the_error(self) -> None:
        client, gateway = self.client(**{INFO: [400]})
        with self.assertRaisesRegex(vmanage.VManageError, "refused the API token") as caught:
            client.login()
        self.assertEqual((gateway.paths(), self.long_waits()), ([INFO], []))
        self.assertNotIn(TOKEN, str(caught.exception) + caught.exception.body)

    def test_a_strange_gateway_never_gets_the_token(self) -> None:
        for host in ("evil.example.com/x", "user@evil.example.com", "", None):
            client, gateway = self.client(**{INFO: [json.dumps({"gateway_url": host})]})
            with self.assertRaises(vmanage.VManageError):
                client.login()
            self.assertEqual(set(gateway.paths()), {INFO})

    def test_refused_authentication_logs_in_again_once(self) -> None:
        client, gateway = self.client(**{"/dataservice/x": [401, "{}"]})
        client.login()
        client.post("/dataservice/x", {})
        self.assertEqual(gateway.paths(), [INFO, XSRF, "/dataservice/x"] * 2)
        client, gateway = self.client(**{"/dataservice/x": [401]})
        client.login()
        with self.assertRaises(vmanage.VManageError):
            client.get("/dataservice/x")
        self.assertEqual(gateway.paths().count("/dataservice/x"), 2)

    def test_writes_are_repeated_after_a_rate_limit_but_not_after_a_gateway_error(self) -> None:
        client, gateway = self.client(**{"/dataservice/x": [429, "{}"]})
        client.post("/dataservice/x", {})
        self.assertEqual((len(gateway.requests), self.long_waits()), (2, [2.0]))
        client, gateway = self.client(**{"/dataservice/x": [503, "{}"]})
        client.get("/dataservice/x")
        self.assertEqual(len(gateway.requests), 2)
        client, gateway = self.client(**{"/dataservice/x": [503, "{}"]})
        with self.assertRaises(vmanage.VManageError):
            client.post("/dataservice/x", {})
        self.assertEqual(len(gateway.requests), 1)

    def test_logins_are_spaced_through_the_shared_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stamp = Path(tmp) / "state" / "cloud_login.stamp"
            client, _ = self.client(stamp)
            client.login()
            self.assertEqual(self.long_waits(), [], "nothing to wait for the first time")
            client, _ = self.client(stamp)
            client.login()
            self.assertEqual(len(self.long_waits()), 1)
            self.assertAlmostEqual(self.long_waits()[0], vmanage.CLOUD_LOGIN_INTERVAL, delta=1)
            stamp.write_text(str(time.time() - 60))
            client, _ = self.client(stamp)
            client.login()
            self.assertEqual(self.long_waits(), [])

    def test_redirects_are_not_followed(self) -> None:
        self.assertIsNone(vmanage._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example.com"))


class ExecuteSyncTest(unittest.TestCase):
    def test_settings_are_read_again_once_the_lock_is_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(REQUIRED, STATE_FILE=str(Path(tmp) / "state.json"), SELECTION_FILE=str(Path(tmp) / "sel.json"))
            old, new = load_settings(env), load_settings(dict(env, TRAFFIC_POLICY_NAME="Other"))
            with mock.patch.object(runner, "manager_session"), mock.patch.object(runner, "source_factory"), \
                    mock.patch.object(runner, "run_sync", return_value=runner.SyncResult()) as run_sync:
                runner.execute_sync(old, dry_run=True, reload=lambda: new)
            self.assertEqual(run_sync.call_args[0][0].traffic_policy_name, "Other")

    def test_names_cannot_contain_line_breaks_or_spaces(self) -> None:
        for name in ("MS365\nDIA", "MS365 DIA", "MS365\tDIA"):
            with self.assertRaises(ConfigError, msg=repr(name)):
                load_settings(dict(REQUIRED, TRAFFIC_POLICY_NAME=name))


class Ms365Test(unittest.TestCase):
    def test_client_urls(self) -> None:
        seen = []

        def fetch(url):
            seen.append(url)
            return {"latest": "2026113000"} if "/version/" in url else []

        client = Ms365Client("Worldwide", "cid", fetch=fetch)
        self.assertEqual(client.latest_version(), "2026113000")
        client.endpoints(["Exchange"], "contoso")
        self.assertTrue(seen[0].startswith("https://endpoints.office.com/version/Worldwide?clientrequestid=cid"))
        self.assertNotIn("NoIPv6", seen[1], "IPv6 prefixes are fetched too; the selection decides whether to use them")
        self.assertIn("ServiceAreas=Exchange", seen[1])
        self.assertIn("TenantName=contoso", seen[1])


class PolicyTest(unittest.TestCase):
    def test_match_ignores_server_added_fields_and_order(self) -> None:
        desired = traffic_policy_payload("MS365_DIA", ["B", "A"], "p" * 8, None, ["s2", "s1"], True, [])
        existing = {"name": "MS365_DIA", "data": dict(desired["data"], extra={"optionType": "default"})}
        existing["data"]["target"] = {"direction": desired["data"]["target"]["direction"],
                                      "vpn": {"optionType": "global", "value": ["A", "B"]}}
        self.assertTrue(payload_matches(existing, desired))
        changed = traffic_policy_payload("MS365_DIA", ["A", "B"], "p" * 8, None, ["s1"], True, [])
        self.assertFalse(payload_matches(existing, changed))

    def test_prefix_payload(self) -> None:
        payload = data_prefix_payload("L", ["10.1.0.0/16"])
        entry = payload["data"]["entries"][0]
        self.assertEqual(entry["ipv4Address"]["value"], "10.1.0.0")
        self.assertEqual(entry["ipv4PrefixLength"]["value"], 16)
        with self.assertRaises(ValueError):
            data_prefix_payload("L", [])

    def test_ipv6_prefix_payload_round_trips(self) -> None:
        payload = data_ipv6_prefix_payload("L6", ["2603:1006::/40", "2620:1ec:4::152/128"])
        entry = payload["data"]["entries"][0]
        self.assertEqual((entry["ipv6Address"]["value"], entry["ipv6PrefixLength"]["value"]), ("2603:1006::", 40))
        self.assertEqual(ipv6_prefixes_from_payload(payload), ["2603:1006::/40", "2620:1ec:4::152/128"])
        with self.assertRaises(ValueError):
            data_ipv6_prefix_payload("L6", ["10.0.0.0/8"])

    def test_ipv6_rule_is_ours_only_when_it_matches_a_managed_list(self) -> None:
        ours = ms365_sequences(None, None, [], True, [], "6" * 8)[0]
        self.assertTrue(is_own_sequence(ours, {"6" * 8}))
        self.assertFalse(is_own_sequence(ours))
        self.assertFalse(is_own_sequence(ours, {"7" * 8}))
        self.assertTrue(is_own_sequence(ms365_sequences("p" * 8, None, [], True, [])[0]))
        existing = {"name": "P", "data": {"target": {"direction": {"optionType": "global", "value": "service"}},
                                          "sequences": [ours]}}
        with self.assertRaisesRegex(ValueError, "ms365-dia-ipv6"):
            merge_into_existing(existing, [ours])
        self.assertEqual(len(merge_into_existing(existing, [ours], {"6" * 8})["data"]["sequences"]), 1)

    def test_ipv6_sequence_is_added_after_the_others(self) -> None:
        sequences = ms365_sequences("p" * 8, "a" * 8, [], True, [], "6" * 8)
        self.assertEqual([(q["sequenceId"]["value"], q["sequenceName"]["value"], q["sequenceIpType"]["value"])
                          for q in sequences],
                         [(1, "ms365-dia", "ipv4"), (11, "ms365-dia-urls", "all"), (21, "ms365-dia-ipv6", "ipv6")])
        self.assertEqual(sequences[2]["match"]["entries"][0]["destinationDataIpv6PrefixList"]["refId"]["value"], "6" * 8)
        self.assertEqual(ms365_sequences("p" * 8, None, [], True, []), ms365_sequences("p" * 8, None, [], True, [], None))

    def test_merge_puts_own_rules_first_and_replaces_old_copies(self) -> None:
        def seq(i, name):
            return {"sequenceId": {"optionType": "global", "value": i},
                    "sequenceName": {"optionType": "global", "value": name}}
        existing = {"name": "P", "data": {"target": {"direction": {"optionType": "global", "value": "all"}},
                                          "sequences": [seq(1, "ms365-dia"), seq(11, "voice"), seq(21, "ms365-dia-urls")]}}
        own = ms365_sequences("p" * 8, None, [], True, [])
        merged = merge_into_existing(existing, own)
        self.assertEqual([(q["sequenceId"]["value"], q["sequenceName"]["value"]) for q in merged["data"]["sequences"]],
                         [(1, "ms365-dia"), (11, "voice")])
        self.assertEqual(existing["data"]["sequences"][1]["sequenceId"]["value"], 11, "input must not be modified")
        existing["data"]["target"]["direction"]["value"] = "tunnel"
        with self.assertRaises(ValueError):
            merge_into_existing(existing, own)


V1 = [
    {"id": 1, "serviceArea": "Exchange", "serviceAreaDisplayName": "Exchange Online", "category": "Optimize",
     "ips": ["13.107.6.152/31"], "urls": ["outlook.office.com"]},
    {"id": 2, "serviceArea": "SharePoint", "serviceAreaDisplayName": "SharePoint Online", "category": "Allow",
     "ips": ["40.96.0.0/13"], "urls": ["*.sharepoint.com"]},
]
V2 = [
    {"id": 1, "serviceArea": "Exchange", "serviceAreaDisplayName": "Exchange Online", "category": "Allow",
     "ips": ["13.107.6.152/31", "52.96.0.0/14"], "urls": ["outlook.office.com"]},
    {"id": 3, "serviceArea": "Common", "serviceAreaDisplayName": "Microsoft 365 Common", "category": "Default",
     "ips": [], "urls": ["*.office.net"]},
]


class SnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SnapshotStore(Path(tmp.name) / "snapshots")

    def test_identical_data_is_not_saved_twice(self) -> None:
        first, created = self.store.save("Worldwide", "", "2026113000", V1)
        self.assertTrue(created)
        self.assertEqual((first.meta["sets"], first.meta["ipv4"], first.meta["urls"]), (2, 2, 2))
        self.assertEqual((first.meta["ipv6"], first.meta["includesIpv6"]), (0, True))
        again, created = self.store.save("Worldwide", "", "2026123000", V1)
        self.assertFalse(created)
        self.assertEqual(again.id, first.id)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(self.store.list()[0]["version"], "2026123000")

    def test_changed_data_is_a_new_snapshot_and_resolve_picks_by_instance(self) -> None:
        old, _ = self.store.save("Worldwide", "", "2026113000", V1)
        new, created = self.store.save("Worldwide", "", "2026123000", V2)
        self.assertTrue(created)
        self.assertEqual([m["id"] for m in self.store.list()], [new.id, old.id])
        self.assertEqual(self.store.resolve("latest", "Worldwide").id, new.id)
        self.assertEqual(self.store.resolve(old.id, "Worldwide").records, V1)
        with self.assertRaises(SnapshotError):
            self.store.resolve("latest", "China")
        with self.assertRaises(SnapshotError):
            self.store.resolve(old.id, "China")

    def test_ids_are_validated(self) -> None:
        for bad in ("../../etc/passwd", "latest", "20261218T000000Z-a/b", ""):
            with self.assertRaises(SnapshotError):
                self.store.load(bad)
        with self.assertRaises(SnapshotError):
            self.store.load("20261218T000000Z-missing")

    def test_delete(self) -> None:
        snap, _ = self.store.save("Worldwide", "", "1", V1)
        self.store.delete(snap.id)
        self.assertEqual(self.store.list(), [])

    def test_diff(self) -> None:
        diff = diff_endpoint_sets(parse_endpoint_sets(V1), parse_endpoint_sets(V2))
        by_id = {s["id"]: s for s in diff["sets"]}
        self.assertEqual({k: v["status"] for k, v in by_id.items()}, {1: "changed", 2: "removed", 3: "added"})
        self.assertEqual(by_id[1]["ips"], {"added": ["52.96.0.0/14"], "removed": []})
        self.assertEqual(by_id[1]["fields"]["category"], {"from": "Optimize", "to": "Allow"})
        self.assertEqual(diff["ipv4"]["removed"], ["40.96.0.0/13"])
        self.assertEqual(diff["urls"], {"added": ["*.office.net"], "removed": ["*.sharepoint.com"]})
        self.assertEqual(diff_lists(["a"], ["a", "b"], ["x"], []),
                         {"prefixes": {"added": ["b"], "removed": []}, "urls": {"added": [], "removed": ["x"]},
                          "ipv6Prefixes": {"added": [], "removed": []}})


class HistoryTest(unittest.TestCase):
    def test_runs_are_recorded_with_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = History(Path(tmp))
            with history.record("cli", "apply") as run:
                run.changes = ["update x"]
                logging.getLogger("ms365_dia").warning("hello from the run")
            with self.assertRaises(RuntimeError):
                with history.record("schedule", "fetch"):
                    raise RuntimeError("boom")
            runs = history.list()
            self.assertEqual([(r["trigger"], r["ok"]) for r in runs], [("schedule", False), ("cli", True)])
            self.assertEqual(runs[0]["error"], "boom")
            self.assertIn("hello from the run", history.log_text(runs[1]["id"]))
            with self.assertRaises(ValueError):
                history.log_text("../history")


class FakeLaunchctl:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.loaded = False

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(args)
        verb = args[1]
        if verb == "bootstrap":
            self.loaded = True
        elif verb == "bootout":
            self.loaded = False
        elif verb == "print" and self.loaded:
            return subprocess.CompletedProcess(args, 0, "state = not running\nruns = 3\nlast exit code = 0\n", "")
        elif verb == "print":
            return subprocess.CompletedProcess(args, 113, "", "not found")
        return subprocess.CompletedProcess(args, 0, "", "")


class ScheduleTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.launchctl = FakeLaunchctl()
        self.scheduler = LaunchdScheduler(self.launchctl, self.root / "agents", uid=501)
        self.job = Job(self.root / "project", self.root / "project" / ".env", "sync-latest", "/usr/bin/python3")

    def test_install_status_remove(self) -> None:
        self.assertFalse(self.scheduler.status()["installed"])
        self.scheduler.install(self.job, 6, 7)
        plist = plistlib.loads(self.scheduler.path.read_bytes())
        self.assertEqual(plist["StartCalendarInterval"], [{"Hour": h, "Minute": 7} for h in (0, 6, 12, 18)])
        self.assertEqual(plist["ProgramArguments"][-4:], ["--trigger", "schedule", "--source", "latest"])
        status = self.scheduler.status()
        self.assertEqual((status["installed"], status["loaded"], status["intervalHours"], status["minute"]),
                         (True, True, 6, 7))
        self.assertEqual((status["action"], status["runs"], status["lastExitCode"]), ("sync-latest", "3", "0"))
        self.assertIn(["launchctl", "bootstrap", "gui/501", str(self.scheduler.path)], self.launchctl.calls)
        self.scheduler.remove()
        self.assertEqual(self.scheduler.status()["installed"], False)

    def test_hourly_and_invalid(self) -> None:
        self.scheduler.install(self.job, 1, 0)
        self.assertEqual(self.scheduler.status()["intervalHours"], 1)
        for interval, minute in ((5, 0), (6, 60), (0, 0)):
            with self.assertRaises(ScheduleError):
                self.scheduler.install(self.job, interval, minute)

    def test_cron_line_quotes_paths(self) -> None:
        job = Job(Path("/my project"), Path("/my project/.env"), "fetch-only", "/usr/bin/python3")
        self.assertEqual(cron_line(job, 4, 5),
                         "5 */4 * * * cd '/my project' && /usr/bin/python3 -m ms365_dia --env-file '/my project/.env' "
                         "--trigger schedule --fetch-only >> logs/schedule.log 2>&1")


if __name__ == "__main__":
    unittest.main()
