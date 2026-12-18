"""Command line entry point: `python -m ms365_dia [--env-file .env] [--dry-run] [--force]`."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_environment, load_settings
from .runner import EXIT_CONFIG, EXIT_FAILED, EXIT_OK, Busy, discover_and_save, execute_sync, fetch_and_save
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
    parser.add_argument("--force", action="store_true", help="redeploy even if nothing changed")
    parser.add_argument("--web", action="store_true",
                        help="start the local web UI (setup, selection, run now, schedule)")
    parser.add_argument("--source", default="live",
                        help="Microsoft 365 data for the sync: live (fetch now, default), latest (newest saved "
                             "snapshot), or a snapshot id")
    parser.add_argument("--fetch-only", action="store_true",
                        help="only fetch Microsoft 365 data and save it as a snapshot (no SD-WAN Manager access)")
    parser.add_argument("--discover", action="store_true",
                        help="only collect policy groups, devices, and policies from SD-WAN Manager")
    parser.add_argument("--trigger", default="cli", choices=("cli", "schedule"), help=argparse.SUPPRESS)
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
    if env_file is None and (args.web or Path(".env").is_file()):
        env_file = Path(".env")
    if args.web:
        # The web UI starts without a complete configuration; its setup page writes .env.
        try:
            return serve(env_file.resolve())
        except ConfigError as exc:
            log.error("configuration error: %s", exc)
            return EXIT_CONFIG

    if args.fetch_only or args.discover:
        try:
            env = load_environment(env_file)
            if args.fetch_only:
                fetch_and_save(env, trigger=args.trigger)
            if args.discover:
                discover_and_save(env, trigger=args.trigger)
        except ConfigError as exc:
            log.error("configuration error: %s", exc)
            return EXIT_CONFIG
        except (SdwanError, VManageError, ValueError, OSError) as exc:
            log.error("%s", exc)
            return EXIT_FAILED
        return EXIT_OK

    try:
        settings = load_settings(load_environment(env_file))
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return EXIT_CONFIG

    try:
        execute_sync(settings, dry_run=args.dry_run, force=args.force, trigger=args.trigger,
                     source=args.source, reload=lambda: load_settings(load_environment(env_file)))
    except Busy:
        log.warning("another run is in progress; skipping")
        return EXIT_OK
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return EXIT_CONFIG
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
