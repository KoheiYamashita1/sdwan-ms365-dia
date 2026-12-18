"""Command line entry point: `python -m ms365_dia [--env-file .env] [--dry-run] [--force]`."""

from __future__ import annotations

import argparse
import fcntl
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_environment, load_settings
from .ms365 import Ms365Client
from .sdwan import SdwanApi, SdwanError
from .sync import StateStore, run_sync
from .vmanage import VManageClient, VManageError

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ms365_dia",
        description="Keep an MS365 data-prefix and its NAT DIA traffic policy current in an SD-WAN policy group.",
    )
    parser.add_argument("--env-file", type=Path, default=None,
                        help="settings file (default: .env in the current directory, if present)")
    parser.add_argument("--dry-run", action="store_true", help="show what would change without writing")
    parser.add_argument("--force", action="store_true", help="refetch Microsoft data and redeploy")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("ms365_dia")

    env_file = args.env_file
    if env_file is None and Path(".env").is_file():
        env_file = Path(".env")
    try:
        settings = load_settings(load_environment(env_file))
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return EXIT_CONFIG

    settings.state_file.parent.mkdir(parents=True, exist_ok=True)
    lock = settings.state_file.with_suffix(".lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("another run is in progress; skipping")
        return EXIT_OK

    client = VManageClient(
        settings.vmanage_url, settings.vmanage_username, settings.vmanage_password,
        verify_ssl=settings.vmanage_verify_ssl, ca_cert=settings.vmanage_ca_cert,
        timeout=settings.http_timeout,
    )
    try:
        client.login()
    except VManageError as exc:
        log.error("%s", exc)
        return EXIT_FAILED

    def ms_factory(client_request_id: str) -> Ms365Client:
        return Ms365Client(settings.ms365_instance, client_request_id, timeout=settings.http_timeout)

    try:
        run_sync(settings, SdwanApi(client), ms_factory, StateStore(settings.state_file),
                 dry_run=args.dry_run, force=args.force)
    except (SdwanError, VManageError, ValueError, OSError) as exc:
        log.error("%s", exc)
        body = getattr(exc, "body", "")
        if body:
            log.error("response: %s", body[:2000])
        return EXIT_FAILED
    finally:
        client.logout()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
