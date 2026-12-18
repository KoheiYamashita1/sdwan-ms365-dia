import tempfile
import unittest
from pathlib import Path

from ms365_dia.config import ConfigError, load_settings, parse_env_file
from ms365_dia.ms365 import Ms365Client, select_ipv4_prefixes
from ms365_dia.policy import data_prefix_payload, payload_matches, traffic_policy_payload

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
        self.assertFalse(s.vmanage_verify_ssl)
        self.assertEqual(s.ms365_categories, ["Optimize", "Allow"])
        self.assertTrue(s.restrict_to_target_sites)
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


class Ms365Test(unittest.TestCase):
    def test_select_filters_category_and_ipv6_and_collapses(self) -> None:
        records = [
            {"category": "Optimize", "ips": ["10.0.0.0/25", "10.0.0.128/25", "2603::/40"]},
            {"category": "Default", "ips": ["192.0.2.0/24"]},
        ]
        self.assertEqual(select_ipv4_prefixes(records, ["Optimize", "Allow"], ["198.51.100.1"]),
                         ["10.0.0.0/24", "198.51.100.1/32"])

    def test_client_urls(self) -> None:
        seen = []

        def fetch(url):
            seen.append(url)
            return {"latest": "2026113000"} if "/version/" in url else []

        client = Ms365Client("Worldwide", "cid", fetch=fetch)
        self.assertEqual(client.latest_version(), "2026113000")
        client.endpoints(["Exchange"], "contoso")
        self.assertTrue(seen[0].startswith("https://endpoints.office.com/version/Worldwide?clientrequestid=cid"))
        self.assertIn("NoIPv6=true", seen[1])
        self.assertIn("ServiceAreas=Exchange", seen[1])
        self.assertIn("TenantName=contoso", seen[1])


class PolicyTest(unittest.TestCase):
    def test_match_ignores_server_added_fields_and_order(self) -> None:
        desired = traffic_policy_payload("MS365_DIA", ["B", "A"], "p" * 8, ["s2", "s1"], True, [])
        existing = {"name": "MS365_DIA", "data": dict(desired["data"], extra={"optionType": "default"})}
        existing["data"]["target"] = {"direction": desired["data"]["target"]["direction"],
                                      "vpn": {"optionType": "global", "value": ["A", "B"]}}
        self.assertTrue(payload_matches(existing, desired))
        changed = traffic_policy_payload("MS365_DIA", ["A", "B"], "p" * 8, ["s1"], True, [])
        self.assertFalse(payload_matches(existing, changed))

    def test_prefix_payload(self) -> None:
        payload = data_prefix_payload("L", ["10.1.0.0/16"])
        entry = payload["data"]["entries"][0]
        self.assertEqual(entry["ipv4Address"]["value"], "10.1.0.0")
        self.assertEqual(entry["ipv4PrefixLength"]["value"], 16)
        with self.assertRaises(ValueError):
            data_prefix_payload("L", [])


if __name__ == "__main__":
    unittest.main()
