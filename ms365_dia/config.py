"""Settings loaded from the process environment and an optional .env file.

Every environment-specific value (manager URL, credentials, policy group,
target devices, object names) comes from here so the same code runs against
any Catalyst SD-WAN Manager. Values already present in the process environment
win over the .env file, which lets a scheduler override single keys.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

VALID_CATEGORIES = ("Optimize", "Allow", "Default")
VALID_INSTANCES = ("Worldwide", "China", "USGovDoD", "USGovGCCHigh")
VALID_SERVICE_AREAS = ("Common", "Exchange", "SharePoint", "Skype")
OBJECT_NAME_RE = re.compile(r'^[^&<>! "]{1,32}$')
CUSTOM_APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,55}$")
CUSTOM_APP_SUFFIX = "-Custom"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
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


def load_environment(env_file: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file is not None:
        if not env_file.is_file():
            raise ConfigError(f"env file not found: {env_file}")
        merged.update(parse_env_file(env_file))
    merged.update(os.environ)
    return merged


def _split_list(value: str | None) -> list[str]:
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


@dataclass(frozen=True)
class Settings:
    vmanage_url: str
    vmanage_username: str
    vmanage_password: str = field(repr=False)
    vmanage_verify_ssl: bool
    vmanage_ca_cert: Path | None
    policy_group: str
    target_devices: list[str]
    service_vpns: list[str]
    prefix_list_name: str
    custom_app_name: str
    app_list_name: str
    adopt_existing: bool
    traffic_policy_name: str
    restrict_to_target_sites: bool
    nat_fallback: bool
    dia_interfaces: list[str]
    ms365_instance: str
    ms365_categories: list[str]
    ms365_service_areas: list[str]
    ms365_tenant: str
    extra_prefixes: list[str]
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
    missing = [
        key
        for key in (
            "VMANAGE_URL",
            "VMANAGE_USERNAME",
            "VMANAGE_PASSWORD",
            "POLICY_GROUP_NAME",
            "TARGET_DEVICES",
            "SERVICE_VPNS",
        )
        if not env.get(key, "").strip()
    ]
    if missing:
        raise ConfigError("missing required settings: " + ", ".join(missing))

    url = env["VMANAGE_URL"].strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/"):
        raise ConfigError("VMANAGE_URL must look like https://host[:port]")

    ca_value = env.get("VMANAGE_CA_CERT", "").strip()
    ca_cert = Path(ca_value).expanduser() if ca_value else None
    if ca_cert is not None and not ca_cert.is_file():
        raise ConfigError(f"VMANAGE_CA_CERT not found: {ca_cert}")

    instance = env.get("MS365_INSTANCE", "").strip() or "Worldwide"
    if instance not in VALID_INSTANCES:
        raise ConfigError(f"MS365_INSTANCE must be one of {', '.join(VALID_INSTANCES)}")

    categories = _split_list(env.get("MS365_CATEGORIES")) or ["Optimize", "Allow"]
    bad = [c for c in categories if c not in VALID_CATEGORIES]
    if bad:
        raise ConfigError(f"MS365_CATEGORIES has unknown values: {', '.join(bad)}")

    service_areas = _split_list(env.get("MS365_SERVICE_AREAS"))
    bad = [s for s in service_areas if s not in VALID_SERVICE_AREAS]
    if bad:
        raise ConfigError(f"MS365_SERVICE_AREAS has unknown values: {', '.join(bad)}")

    prefix_list_name = env.get("PREFIX_LIST_NAME", "").strip() or "MS365_DIA_IPV4"
    traffic_policy_name = env.get("TRAFFIC_POLICY_NAME", "").strip() or "MS365_DIA"
    for key, name in (("PREFIX_LIST_NAME", prefix_list_name), ("TRAFFIC_POLICY_NAME", traffic_policy_name)):
        if not OBJECT_NAME_RE.match(name):
            raise ConfigError(f"{key} must be 1-32 characters without spaces or &<>!\"")

    custom_app_name = env.get("CUSTOM_APP_NAME", "").strip() or "MS365DIA-urls"
    if custom_app_name.endswith(CUSTOM_APP_SUFFIX):
        custom_app_name = custom_app_name[: -len(CUSTOM_APP_SUFFIX)]
    if not CUSTOM_APP_NAME_RE.match(custom_app_name):
        raise ConfigError("CUSTOM_APP_NAME must be letters, digits, - or _ (up to 56 characters)")
    app_list_name = env.get("APP_LIST_NAME", "").strip() or "MS365DIA_urls_apps"
    if not OBJECT_NAME_RE.match(app_list_name):
        raise ConfigError("APP_LIST_NAME must be 1-32 characters without spaces or &<>!\"")

    web_host = env.get("WEB_HOST", "").strip() or "127.0.0.1"
    if web_host not in LOOPBACK_HOSTS:
        raise ConfigError(f"WEB_HOST must be a loopback address ({', '.join(LOOPBACK_HOSTS)})")
    web_port = _int(env, "WEB_PORT", 8765)
    if web_port > 65535:
        raise ConfigError("WEB_PORT must be 1-65535")

    output_value = env.get("OUTPUT_DIR", "").strip()

    return Settings(
        vmanage_url=url,
        vmanage_username=env["VMANAGE_USERNAME"].strip(),
        vmanage_password=env["VMANAGE_PASSWORD"],
        vmanage_verify_ssl=_bool(env, "VMANAGE_VERIFY_SSL", False),
        vmanage_ca_cert=ca_cert,
        policy_group=env["POLICY_GROUP_NAME"].strip(),
        target_devices=_split_list(env["TARGET_DEVICES"]),
        service_vpns=_split_list(env["SERVICE_VPNS"]),
        prefix_list_name=prefix_list_name,
        custom_app_name=custom_app_name,
        app_list_name=app_list_name,
        adopt_existing=_bool(env, "ADOPT_EXISTING", False),
        traffic_policy_name=traffic_policy_name,
        restrict_to_target_sites=_bool(env, "RESTRICT_TO_TARGET_SITES", True),
        nat_fallback=_bool(env, "NAT_FALLBACK", True),
        dia_interfaces=_split_list(env.get("DIA_INTERFACES")),
        ms365_instance=instance,
        ms365_categories=categories,
        ms365_service_areas=service_areas,
        ms365_tenant=env.get("MS365_TENANT", "").strip(),
        extra_prefixes=_split_list(env.get("EXTRA_PREFIXES")),
        state_file=Path(env.get("STATE_FILE", "").strip() or "state/ms365_dia_state.json").expanduser(),
        selection_file=Path(env.get("SELECTION_FILE", "").strip() or "config/selection.json").expanduser(),
        web_host=web_host,
        web_port=web_port,
        output_dir=Path(output_value).expanduser() if output_value else None,
        deploy_timeout=_int(env, "DEPLOY_TIMEOUT", 1200, minimum=30),
        http_timeout=_int(env, "HTTP_TIMEOUT", 60, minimum=5),
    )
