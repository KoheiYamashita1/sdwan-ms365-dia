"""Settings loaded from the process environment and an optional .env file.

Every environment-specific value (manager URL, credentials, policy group,
target devices, object names) comes from here so the same code runs against
any Catalyst SD-WAN Manager. Values already present in the process environment
win over the .env file, which lets a scheduler override single keys.
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

VALID_CATEGORIES = ("Optimize", "Allow", "Default")
VALID_INSTANCES = ("Worldwide", "China", "USGovDoD", "USGovGCCHigh")
VALID_SERVICE_AREAS = ("Common", "Exchange", "SharePoint", "MicrosoftTeams", "Skype")
OBJECT_NAME_RE = re.compile(r'^[^&<>!"\s]{1,32}\Z')
CUSTOM_APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,55}\Z")
CUSTOM_APP_SUFFIX = "-Custom"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
POLICY_MODES = ("dedicated", "existing")
LOGIN_MODES = ("dedicated", "cloud")
DEDICATED_KEYS = ("VMANAGE_URL", "VMANAGE_USERNAME", "VMANAGE_PASSWORD")
CONNECTION_KEYS = ("VMANAGE_LOGIN_MODE",) + DEDICATED_KEYS + (
    "VMANAGE_VERIFY_SSL", "VMANAGE_API_TOKEN", "VMANAGE_API_TOKEN_FILE")
_SAFE_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:,@+=-]*\Z")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


class ConfigError(ValueError):
    """Raised when a required setting is missing or invalid."""


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines; supports comments, `export`, and quoted values."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def _quote_env_value(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ConfigError("values cannot contain line breaks")
    if _SAFE_ENV_VALUE_RE.match(value):
        return value
    # parse_env_file strips one pair of matching outer quotes and keeps the rest verbatim.
    return f"'{value}'"


def render_env_file(path: Path, updates: dict[str, str]) -> str:
    """The .env text with these keys set, keeping comments and other lines; raises ConfigError."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pending = dict(updates)
    out = []
    for raw in lines:
        m = _ENV_LINE_RE.match(raw.strip()) if raw.strip() and not raw.strip().startswith("#") else None
        if m and m.group(1) in pending:
            key = m.group(1)
            out.append(f"{key}={_quote_env_value(pending.pop(key))}")
        else:
            out.append(raw)
    if pending:
        if out and out[-1].strip():
            out.append("")
        out.extend(f"{key}={_quote_env_value(value)}" for key, value in pending.items())
    return "\n".join(out) + "\n"


def write_env_file(path: Path, updates: dict[str, str]) -> None:
    """Set keys in a .env file, keeping comments and other lines; the file stays mode 600."""
    write_env_text(path, render_env_file(path, updates))


def write_env_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def load_environment(env_file: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file is not None:
        if not env_file.is_file():
            raise ConfigError(f"env file not found: {env_file}")
        merged.update(parse_env_file(env_file))
    merged.update(os.environ)
    return merged


def split_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]



def _bool(env: dict[str, str], key: str, default: bool) -> bool:
    value = env.get(key, "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{key} must be true or false, got {value!r}")


def _int(env: dict[str, str], key: str, default: int, minimum: int = 1) -> int:
    value = env.get(key, "").strip()
    if not value:
        return default
    try:
        number = int(value)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {value!r}") from exc
    if number < minimum:
        raise ConfigError(f"{key} must be >= {minimum}")
    return number


def validate_manager_url(value: str) -> str:
    url = value.strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/"):
        raise ConfigError("VMANAGE_URL must look like https://host[:port]")
    return url


@dataclass(frozen=True)
class ApiToken:
    """An API token (JWT) from a cloud-delivered Manager and what it says about itself."""

    value: str = field(repr=False)
    org: str
    user: str = ""
    expires: datetime | None = None


