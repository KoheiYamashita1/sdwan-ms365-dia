"""Local web UI for choosing what to take from Microsoft 365, and for running a sync.

Security model
  * Binds to a loopback address only (config rejects anything else).
  * Every request's Host header must be the server's own loopback address, which
    defeats DNS rebinding.
  * State-changing requests need the per-process CSRF token (sent in a header,
    never in a cookie) and, when the browser sends Origin, a matching origin.
  * Request bodies are capped; responses carry a strict Content-Security-Policy.
  * Credentials stay on the server; the UI never receives them.
  * One job at a time, sharing the CLI's lock file.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .config import Settings
from .ms365 import EndpointSet
from .runner import Busy, check_names, execute_sync, fetch_catalog
from .sdwan import SdwanError
from .selection import (
    Selection,
    SelectionError,
    apply_selection,
    load_selection,
    save_selection,
    url_is_supported,
)
from .sync import StateStore
from .vmanage import VManageError

log = logging.getLogger("ms365_dia")

STATIC_DIR = Path(__file__).with_name("web_static")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
MAX_BODY = 256 * 1024
CATALOG_TTL = 300
MAX_LOG_LINES = 2000
RUN_KINDS = {"dry_run": (True, False), "apply": (False, False), "force": (False, True)}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class BodyTooLarge(ValueError):
    pass


class JobLogHandler(logging.Handler):
    def __init__(self, sink: list[str]) -> None:
        super().__init__(logging.INFO)
        self.sink = sink
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        if len(self.sink) < MAX_LOG_LINES:
            self.sink.append(self.format(record))


@dataclass
class Job:
    kind: str
    lines: list[str] = field(default_factory=list)
    running: bool = True
    ok: bool | None = None
    error: str = ""


class AppState:
    def __init__(self, settings: Settings, port: int) -> None:
        self.settings = settings
        if not log.isEnabledFor(logging.INFO):
            log.setLevel(logging.INFO)  # job logs must reach the UI even if the host app is quieter
        self.token = secrets.token_urlsafe(32)
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        self.lock = threading.Lock()
        self.job: Job | None = None
        self._catalog: tuple[float, str, list[EndpointSet]] | None = None

    # -- catalog ------------------------------------------------------------------------
    def catalog(self, refresh: bool = False) -> tuple[str, list[EndpointSet]]:
        with self.lock:
            cached = self._catalog
        if cached and not refresh and time.monotonic() - cached[0] < CATALOG_TTL:
            return cached[1], cached[2]
        version, sets = fetch_catalog(self.settings)
        with self.lock:
            self._catalog = (time.monotonic(), version, sets)
        return version, sets

    # -- jobs ---------------------------------------------------------------------------
    def start_job(self, kind: str) -> Job:
        dry_run, force = RUN_KINDS[kind]
        with self.lock:
            if self.job and self.job.running:
                raise Busy("a job is already running")
            job = self.job = Job(kind=kind)
        threading.Thread(target=self._run_job, args=(job, dry_run, force), daemon=True).start()
        return job

    def _run_job(self, job: Job, dry_run: bool, force: bool) -> None:
        handler = JobLogHandler(job.lines)
        log.addHandler(handler)
        try:
            execute_sync(self.settings, dry_run=dry_run, force=force)
            job.ok = True
        except Busy:
            job.ok, job.error = False, "別のプロセス（スケジュール実行など）が実行中です。しばらくしてから再実行してください。"
        except (SdwanError, VManageError, SelectionError, ValueError, OSError) as exc:
            job.ok, job.error = False, str(exc)
            log.error("%s", exc)
        except Exception as exc:  # noqa: BLE001 - surface anything to the UI instead of dying silently
            job.ok, job.error = False, f"unexpected error: {exc}"
            log.exception("unexpected error")
        finally:
            log.removeHandler(handler)
            job.running = False


def set_to_json(item: EndpointSet) -> dict:
    return {
        "id": item.id,
        "serviceArea": item.service_area,
        "appName": item.app_name,
        "category": item.category,
        "required": item.required,
        "expressRoute": item.express_route,
        "tcpPorts": item.tcp_ports,
        "udpPorts": item.udp_ports,
        "notes": item.notes,
        "ips": list(item.ips),
        "urls": [{"value": u, "supported": url_is_supported(u)} for u in item.urls],
    }


def filter_to_subset(selection: Selection, sets: list[EndpointSet]) -> Selection:
    """Show a legacy .env filter selection as ticks in the UI."""
    if selection.mode != "filter":
        return selection
    areas = set(selection.service_areas)
    ids = [s.id for s in sets
           if s.ips and s.category in selection.categories and (not areas or s.service_area in areas)]
    return Selection(mode="subset", ip_set_ids=ids, extra_prefixes=list(selection.extra_prefixes))


def settings_summary(settings: Settings, state: dict) -> dict:
    return {
        "policyGroup": settings.policy_group,
        "targets": settings.target_devices,
        "serviceVpns": settings.service_vpns,
        "prefixList": settings.prefix_list_name,
        "customApp": settings.custom_app_full_name,
        "appList": settings.app_list_name,
        "trafficPolicy": settings.traffic_policy_name,
        "restrictToTargetSites": settings.restrict_to_target_sites,
        "adoptExisting": settings.adopt_existing,
        "applied": {
            "version": state.get("ms365_version"),
            "lastChecked": state.get("last_checked"),
            "lastDeployed": state.get("last_deployed"),
            "prefixes": len(state.get("prefixes", [])),
            "urls": len(state.get("urls", [])),
        },
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ms365-dia-ui"
    sys_version = ""
    app: AppState  # set on the subclass created in serve()

    # -- plumbing -----------------------------------------------------------------------
    def log_message(self, fmt: str, *args: object) -> None:  # keep the console quiet
        log.debug("web: " + fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: object, status: int = 200) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self.app.allowed_hosts

    def _csrf_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is not None and urlsplit(origin).netloc not in self.app.allowed_hosts:
            return False
        sent = self.headers.get("X-CSRF-Token", "")
        return hmac.compare_digest(sent.encode(), self.app.token.encode())

    def _body(self) -> dict:
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            raise ValueError("Content-Type must be application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self.close_connection = True
            raise BodyTooLarge("request body too large")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    # -- routing ------------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad host")
        parts = urlsplit(self.path)
        if parts.path in STATIC_FILES:
            filename, content_type = STATIC_FILES[parts.path]
            body = (STATIC_DIR / filename).read_bytes()
            if filename == "index.html":
                body = body.replace(b"__CSRF_TOKEN__", self.app.token.encode())
            return self._send(200, body, content_type)
        try:
            if parts.path == "/api/state":
                return self._json(self._state())
            if parts.path == "/api/catalog":
                return self._json(self._catalog("refresh=1" in parts.query))
            if parts.path == "/api/job":
                return self._json(self._job(parts.query))
        except (SdwanError, VManageError, SelectionError, ValueError, OSError) as exc:
            return self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad host")
        if not self._csrf_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad CSRF token or origin")
        path = urlsplit(self.path).path
        try:
            body = self._body()
            if path == "/api/selection":
                return self._json(self._save_selection(body))
            if path == "/api/preview":
                return self._json(self._preview(body))
            if path == "/api/names":
                return self._json({"report": check_names(self.app.settings)})
            if path == "/api/run":
                kind = body.get("kind")
                if kind not in RUN_KINDS:
                    raise ValueError("kind must be dry_run, apply, or force")
                self.app.start_job(kind)
                return self._json({"started": True})
        except Busy as exc:
            return self._error(HTTPStatus.CONFLICT, str(exc))
        except BodyTooLarge as exc:
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except (SelectionError, ValueError) as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except (SdwanError, VManageError, OSError) as exc:
            return self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        self._error(HTTPStatus.NOT_FOUND, "not found")

    # -- handlers -----------------------------------------------------------------------
    def _state(self) -> dict:
        settings = self.app.settings
        return settings_summary(settings, StateStore(settings.state_file).load())

    def _catalog(self, refresh: bool) -> dict:
        version, sets = self.app.catalog(refresh)
        selection = filter_to_subset(load_selection(self.app.settings), sets)
        return {
            "version": version,
            "sets": [set_to_json(s) for s in sets],
            "selection": selection.to_json(),
            "saved": self.app.settings.selection_file.is_file(),
        }

    def _selection_from(self, body: dict) -> Selection:
        return Selection.from_json(body.get("selection", {}))

    def _save_selection(self, body: dict) -> dict:
        selection = self._selection_from(body)
        _, sets = self.app.catalog()
        selection.known_set_ids = [s.id for s in sets]
        save_selection(self.app.settings, selection)
        return {"saved": True}

    def _preview(self, body: dict) -> dict:
        selection = self._selection_from(body)
        _, sets = self.app.catalog()
        selected = apply_selection(selection, sets)
        return {
            "prefixes": selected.prefixes,
            "urls": selected.urls,
            "skippedUrls": selected.skipped_urls,
        }

    def _job(self, query: str) -> dict:
        job = self.app.job
        if job is None:
            return {"kind": None, "running": False, "lines": [], "next": 0}
        since = 0
        for pair in query.split("&"):
            if pair.startswith("since="):
                since = max(0, int(pair[6:] or 0))
        lines = list(job.lines)
        return {"kind": job.kind, "running": job.running, "ok": job.ok, "error": job.error,
                "lines": lines[since:], "next": len(lines)}


class Ipv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def serve(settings: Settings) -> int:
    app = AppState(settings, settings.web_port)
    handler = type("BoundHandler", (Handler,), {"app": app})
    server_class = Ipv6Server if settings.web_host == "::1" else ThreadingHTTPServer
    server = server_class((settings.web_host, settings.web_port), handler)
    url = f"http://{settings.web_host if settings.web_host != '::1' else '[::1]'}:{settings.web_port}/"
    log.info("web UI: %s (Ctrl+C to stop)", url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        server.server_close()
    return 0
