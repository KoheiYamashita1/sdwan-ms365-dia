"""Local web UI: setup (connection and discovery), apply (where and what), run now, schedule.

Security model
  * Binds to a loopback address only (config rejects anything else).
  * Every request's Host header must be the server's own loopback address, which
    defeats DNS rebinding.
  * State-changing requests need the per-process CSRF token (sent in a header,
    never in a cookie) and, when the browser sends Origin, a matching origin.
  * Request bodies are capped; responses carry a strict Content-Security-Policy.
  * The password and the API token are written to .env (mode 600) and never sent back to the browser.
  * One job at a time, sharing the CLI's lock file.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .config import (
    CONNECTION_KEYS,
    LOGIN_MODES,
    OBJECT_NAME_RE,
    POLICY_MODES,
    ConfigError,
    Connection,
    Settings,
    WebOptions,
    cloud_connection,
    load_api_token,
    load_connection,
    load_environment,
    load_settings,
    load_web_options,
    login_mode_of,
    parse_api_token,
    split_list,
    validate_manager_url,
    render_env_file,
    write_env_file,
    write_env_text,
)
from .history import History
from .ms365 import EndpointSet
from .runner import (
    Busy,
    check_names,
    discover_and_save,
    execute_sync,
    fetch_and_save,
    ms365_instance_of,
    snapshots_for,
    state_lock,
    test_connection,
)
from .schedule import ACTIONS, INTERVALS, Job as ScheduleJob, ScheduleError, cron_line, scheduler_for_platform
from .sdwan import SdwanError
from .selection import (
    Selection,
    SelectionError,
    apply_selection,
    load_selection_at,
    save_selection,
    url_is_supported,
)
from .snapshots import SnapshotError, diff_endpoint_sets, diff_lists
from .sync import StateStore
from .vmanage import VManageError

log = logging.getLogger("ms365_dia")

STATIC_DIR = Path(__file__).with_name("web_static")
PAGES = {"/setup": "setup.html", "/ms365": "ms365.html", "/diff": "diff.html", "/apply": "apply.html",
         "/run": "run.html", "/schedule": "schedule.html"}
ASSETS = {
    "/static/app.css": "text/css; charset=utf-8",
    "/static/common.js": "text/javascript; charset=utf-8",
    "/static/setup.js": "text/javascript; charset=utf-8",
    "/static/ms365.js": "text/javascript; charset=utf-8",
    "/static/diff.js": "text/javascript; charset=utf-8",
    "/static/apply.js": "text/javascript; charset=utf-8",
    "/static/run.js": "text/javascript; charset=utf-8",
    "/static/schedule.js": "text/javascript; charset=utf-8",
}
MAX_BODY = 256 * 1024
MAX_TOKEN_TEXT = 16 * 1024
MAX_LOG_LINES = 3000
SOURCE_RE = re.compile(r"^(live|latest|\d{8}T\d{6}Z-[A-Za-z0-9]{1,20})\Z")
RUN_KINDS = {"dry_run": (True, False), "apply": (False, False), "force": (False, True)}
TARGET_KEYS = ("POLICY_GROUP_NAME", "TARGET_DEVICES", "TRAFFIC_POLICY_MODE", "TRAFFIC_POLICY_NAME",
               "SERVICE_VPNS", "RESTRICT_TO_TARGET_SITES", "NAT_FALLBACK", "DIA_INTERFACES")
INTERFACE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9/.:-]{0,63}\Z")
FALSE_WORDS = ("0", "false", "no", "off")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class BodyTooLarge(ValueError):
    pass


class NotReady(RuntimeError):
    """A step the request depends on has not been done yet."""


class Conflict(RuntimeError):
    """Someone else changed the same settings while this request was working."""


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
    source: str = "latest"
    started: float = field(default_factory=time.time)
    lines: list[str] = field(default_factory=list)
    running: bool = True
    ok: bool | None = None
    error: str = ""
    changes: list[str] = field(default_factory=list)
    deployed: bool = False


def _bool_of(body: dict, key: str, default: bool) -> bool:
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false")
    return value


def _strings_of(body: dict, key: str) -> list[str]:
    value = body.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{key} must be a list of strings")
    return [v.strip() for v in value if v.strip()]


def _env_flag(env: dict[str, str], key: str, default: bool) -> bool:
    value = env.get(key, "").strip().lower()
    return default if not value else value not in FALSE_WORDS


def env_default_selection(env: dict[str, str]) -> Selection:
    """What the CLI selects before a selection is saved: IPs filtered by the .env settings."""
    return Selection(mode="filter",
                     categories=split_list(env.get("MS365_CATEGORIES")) or ["Optimize", "Allow"],
                     service_areas=split_list(env.get("MS365_SERVICE_AREAS")),
                     extra_prefixes=split_list(env.get("EXTRA_PREFIXES")),
                     ipv6=_env_flag(env, "INCLUDE_IPV6", False))


def filter_to_subset(selection: Selection, sets: list[EndpointSet]) -> Selection:
    """Show a legacy .env filter selection as ticks in the UI."""
    if selection.mode != "filter":
        return selection
    areas = set(selection.service_areas)
    ids = [s.id for s in sets
           if (s.ips or s.ipv6) and s.category in selection.categories and (not areas or s.service_area in areas)]
    return Selection(mode="subset", ip_set_ids=ids, extra_prefixes=list(selection.extra_prefixes),
                     ipv6=selection.ipv6)


def set_to_json(item: EndpointSet) -> dict:
    return {
        "id": item.id, "serviceArea": item.service_area, "appName": item.app_name, "category": item.category,
        "required": item.required, "expressRoute": item.express_route, "tcpPorts": item.tcp_ports,
        "udpPorts": item.udp_ports, "notes": item.notes, "ips": list(item.ips), "ipv6": list(item.ipv6),
        "urls": [{"value": u, "supported": url_is_supported(u)} for u in item.urls],
    }


def validate_target(body: dict, discovery: dict) -> dict[str, str]:
    """Check the chosen target against what was collected from the Manager; return .env updates."""
    group = next((g for g in discovery.get("policyGroups", []) if g["name"] == body.get("policyGroup")), None)
    if group is None:
        raise ValueError("choose a policy group from the collected information")
    if not group.get("appPriorityProfile") or not group.get("hasPolicyObjectProfile"):
        raise ValueError(f"policy group {group['name']!r} needs an Application Priority & SLA profile "
                         "and a policy-object profile")
    devices = _strings_of(body, "devices")
    known = {d["hostName"] for d in group["devices"]}
    if not devices:
        raise ValueError("choose at least one target device")
    unknown = [d for d in devices if d not in known]
    if unknown:
        raise ValueError(f"not associated with {group['name']}: {', '.join(unknown)}")

    mode = body.get("mode")
    if mode not in POLICY_MODES:
        raise ValueError("mode must be dedicated or existing")
    name = str(body.get("policyName", "")).strip()
    policies = group["trafficPolicies"]
    vpns: list[str] = []
    if mode == "existing":
        policy = next((p for p in policies if p["name"] == name), None)
        if policy is None:
            raise ValueError("choose a traffic policy from the collected information")
        if not policy["canAddRules"]:
            raise ValueError(f"{name!r} has direction {policy['direction']!r}; "
                             "NAT DIA rules need a policy with direction service or all")
    else:
        if not OBJECT_NAME_RE.match(name):
            raise ValueError("policy name must be 1-32 characters without spaces or &<>!\"")
        same = next((p for p in policies if p["name"] == name), None)
        if same is not None and not same["managed"]:
            raise ValueError(f"a traffic policy named {name!r} already exists and was not created by this tool; "
                             "add the rules to it instead, or choose another name")
        vpns = _strings_of(body, "serviceVpns")
        if not vpns:
            raise ValueError("choose at least one service VPN")
        for policy in policies:
            overlap = sorted(set(policy["vpns"]) & set(vpns))
            if policy["canAddRules"] and policy["name"] != name and overlap:
                raise ValueError(
                    f"traffic policy {policy['name']!r} already covers {', '.join(overlap)} in the service "
                    "direction, so SD-WAN Manager would reject a second one; add the rules to it instead")
    interfaces = _strings_of(body, "diaInterfaces")
    bad = [i for i in interfaces if not INTERFACE_RE.match(i)]
    if bad:
        raise ValueError(f"invalid interface names: {', '.join(bad)}")
    return {
        "POLICY_GROUP_NAME": group["name"],
        "TARGET_DEVICES": ",".join(devices),
        "TRAFFIC_POLICY_MODE": mode,
        "TRAFFIC_POLICY_NAME": name,
        "SERVICE_VPNS": ",".join(vpns),
        "RESTRICT_TO_TARGET_SITES": str(_bool_of(body, "restrictToSites", True)).lower(),
        "NAT_FALLBACK": str(_bool_of(body, "natFallback", True)).lower(),
        "DIA_INTERFACES": ",".join(interfaces),
    }


def target_problem(target: dict, discovery: dict | None) -> str:
    """Why the saved target does not fit the collected information, for example after switching Managers."""
    if discovery is None or not target["policyGroup"]:
        return ""
    group = next((g for g in discovery["policyGroups"] if g["name"] == target["policyGroup"]), None)
    if group is None:
        return f"Policy Group {target['policyGroup']} が、収集した情報にありません"
    known = {value for d in group["devices"] for value in (d["hostName"], d.get("systemIp"), d["id"]) if value}
    missing = [name for name in target["devices"] if name not in known]
    return f"デバイス {', '.join(missing)} が、Policy Group {group['name']} にありません" if missing else ""


def _same_manager(env: dict[str, str], url: str, username: str) -> bool:
    """Whether the saved password belongs to this Manager URL and user."""
    def endpoint(value: str) -> tuple[str, int]:
        parts = urlsplit(validate_manager_url(value))
        return (parts.hostname or "").lower(), parts.port or 443

    try:
        same_endpoint = endpoint(env.get("VMANAGE_URL", "")) == endpoint(url)
    except (ConfigError, ValueError):
        return False
    return same_endpoint and env.get("VMANAGE_USERNAME", "").strip() == username


def _snapshot_ref(body: dict) -> str:
    ref = str(body.get("snapshot") or "latest")
    if ref == "live" or not SOURCE_RE.match(ref):
        raise ValueError("snapshot must be latest or a snapshot id")
    return ref


class AppState:
    def __init__(self, env_file: Path, options: WebOptions) -> None:
        if not log.isEnabledFor(logging.INFO):
            log.setLevel(logging.INFO)  # job logs must reach the UI even if the host app is quieter
        self.env_file = env_file
        self.options = options
        self.token = secrets.token_urlsafe(32)
        self.allowed_hosts = {f"127.0.0.1:{options.port}", f"localhost:{options.port}", f"[::1]:{options.port}"}
        self.lock = threading.Lock()
        self.job: Job | None = None
        self.scheduler = scheduler_for_platform()
        self.project_dir = Path.cwd()

    # -- configuration ------------------------------------------------------------------
    def env(self) -> dict[str, str]:
        return load_environment(self.env_file if self.env_file.is_file() else None)

    def settings(self) -> Settings:
        return load_settings(self.env())

    @property
    def state_dir(self) -> Path:
        return self.options.state_file.parent

    @property
    def discovery_file(self) -> Path:
        return self.state_dir / "discovery.json"

    def discovery(self) -> dict:
        if not self.discovery_file.is_file():
            raise NotReady("vManage の情報がまだありません。情報収集ページで収集してください。")
        return json.loads(self.discovery_file.read_text(encoding="utf-8"))

    def overrides(self) -> list[str]:
        keys = CONNECTION_KEYS + TARGET_KEYS
        return [k for k in keys if k in os.environ]

    def selection(self, env: dict[str, str]) -> Selection:
        return load_selection_at(self.options.selection_file, env_default_selection(env))

    def schedule_job(self, action: str = "sync-live") -> ScheduleJob:
        return ScheduleJob(project_dir=self.project_dir, env_file=self.env_file, action=action)

    # -- Microsoft 365 snapshots --------------------------------------------------------
    @property
    def snapshots(self):
        return snapshots_for(self.state_dir)

    def snapshot_sets(self, ref: str) -> tuple[dict, list[EndpointSet]]:
        """`latest` (for the configured instance) or a snapshot id."""
        if ref == "latest":
            snapshot = self.snapshots.latest(ms365_instance_of(self.env()))
            if snapshot is None:
                raise NotReady("保存済みの MS365 データがありません。「MS365 取得」ページで取得してください。")
        else:
            snapshot = self.snapshots.load(ref)
        return snapshot.meta, snapshot.endpoint_sets()

    # -- jobs ---------------------------------------------------------------------------
    def start_job(self, kind: str, source: str) -> Job:
        dry_run, force = RUN_KINDS[kind]
        settings = self.settings()
        with self.lock:
            if self.job and self.job.running:
                raise Busy("a job is already running")
            job = self.job = Job(kind=kind, source=source)
        threading.Thread(target=self._run_job, args=(job, settings, dry_run, force), daemon=True).start()
        return job

    def _run_job(self, job: Job, settings: Settings, dry_run: bool, force: bool) -> None:
        handler = JobLogHandler(job.lines)
        log.addHandler(handler)
        try:
            result = execute_sync(settings, dry_run=dry_run, force=force, trigger="web", source=job.source,
                                  reload=self.settings)
            job.ok, job.changes, job.deployed = True, result.changes, result.deployed
        except Busy:
            job.ok, job.error = False, "別の実行（定期実行など）が進行中です。終わってから再実行してください。"
        except (SdwanError, VManageError, SelectionError, SnapshotError, ValueError, OSError) as exc:
            job.ok, job.error = False, str(exc)
            log.error("%s", exc)
        except Exception as exc:  # noqa: BLE001 - surface anything to the UI instead of dying silently
            job.ok, job.error = False, f"unexpected error: {exc}"
            log.exception("unexpected error")
        finally:
            log.removeHandler(handler)
            job.running = False


class Handler(BaseHTTPRequestHandler):
    server_version = "ms365-dia-ui"
    sys_version = ""
    app: AppState  # set on the subclass created in make_server()

    # -- plumbing -----------------------------------------------------------------------
    def log_message(self, fmt: str, *args: object) -> None:
        log.debug("web: " + fmt, *args)

    def _headers(self, status: int, content_type: str, length: int, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self._headers(status, content_type, len(body))
        self.wfile.write(body)

    def _json(self, payload: object, status: int = 200) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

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

    def _dispatch(self, routes: dict, argument: object) -> None:
        handler = routes.get(urlsplit(self.path).path)
        if handler is None:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            return self._json(handler(argument))
        except (Busy, NotReady, Conflict) as exc:
            return self._error(HTTPStatus.CONFLICT, str(exc))
        except FileNotFoundError as exc:
            return self._error(HTTPStatus.NOT_FOUND, str(exc))
        except (ConfigError, SelectionError, ScheduleError, SnapshotError, ValueError) as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except (SdwanError, VManageError, OSError) as exc:
            return self._error(HTTPStatus.BAD_GATEWAY, str(exc))

    # -- routing ------------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad host")
        parts = urlsplit(self.path)
        if parts.path == "/":
            target = "/apply" if self._connection_configured() else "/setup"
            return self._headers(HTTPStatus.FOUND, "text/plain", 0, {"Location": target})
        if parts.path in PAGES:
            body = (STATIC_DIR / PAGES[parts.path]).read_bytes().replace(b"__CSRF_TOKEN__", self.app.token.encode())
            return self._send(200, body, "text/html; charset=utf-8")
        if parts.path in ASSETS:
            return self._send(200, (STATIC_DIR / parts.path.rsplit("/", 1)[1]).read_bytes(), ASSETS[parts.path])
        return self._dispatch({
            "/api/status": self.get_status,
            "/api/discovery": lambda _q: self.app.discovery(),
            "/api/target": self.get_target,
            "/api/catalog": self.get_catalog,
            "/api/job": self.get_job,
            "/api/history": self.get_history,
            "/api/history/log": self.get_history_log,
            "/api/schedule": self.get_schedule,
            "/api/snapshots": self.get_snapshots,
            "/api/diff": self.get_diff,
        }, parse_qs(parts.query))

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad host")
        if not self._csrf_ok():
            return self._error(HTTPStatus.FORBIDDEN, "bad CSRF token or origin")
        try:
            body = self._body()
        except BodyTooLarge as exc:
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except ValueError as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        return self._dispatch({
            "/api/connection": self.post_connection,
            "/api/discover": self.post_discover,
            "/api/settings": self.post_settings,
            "/api/preview": self.post_preview,
            "/api/names": self.post_names,
            "/api/run": self.post_run,
            "/api/schedule": self.post_schedule,
            "/api/schedule/remove": self.post_schedule_remove,
            "/api/snapshots/fetch": self.post_fetch,
            "/api/snapshots/delete": self.post_delete_snapshot,
        }, body)

    # -- GET handlers -------------------------------------------------------------------
    def _connection_configured(self) -> bool:
        try:
            load_connection(self.app.env())
            return True
        except ConfigError:
            return False

    def _connection_status(self, env: dict[str, str]) -> dict:
        """What the pages show about the connection; never the password or the API token."""
        try:
            mode = login_mode_of(env)
        except ConfigError:
            mode = LOGIN_MODES[0]
        token, token_error = None, ""
        if env.get("VMANAGE_API_TOKEN", "").strip() or env.get("VMANAGE_API_TOKEN_FILE", "").strip():
            try:
                token = load_api_token(env)
            except (ConfigError, OSError) as exc:
                token_error = str(exc)
        url = env.get("VMANAGE_URL", "")
        return {
            "configured": self._connection_configured(),
            "mode": mode,
            "label": (token.org if token else "") if mode == "cloud" else urlsplit(url).netloc,
            "url": url,
            "username": env.get("VMANAGE_USERNAME", ""),
            "passwordSet": bool(env.get("VMANAGE_PASSWORD")),
            "verifySsl": _env_flag(env, "VMANAGE_VERIFY_SSL", False),
            "apiToken": {"org": token.org, "user": token.user,
                         "expires": token.expires.isoformat() if token.expires else None} if token else None,
            "apiTokenError": token_error,
        }

    def _ready_settings(self) -> Settings:
        try:
            return self.app.settings()
        except ConfigError as exc:
            raise NotReady(f"設定が完了していません: {exc}") from exc

    def get_status(self, _query: dict) -> dict:
        env = self.app.env()
        try:
            self.app.settings()
            missing = ""
        except ConfigError as exc:
            missing = str(exc)
        discovery = self.app.discovery() if self.app.discovery_file.is_file() else None
        target = self.get_target({})
        job = self.app.job
        runs = History(self.app.state_dir).list(1)
        return {
            "envFile": str(self.app.env_file),
            "connection": self._connection_status(env),
            "overrides": self.app.overrides(),
            "ready": not missing,
            "missing": missing,
            "target": target,
            "targetProblem": target_problem(target, discovery),
            "selectionSaved": self.app.options.selection_file.is_file(),
            "discovery": {"collectedAt": discovery["collectedAt"], "managerVersion": discovery["managerVersion"]}
            if discovery else None,
            "lastRun": runs[0] if runs else None,
            "job": {"running": bool(job and job.running), "kind": job.kind if job else None},
            "latestSnapshot": (self.app.snapshots.list() or [None])[0],
            "schedule": self._schedule_brief(),
        }

    def get_target(self, _query: dict) -> dict:
        env = self.app.env()
        custom = (env.get("CUSTOM_APP_NAME", "").strip() or "MS365DIA-urls").removesuffix("-Custom")
        return {
            "policyGroup": env.get("POLICY_GROUP_NAME", "").strip(),
            "devices": split_list(env.get("TARGET_DEVICES")),
            "mode": env.get("TRAFFIC_POLICY_MODE", "").strip() or "dedicated",
            "policyName": env.get("TRAFFIC_POLICY_NAME", "").strip() or "MS365_DIA",
            "serviceVpns": split_list(env.get("SERVICE_VPNS")),
            "restrictToSites": _env_flag(env, "RESTRICT_TO_TARGET_SITES", True),
            "natFallback": _env_flag(env, "NAT_FALLBACK", True),
            "diaInterfaces": split_list(env.get("DIA_INTERFACES")),
            "names": {
                "prefixList": env.get("PREFIX_LIST_NAME", "").strip() or "MS365_DIA_IPV4",
                "ipv6PrefixList": env.get("IPV6_PREFIX_LIST_NAME", "").strip() or "MS365_DIA_IPV6",
                "customApp": custom + "-Custom",
                "appList": env.get("APP_LIST_NAME", "").strip() or "MS365DIA_urls_apps",
            },
        }

    def get_catalog(self, query: dict) -> dict:
        meta, sets = self.app.snapshot_sets(_snapshot_ref({"snapshot": (query.get("snapshot") or ["latest"])[0]}))
        selection = filter_to_subset(self.app.selection(self.app.env()), sets)
        return {"snapshot": meta, "version": meta["version"], "sets": [set_to_json(s) for s in sets],
                "selection": selection.to_json(), "saved": self.app.options.selection_file.is_file()}

    def get_snapshots(self, _query: dict) -> dict:
        state = StateStore(self.app.options.state_file).load()
        return {"snapshots": self.app.snapshots.list(), "instance": ms365_instance_of(self.app.env()),
                "applied": {"snapshotId": state.get("snapshot_id"), "version": state.get("ms365_version"),
                            "lastDeployed": state.get("last_deployed")}}

    def get_diff(self, query: dict) -> dict:
        to_ref = (query.get("to") or ["latest"])[0]
        from_ref = (query.get("from") or ["applied"])[0]
        to_meta, to_sets = self.app.snapshot_sets(to_ref)
        selection = self.app.selection(self.app.env())
        new = apply_selection(selection, to_sets)
        # A run refuses IPv6 from a snapshot saved before IPv6 support, so such a diff is for reference only.
        deployable = not (selection.ipv6 and not to_meta.get("includesIpv6"))
        warnings = [] if deployable else [
            "比較先のデータは IPv6 に対応する前に取得したもので、IPv6 プレフィックスが入っていません。"
            "IPv6 を取り込む設定では、このデータを使った実行は何も書き込まずに止まります。"
            "下の差は参考で、実際のデプロイ予定ではありません。"]
        result: dict = {"to": to_meta, "selectionMode": selection.mode, "ipv6": selection.ipv6,
                        "deployable": deployable, "warnings": warnings}
        if from_ref == "applied":
            state = StateStore(self.app.options.state_file).load()
            if "prefixes" not in state:
                raise NotReady("まだ適用（デプロイ）した記録がありません。")
            result["from"] = {"applied": True, "version": state.get("ms365_version"),
                              "snapshotId": state.get("snapshot_id"), "lastDeployed": state.get("last_deployed")}
            result["sets"] = None
            result["selection"] = diff_lists(state.get("prefixes", []), new.prefixes,
                                             state.get("urls", []), new.urls,
                                             state.get("ipv6_prefixes", []), new.ipv6_prefixes)
        else:
            from_meta, from_sets = self.app.snapshot_sets(from_ref)
            if selection.ipv6 and not from_meta.get("includesIpv6") and to_meta.get("includesIpv6"):
                warnings.append("比較元のデータは IPv6 に対応する前に取得したもので、IPv6 プレフィックスが入っていません。"
                                "IPv6 の「追加」は取得方法の違いによるもので、Microsoft 側の変更ではありません。")
            old = apply_selection(selection, from_sets)
            result["from"] = from_meta
            result["sets"] = diff_endpoint_sets(from_sets, to_sets)
            result["selection"] = diff_lists(old.prefixes, new.prefixes, old.urls, new.urls,
                                             old.ipv6_prefixes, new.ipv6_prefixes)
        return result

    def get_job(self, query: dict) -> dict:
        job = self.app.job
        if job is None:
            return {"kind": None, "running": False, "lines": [], "next": 0}
        since = int((query.get("since") or ["0"])[0] or 0)
        lines = list(job.lines)
        return {"kind": job.kind, "source": job.source, "running": job.running, "ok": job.ok, "error": job.error,
                "changes": job.changes, "deployed": job.deployed, "started": job.started,
                "lines": lines[max(0, since):], "next": len(lines)}

    def get_history(self, _query: dict) -> dict:
        return {"runs": History(self.app.state_dir).list(50)}

    def get_history_log(self, query: dict) -> dict:
        run_id = (query.get("id") or [""])[0]
        return {"id": run_id, "text": History(self.app.state_dir).log_text(run_id)}

    def _schedule_brief(self) -> dict | None:
        if self.app.scheduler is None:
            return None
        try:
            status = self.app.scheduler.status()
        except (OSError, ValueError):
            return None
        return {key: status.get(key) for key in ("installed", "loaded", "intervalHours", "minute")}

    def get_schedule(self, _query: dict) -> dict:
        scheduler = self.app.scheduler
        status = scheduler.status() if scheduler else None
        installed = bool(status and status.get("installed"))
        job = self.app.schedule_job((status.get("action") if installed else None) or "sync-live")
        log_tail = ""
        if job.log_file.is_file():
            log_tail = "\n".join(job.log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-60:])
        runs = [r for r in History(self.app.state_dir).list(200) if r.get("trigger") == "schedule"][:15]
        interval, minute = (status["intervalHours"], status["minute"]) if installed else (6, 7)
        return {
            "supported": scheduler is not None,
            "platform": scheduler.platform if scheduler else os.uname().sysname,
            "status": status,
            "intervals": list(INTERVALS),
            "actions": list(ACTIONS),
            "command": job.command,
            "workingDirectory": str(job.project_dir),
            "cron": cron_line(job, interval, minute),
            "logFile": str(job.log_file),
            "logTail": log_tail,
            "runs": runs,
        }

    # -- POST handlers ------------------------------------------------------------------
    def _cloud_connection(self, env: dict[str, str], body: dict) -> tuple[Connection, dict[str, str]]:
        """The connection the page asks for, and the .env values that go with it."""
        text = body.get("apiToken") or ""
        if not isinstance(text, str) or len(text) > MAX_TOKEN_TEXT:
            raise ValueError("invalid API token")
        updates = {"VMANAGE_LOGIN_MODE": "cloud"}
        if text.strip():
            token = parse_api_token(text)
            updates["VMANAGE_API_TOKEN"] = token.value
        else:
            token = load_api_token(env)
        return cloud_connection(token, self.app.options.state_file), updates

    @staticmethod
    def _dedicated_connection(env: dict[str, str], body: dict) -> tuple[Connection, dict[str, str]]:
        url = validate_manager_url(str(body.get("url", "")))
        username = str(body.get("username", "")).strip()
        if not username or len(username) > 128:
            raise ValueError("username is required")
        password = body.get("password") or ""
        if not isinstance(password, str) or len(password) > 512:
            raise ValueError("invalid password")
        new_password = bool(password)
        if not new_password:
            if not _same_manager(env, url, username):
                raise ValueError("接続先（URL・ポート）やユーザーを変える場合は、パスワードを入力してください")
            password = env.get("VMANAGE_PASSWORD", "")
            if not password:
                raise ValueError("password is required")
        verify = _bool_of(body, "verifySsl", False)
        updates = {"VMANAGE_LOGIN_MODE": "dedicated", "VMANAGE_URL": url, "VMANAGE_USERNAME": username,
                   "VMANAGE_VERIFY_SSL": str(verify).lower()}
        if new_password:
            updates["VMANAGE_PASSWORD"] = password
        return Connection(url, username, password, verify), updates

    def post_connection(self, body: dict) -> dict:
        """Test the connection, then save it. The other login mode's saved values are kept."""
        env = self.app.env()
        started_with = {k: env.get(k, "") for k in CONNECTION_KEYS}
        mode = body.get("mode", "dedicated")
        if mode not in LOGIN_MODES:
            raise ValueError(f"mode must be one of {', '.join(LOGIN_MODES)}")
        build = self._cloud_connection if mode == "cloud" else self._dedicated_connection
        connection, updates = build(env, body)
        try:
            previous = load_connection(env).manager_id
        except ConfigError:
            previous = ""
        try:
            version = test_connection(connection)
        except VManageError as exc:
            raise ValueError(f"vManage に接続できませんでした: {exc}") from exc
        try:
            with state_lock(self.app.options.state_file):
                now = self.app.env()
                if {k: now.get(k, "") for k in started_with} != started_with:
                    raise Conflict("接続テストの間に、別の画面で接続情報が変更されました。"
                                   "画面を読み込み直して、もう一度保存してください。")
                write_env_file(self.app.env_file, updates)
        except Busy as exc:
            raise Busy("実行中のため保存できません。実行が終わってから保存してください。") from exc
        return {"ok": True, "managerVersion": version, "overrides": self.app.overrides(),
                "managerChanged": bool(previous) and previous != connection.manager_id,
                "connection": self._connection_status(self.app.env())}

    def post_discover(self, _body: dict) -> dict:
        return discover_and_save(self.app.env(), trigger="web")

    def post_fetch(self, _body: dict) -> dict:
        snapshot, created = fetch_and_save(self.app.env(), trigger="web")
        return {"snapshot": snapshot.meta, "created": created}

    def post_delete_snapshot(self, body: dict) -> dict:
        snapshot_id = str(body.get("id", ""))
        self.app.snapshots.load(snapshot_id)
        self.app.snapshots.delete(snapshot_id)
        return {"deleted": snapshot_id}

    def _proposed(self, body: dict) -> tuple[dict[str, str], Selection | None]:
        """Validate the target and selection the page sends, without saving anything."""
        updates: dict[str, str] = {}
        selection = None
        if "target" in body:
            if not isinstance(body["target"], dict):
                raise ValueError("target must be a JSON object")
            updates = validate_target(body["target"], self.app.discovery())
        if "selection" in body:
            selection = Selection.from_json(body["selection"])
            _, sets = self.app.snapshot_sets(_snapshot_ref(body))
            selection.known_set_ids = [s.id for s in sets]
        return updates, selection

    def post_settings(self, body: dict) -> dict:
        """Save the target and the selection together: both are checked before either is written."""
        updates, selection = self._proposed(body)
        if not updates and selection is None:
            raise ValueError("nothing to save: send target and/or selection")
        if updates:
            render_env_file(self.app.env_file, updates)
        path = self.app.options.selection_file
        try:
            with state_lock(self.app.options.state_file):
                env_text = render_env_file(self.app.env_file, updates) if updates else None
                previous = path.read_bytes() if path.is_file() else None
                if selection is not None:
                    save_selection(path, selection)
                try:
                    if env_text is not None:
                        write_env_text(self.app.env_file, env_text)
                except BaseException:
                    if selection is not None:
                        if previous is None:
                            path.unlink(missing_ok=True)
                        else:
                            path.write_bytes(previous)
                    raise
        except Busy as exc:
            raise Busy("実行中のため保存できません。実行が終わってから保存してください。") from exc
        return {"saved": True, "target": self.get_target({}), "overrides": self.app.overrides()}

    def post_preview(self, body: dict) -> dict:
        selection = Selection.from_json(body.get("selection", {}))
        _, sets = self.app.snapshot_sets(_snapshot_ref(body))
        selected = apply_selection(selection, sets)
        return {"prefixes": selected.prefixes, "ipv6Prefixes": selected.ipv6_prefixes, "urls": selected.urls,
                "skippedUrls": selected.skipped_urls}

    def post_names(self, body: dict) -> dict:
        """Check names for the values on the page (saved values for anything not sent); saves nothing."""
        updates, selection = self._proposed(body)
        env = self.app.env()
        env.update({k: v for k, v in updates.items() if k not in os.environ})
        try:
            settings = load_settings(env)
        except ConfigError as exc:
            raise NotReady(f"設定が完了していません: {exc}") from exc
        return {"report": check_names(settings, selection)}

    def post_run(self, body: dict) -> dict:
        kind = body.get("kind")
        if kind not in RUN_KINDS:
            raise ValueError("kind must be dry_run, apply, or force")
        source = str(body.get("source", "latest"))
        if not SOURCE_RE.match(source):
            raise ValueError("source must be live, latest, or a snapshot id")
        settings = self._ready_settings()
        if source != "live":
            self.app.snapshots.resolve(source, settings.ms365_instance)
        self.app.start_job(kind, source)
        return {"started": True}

    def post_schedule(self, body: dict) -> dict:
        if self.app.scheduler is None:
            raise ScheduleError("this platform has no supported scheduler; use the cron line instead")
        self._ready_settings()
        interval, minute = body.get("intervalHours"), body.get("minute")
        if not isinstance(interval, int) or isinstance(interval, bool) or not isinstance(minute, int):
            raise ValueError("intervalHours and minute must be integers")
        action = body.get("action", "sync-live")
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        self.app.scheduler.install(self.app.schedule_job(action), interval, minute)
        return {"installed": True, "status": self.app.scheduler.status()}

    def post_schedule_remove(self, _body: dict) -> dict:
        if self.app.scheduler is None:
            raise ScheduleError("this platform has no supported scheduler")
        self.app.scheduler.remove()
        return {"removed": True, "status": self.app.scheduler.status()}


class Ipv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def make_server(env_file: Path, port: int | None = None) -> tuple[ThreadingHTTPServer, AppState]:
    options = load_web_options(load_environment(env_file if env_file.is_file() else None))
    server_class = Ipv6Server if options.host == "::1" else ThreadingHTTPServer
    handler = type("BoundHandler", (Handler,), {})
    server = server_class((options.host, options.port if port is None else port), handler)
    bound = WebOptions(options.host, server.server_address[1], options.state_file, options.selection_file)
    handler.app = AppState(env_file, bound)
    return server, handler.app


def serve(env_file: Path) -> int:
    server, app = make_server(env_file)
    host = "[::1]" if app.options.host == "::1" else app.options.host
    log.info("web UI: http://%s:%d/ (Ctrl+C to stop)", host, app.options.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        server.server_close()
    return 0
