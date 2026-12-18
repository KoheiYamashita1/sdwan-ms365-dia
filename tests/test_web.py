import http.client
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from ms365_dia import web
from ms365_dia.config import ConfigError, load_settings
from ms365_dia.ms365 import parse_endpoint_sets
from ms365_dia.selection import Selection, SelectionError, apply_selection, load_selection, url_is_supported
from tests.test_sync import ENDPOINTS_V1, ENV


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

    def test_signature_ignores_known_ids(self) -> None:
        a = Selection(mode="subset", ip_set_ids=[1], known_set_ids=[1])
        b = Selection(mode="subset", ip_set_ids=[1], known_set_ids=[1, 2])
        self.assertEqual(a.signature(), b.signature())

    def test_web_host_must_be_loopback(self) -> None:
        with self.assertRaises(ConfigError):
            load_settings(dict(ENV, WEB_HOST="0.0.0.0"))


class WebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = load_settings(dict(
            ENV, STATE_FILE=str(Path(self.tmp.name) / "state.json"),
            SELECTION_FILE=str(Path(self.tmp.name) / "selection.json")))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), type("H", (web.Handler,), {}))
        self.port = self.server.server_address[1]
        self.app = web.AppState(self.settings, self.port)
        self.app._catalog = (time.monotonic(), "2026113000", parse_endpoint_sets(ENDPOINTS_V1))
        self.server.RequestHandlerClass.app = self.app
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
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

    def post(self, path: str, body: object, **headers):
        return self.call("POST", path, body, dict({"X-CSRF-Token": self.app.token}, **headers))

    def test_index_embeds_token_and_sets_security_headers(self) -> None:
        response, body = self.call("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn(self.app.token.encode(), body)
        self.assertNotIn(b"__CSRF_TOKEN__", body)
        self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")

    def test_foreign_host_header_is_rejected(self) -> None:
        response, _ = self.call("GET", "/api/state", headers={"Host": "evil.example.com"})
        self.assertEqual(response.status, 403)

    def test_post_needs_token_and_matching_origin(self) -> None:
        response, _ = self.call("POST", "/api/preview", {"selection": {"mode": "all"}})
        self.assertEqual(response.status, 403)
        response, _ = self.post("/api/preview", {"selection": {"mode": "all"}}, Origin="http://evil.example.com")
        self.assertEqual(response.status, 403)
        response, _ = self.post("/api/preview", {"selection": {"mode": "all"}},
                                Origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(response.status, 200)

    def test_preview_and_save_selection(self) -> None:
        selection = {"mode": "subset", "ip_set_ids": [1], "url_set_ids": [3]}
        response, body = self.post("/api/preview", {"selection": selection})
        result = json.loads(body)
        self.assertEqual(result["prefixes"], ["13.107.6.152/31"])
        self.assertEqual(result["skippedUrls"], ["autodiscover.*.onmicrosoft.com"])
        response, _ = self.post("/api/selection", {"selection": selection})
        self.assertEqual(response.status, 200)
        saved = load_selection(self.settings)
        self.assertEqual(saved.ip_set_ids, [1])
        self.assertEqual(saved.known_set_ids, [1, 2, 3])

    def test_invalid_selection_is_400_and_not_saved(self) -> None:
        response, _ = self.post("/api/selection", {"selection": {"mode": "subset", "extra_urls": ["a.*.com"]}})
        self.assertEqual(response.status, 400)
        self.assertFalse(self.settings.selection_file.exists())

    def test_oversized_body_is_rejected_without_reading_it(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/preview")
        for key, value in {"Content-Type": "application/json", "Content-Length": str(10**7),
                           "X-CSRF-Token": self.app.token}.items():
            conn.putheader(key, value)
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_catalog_shows_env_filter_as_ticks(self) -> None:
        response, body = self.call("GET", "/api/catalog")
        data = json.loads(body)
        self.assertEqual(data["selection"]["mode"], "subset")
        self.assertEqual(data["selection"]["ip_set_ids"], [1, 2])
        self.assertFalse(data["saved"])

    def test_run_job_is_single_and_reports_result(self) -> None:
        gate = threading.Event()

        def fake_execute(settings, dry_run=False, force=False):
            web.log.info("working dry_run=%s", dry_run)
            gate.wait(5)

        with mock.patch.object(web, "execute_sync", fake_execute):
            response, _ = self.post("/api/run", {"kind": "dry_run"})
            self.assertEqual(response.status, 200)
            response, _ = self.post("/api/run", {"kind": "apply"})
            self.assertEqual(response.status, 409)
            gate.set()
            for _ in range(50):
                job = json.loads(self.call("GET", "/api/job")[1])
                if not job["running"]:
                    break
                time.sleep(0.05)
        self.assertTrue(job["ok"])
        self.assertTrue(any("dry_run=True" in line for line in job["lines"]))

    def test_unknown_run_kind_is_rejected(self) -> None:
        response, _ = self.post("/api/run", {"kind": "rm -rf"})
        self.assertEqual(response.status, 400)


if __name__ == "__main__":
    unittest.main()
