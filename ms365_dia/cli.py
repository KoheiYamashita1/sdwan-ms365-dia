"""Command line entry point: `python -m ms365_dia [--env-file .env] [--dry-run] [--force]`."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_environment, load_settings
from .runner import EXIT_CONFIG, EXIT_FAILED, EXIT_OK, Busy, execute_sync
from .sdwan import SdwanError
from .selection import SelectionError
from .vmanage import VManageError
from .web import serve


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ms365_dia",
        description="Keep an MS365 data-prefix and its NAT DIA traffic policy current in an SD-WAN policy group.",
    )
    parser.add_argument("--env-file", type=Path, default=None,
                        help="settings file (default: .env in the current directory, if present)")
    parser.add_argument("--dry-run", action="store_true", help="show what would change without writing")
    parser.add_argument("--force", action="store_true", help="refetch Microsoft data and redeploy")
    parser.add_argument("--web", action="store_true",
                        help="start the local web UI for choosing what to take from Microsoft")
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

    if args.web:
        return serve(settings)

    try:
        execute_sync(settings, dry_run=args.dry_run, force=args.force)
    except Busy:
        log.warning("another run is in progress; skipping")
        return EXIT_OK
    except SelectionError as exc:
        log.error("selection error: %s", exc)
        return EXIT_CONFIG
    except (SdwanError, VManageError, ValueError, OSError) as exc:
        log.error("%s", exc)
        body = getattr(exc, "body", "")
        if body:
            log.error("response: %s", body[:2000])
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
