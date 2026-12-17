"""Command-line entry point.

    python -m gateway --config gateway.json

The plan targets ``strata gateway --config gateway.json`` once the subcommand
is registered in Strata's CLI; until then this module is the process. Config
comes only from the file (no environment or CLI overrides of ``api_key``).
Ctrl+C stops the gateway cleanly; loaded backend models are untouched because
the gateway runs independently of inference.

Single instance: the server process takes the machine-wide native lock before
loading anything, so a second instance cannot start with a different config
path, from another directory, or under another account. Exit codes:
0 normal stop, 2 config error, 3 another instance already running,
4 the lock itself could not be established (permissions/filesystem).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .app import run
from .config import ConfigError, load_config
from .locking import LockError, SingleInstanceLock


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="strata-gateway",
        description="OpenAI-compatible gateway in front of Strata servers",
    )
    parser.add_argument("--config", default="gateway.json",
                        help="path to gateway.json (default: ./gateway.json)")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="logging level (default: INFO)")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("gateway")

    # Machine-wide single instance. Acquired before any component starts and
    # before config loading, so no config path or working directory bypasses
    # it. No silent fallback: a LockError is reported and we exit.
    instance = SingleInstanceLock()
    try:
        acquired = instance.acquire()
    except LockError as exc:
        print(f"gateway: {exc}", file=sys.stderr)
        return 4
    if not acquired:
        print(f"gateway: another instance is already running "
              f"(lock: {instance.path})", file=sys.stderr)
        return 3

    try:
        try:
            config = load_config(args.config)
        except ConfigError as exc:
            print(f"gateway: {exc}", file=sys.stderr)
            return 2

        log.info("loaded %s: %d server(s), private :%d, public :%d",
                 config.source_path or args.config, len(config.servers),
                 config.port, config.public_read_only_port)
        try:
            asyncio.run(run(config, args.config))
        except KeyboardInterrupt:
            log.info("interrupted; shutting down")
        return 0
    finally:
        instance.release()


if __name__ == "__main__":
    sys.exit(main())