def parse_api_token(text: str) -> ApiToken:
    """Read a token, or the whole JSON document the Manager shows when it generates one.

    The signature is not checked here (the gateway does that); the claims are only
    used to find the organization name and to report an expired token early.
    """
    value = text.strip()
    if value.startswith("{"):
        try:
            value = str(json.loads(value).get("token", "")).strip()
        except json.JSONDecodeError as exc:
            raise ConfigError("the API token is not valid JSON; paste only the token value") from exc
    parts = value.split(".")
    if len(parts) != 3 or not all(re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
        raise ConfigError("the API token must be a JWT (three parts separated by dots)")
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError as exc:
        raise ConfigError("the API token could not be decoded") from exc
    org = claims.get("tenant") if isinstance(claims, dict) else None
    if not isinstance(org, str) or not org.strip():
        raise ConfigError("the API token names no tenant; generate it in a cloud-delivered SD-WAN Manager")
    expires = None
    if isinstance(claims.get("exp"), (int, float)):
        expires = datetime.fromtimestamp(claims["exp"], timezone.utc)
        if expires <= datetime.now(timezone.utc):
            raise ConfigError(f"the API token expired on {expires:%Y-%m-%d}; generate a new one")
    return ApiToken(value=value, org=org.strip(), user=str(claims.get("sub", "")), expires=expires)


def login_mode_of(env: dict[str, str]) -> str:
    mode = env.get("VMANAGE_LOGIN_MODE", "").strip().lower() or "dedicated"
    if mode not in LOGIN_MODES:
        raise ConfigError(f"VMANAGE_LOGIN_MODE must be one of {', '.join(LOGIN_MODES)}")
    return mode


def load_api_token(env: dict[str, str]) -> ApiToken:
    """VMANAGE_API_TOKEN, or the contents of VMANAGE_API_TOKEN_FILE."""
    text = env.get("VMANAGE_API_TOKEN", "").strip()
    file_value = env.get("VMANAGE_API_TOKEN_FILE", "").strip()
    if not text and file_value:
        path = Path(file_value).expanduser()
        if not path.is_file():
            raise ConfigError(f"VMANAGE_API_TOKEN_FILE not found: {path}")
        text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ConfigError("missing required settings: VMANAGE_API_TOKEN (or VMANAGE_API_TOKEN_FILE)")
    return parse_api_token(text)


@dataclass(frozen=True)
class Connection:
    """How to reach the Manager: URL and password (dedicated), or an API token (cloud)."""

    url: str = ""
    username: str = ""
    password: str = field(default="", repr=False)
    verify_ssl: bool = False
    ca_cert: Path | None = None
    api_token: ApiToken | None = None
    login_stamp: Path | None = None  # shares the time of the last cloud login between processes

    @property
    def manager_id(self) -> str:
        """What identifies this Manager in the state file; a cloud gateway's host name can change."""
        return f"cloud:{self.api_token.org}" if self.api_token else self.url


def state_file_of(env: dict[str, str]) -> Path:
    return Path(env.get("STATE_FILE", "").strip() or "state/ms365_dia_state.json").expanduser()


def cloud_connection(token: ApiToken, state_file: Path) -> Connection:
    return Connection(api_token=token, login_stamp=state_file.with_name("cloud_login.stamp"))


def load_connection(env: dict[str, str]) -> Connection:
    if login_mode_of(env) == "cloud":
        return cloud_connection(load_api_token(env), state_file_of(env))
    missing = [key for key in DEDICATED_KEYS if not env.get(key, "").strip()]
    if missing:
        raise ConfigError("missing required settings: " + ", ".join(missing))
    ca_value = env.get("VMANAGE_CA_CERT", "").strip()
    ca_cert = Path(ca_value).expanduser() if ca_value else None
    if ca_cert is not None and not ca_cert.is_file():
        raise ConfigError(f"VMANAGE_CA_CERT not found: {ca_cert}")
    return Connection(
        url=validate_manager_url(env["VMANAGE_URL"]),
        username=env["VMANAGE_USERNAME"].strip(),
        password=env["VMANAGE_PASSWORD"],
        verify_ssl=_bool(env, "VMANAGE_VERIFY_SSL", False),
        ca_cert=ca_cert,
    )


@dataclass(frozen=True)
class WebOptions:
    host: str
    port: int
    state_file: Path
    selection_file: Path


def load_web_options(env: dict[str, str]) -> WebOptions:
    """The settings the web UI needs before the rest of the configuration exists."""
    host = env.get("WEB_HOST", "").strip() or "127.0.0.1"
    if host not in LOOPBACK_HOSTS:
        raise ConfigError(f"WEB_HOST must be a loopback address ({', '.join(LOOPBACK_HOSTS)})")
    port = _int(env, "WEB_PORT", 8765)
    if port > 65535:
        raise ConfigError("WEB_PORT must be 1-65535")
    return WebOptions(
        host=host, port=port,
        state_file=state_file_of(env),
        selection_file=Path(env.get("SELECTION_FILE", "").strip() or "config/selection.json").expanduser(),
    )


@dataclass(frozen=True)
class Settings:
    connection: Connection
    policy_group: str
    target_devices: list[str]
    service_vpns: list[str]
    prefix_list_name: str
    ipv6_prefix_list_name: str
    custom_app_name: str
    app_list_name: str
    adopt_existing: bool
    traffic_policy_name: str
    traffic_policy_mode: str
    restrict_to_target_sites: bool
    nat_fallback: bool
    dia_interfaces: list[str]
    ms365_instance: str
    ms365_categories: list[str]
    ms365_service_areas: list[str]
    ms365_tenant: str
    extra_prefixes: list[str]
    include_ipv6: bool
    state_file: Path
    selection_file: Path
    web_host: str
    web_port: int
    output_dir: Path | None
    deploy_timeout: int
    http_timeout: int

    @property
    def custom_app_full_name(self) -> str:
        """vManage requires custom application names to end with -Custom."""
        return self.custom_app_name + CUSTOM_APP_SUFFIX


def load_settings(env: dict[str, str]) -> Settings:
    connection = load_connection(env)
    mode = env.get("TRAFFIC_POLICY_MODE", "").strip() or "dedicated"
    if mode not in POLICY_MODES:
        raise ConfigError(f"TRAFFIC_POLICY_MODE must be one of {', '.join(POLICY_MODES)}")
    required = ["POLICY_GROUP_NAME", "TARGET_DEVICES"] + (["SERVICE_VPNS"] if mode == "dedicated" else [])
    missing = [key for key in required if not env.get(key, "").strip()]
    if missing:
        raise ConfigError("missing required settings: " + ", ".join(missing))

    instance = env.get("MS365_INSTANCE", "").strip() or "Worldwide"
    if instance not in VALID_INSTANCES:
        raise ConfigError(f"MS365_INSTANCE must be one of {', '.join(VALID_INSTANCES)}")

    categories = split_list(env.get("MS365_CATEGORIES")) or ["Optimize", "Allow"]
    bad = [c for c in categories if c not in VALID_CATEGORIES]
    if bad:
        raise ConfigError(f"MS365_CATEGORIES has unknown values: {', '.join(bad)}")

    service_areas = split_list(env.get("MS365_SERVICE_AREAS"))
    bad = [s for s in service_areas if s not in VALID_SERVICE_AREAS]
    if bad:
        raise ConfigError(f"MS365_SERVICE_AREAS has unknown values: {', '.join(bad)}")

    prefix_list_name = env.get("PREFIX_LIST_NAME", "").strip() or "MS365_DIA_IPV4"
    traffic_policy_name = env.get("TRAFFIC_POLICY_NAME", "").strip() or "MS365_DIA"
    if not OBJECT_NAME_RE.match(prefix_list_name):
        raise ConfigError("PREFIX_LIST_NAME must be 1-32 characters without spaces or &<>!\"")
    ipv6_prefix_list_name = env.get("IPV6_PREFIX_LIST_NAME", "").strip() or "MS365_DIA_IPV6"
    if not OBJECT_NAME_RE.match(ipv6_prefix_list_name):
        raise ConfigError("IPV6_PREFIX_LIST_NAME must be 1-32 characters without spaces or &<>!\"")
    if ipv6_prefix_list_name == prefix_list_name:
        raise ConfigError("IPV6_PREFIX_LIST_NAME must differ from PREFIX_LIST_NAME")
    # An existing policy keeps whatever name it was given; only names this tool creates are checked.
    if mode == "dedicated" and not OBJECT_NAME_RE.match(traffic_policy_name):
        raise ConfigError("TRAFFIC_POLICY_NAME must be 1-32 characters without spaces or &<>!\"")

    custom_app_name = env.get("CUSTOM_APP_NAME", "").strip() or "MS365DIA-urls"
    if custom_app_name.endswith(CUSTOM_APP_SUFFIX):
        custom_app_name = custom_app_name[: -len(CUSTOM_APP_SUFFIX)]
    if not CUSTOM_APP_NAME_RE.match(custom_app_name):
        raise ConfigError("CUSTOM_APP_NAME must be letters, digits, - or _ (up to 56 characters)")
    app_list_name = env.get("APP_LIST_NAME", "").strip() or "MS365DIA_urls_apps"
    if not OBJECT_NAME_RE.match(app_list_name):
        raise ConfigError("APP_LIST_NAME must be 1-32 characters without spaces or &<>!\"")

    web = load_web_options(env)

    output_value = env.get("OUTPUT_DIR", "").strip()

    return Settings(
        connection=connection,
        policy_group=env["POLICY_GROUP_NAME"].strip(),
        target_devices=split_list(env["TARGET_DEVICES"]),
        service_vpns=split_list(env.get("SERVICE_VPNS")),
        prefix_list_name=prefix_list_name,
        ipv6_prefix_list_name=ipv6_prefix_list_name,
        custom_app_name=custom_app_name,
        app_list_name=app_list_name,
        adopt_existing=_bool(env, "ADOPT_EXISTING", False),
        traffic_policy_name=traffic_policy_name,
        traffic_policy_mode=mode,
        restrict_to_target_sites=_bool(env, "RESTRICT_TO_TARGET_SITES", True),
        nat_fallback=_bool(env, "NAT_FALLBACK", True),
        dia_interfaces=split_list(env.get("DIA_INTERFACES")),
        ms365_instance=instance,
        ms365_categories=categories,
        ms365_service_areas=service_areas,
        ms365_tenant=env.get("MS365_TENANT", "").strip(),
        extra_prefixes=split_list(env.get("EXTRA_PREFIXES")),
        include_ipv6=_bool(env, "INCLUDE_IPV6", False),
        state_file=web.state_file,
        selection_file=web.selection_file,
        web_host=web.host,
        web_port=web.port,
        output_dir=Path(output_value).expanduser() if output_value else None,
        deploy_timeout=_int(env, "DEPLOY_TIMEOUT", 1200, minimum=30),
        http_timeout=_int(env, "HTTP_TIMEOUT", 60, minimum=5),
    )
