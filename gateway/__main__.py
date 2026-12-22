"""Command-line entry point.

    python -m gateway --config gateway.json            run the gateway
    python -m gateway --status                         config + gateway status
    python -m gateway --models                         interactive model menu
    python -m gateway --list-models [--verbose] [--json]
    python -m gateway --add-model | --edit-model | --remove-model (--rm-model)

The plan targets ``strata gateway --config gateway.json`` once the subcommand
is registered in Strata's CLI; until then this module is the process. Config
comes only from the file (no environment or CLI overrides of ``api_key``).

Lazy startup (P2.1): the CLI is parsed before anything heavy is imported.
Management commands never take the instance lock, never start listeners or
watchers and never import the aiohttp stack (they use urllib). The server
path imports gateway.app only after the lock is held and the config is
available — a missing config in an interactive terminal opens the setup
wizard first (P1.4.1); an unattended run exits nonzero with the interactive
command instead of prompting.

The default config resolves against the project root regardless of the
working directory; explicit --config paths (relative or absolute, including
spaces) are honored unchanged.

Exit codes: 0 normal stop / successful management, 2 config or usage error,
3 another instance already running, 4 the lock could not be established,
1 a management operation failed (busy write lock, write conflict).
"""
from __future__ import annotations

import argparse
import os
import sys

from .config import ConfigError, load_config
from .locking import LockError, SingleInstanceLock

#: The operation modes, mutually exclusive (P1.4.2: conflicting modes rejected).
_OPERATIONS = ("status", "models", "list_models", "add_model",
                "edit_model", "remove_model")


def default_config_path(package_file=None) -> str:
    """Resolve the default config against the project root, regardless of the
    working directory: the package's parent directory is the project root of
    a source checkout. An installed package has no project root, so the
    working directory stays as the fallback."""
    package_file = package_file or __file__
    root = os.path.dirname(os.path.dirname(os.path.abspath(package_file)))
    candidate = os.path.join(root, "gateway.json")
    if os.path.exists(candidate):
        return candidate
    return os.path.join(os.getcwd(), "gateway.json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="strata-gateway",
        description="Unify multiple Strata servers into one OpenAI-compatible endpoint",
    )
    parser.add_argument("--config", default=None, metavar="PATH",
                        help="path to gateway.json (default: the project "
                             "root's gateway.json)")
    parser.add_argument("--log-level", default="INFO",
                        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                        help="logging level (default: INFO)")
    ops = parser.add_argument_group("operations (pick one)")
    ops.add_argument("--status", action="store_true",
                     help="show config and gateway status (starts nothing)")
    ops.add_argument("--models", action="store_true",
                     help="interactive model management menu")
    ops.add_argument("--list-models", action="store_true", dest="list_models",
                     help="list registered models (starts nothing)")
    ops.add_argument("--add-model", action="store_true", dest="add_model",
                     help="register a model (wizard; runs setup first if the "
                          "config is missing, without starting the server)")
    ops.add_argument("--edit-model", action="store_true", dest="edit_model",
                     help="edit a model entry: alias, enabled, monitor (wizard)")
    ops.add_argument("--remove-model", "--rm-model", action="store_true",
                     dest="remove_model",
                     help="exclude a model (persisted across rediscovery)")
    parser.add_argument("--verbose", action="store_true",
                        help="more detail in listing output")
    parser.add_argument("--json", action="store_true",
                        help="clean JSON output for listing and status")
    return parser


def main(argv=None, stdin=None) -> int:
    args = build_parser().parse_args(argv)
    chosen = [name for name in _OPERATIONS if getattr(args, name)]
    if len(chosen) > 1:
        print("gateway: conflicting modes: "
              + ", ".join("--" + name.replace("_", "-") for name in chosen)
              + "; pick one operation", file=sys.stderr)
        return 2
    operation = chosen[0] if chosen else None
    if operation is None and (args.verbose or args.json):
        print("gateway: --verbose/--json apply to --list-models, --models "
              "and --status", file=sys.stderr)
        return 2

    config_path = args.config or default_config_path()

    if operation is not None:
        from . import cli                      # stdlib-only management stack
        return cli.run_management(operation, args, config_path, stdin=stdin)

    return _run_server(args, config_path, stdin)


def _run_server(args, config_path, stdin) -> int:
    import asyncio
    import logging

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("gateway")

    # Machine-wide single instance. Acquired before any component starts and
    # before the config is looked at, so no config path or working directory
    # bypasses it — and a confirmed duplicate exits cleanly before any setup
    # (P1.4.1). No silent fallback: a LockError is reported and we exit.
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
        config = _load_or_setup(config_path, stdin, log)
        if config is None:
            return 2

        if config.public_read_only_port is None:
            log.info("loaded %s: %d server(s), single-port :%d "
                     "(public monitoring + authenticated admin)",
                     config.source_path or config_path, len(config.servers),
                     config.port)
        else:
            log.info("loaded %s: %d server(s), private :%d, public :%d",
                     config.source_path or config_path, len(config.servers),
                     config.port, config.public_read_only_port)
        from .app import run                   # heavy import only on this path
        try:
            asyncio.run(run(config, config_path))
        except KeyboardInterrupt:
            log.info("interrupted; shutting down")
        return 0
    finally:
        instance.release()


def _load_or_setup(config_path, stdin, log):
    """Load the config, running the interactive setup wizard first when the
    file is missing (P1.4.1). Malformed/invalid files are never reset: the
    diagnostics are shown and an interactive user may retry after editing."""
    try:
        return load_config(config_path)
    except ConfigError:
        pass

    from . import cli
    state = cli.inspect_config(config_path)
    console = cli.Console(stdin)

    if state.kind in ("missing", "empty"):
        if not console.interactive:
            print(f"gateway: no configuration found at {config_path}; run "
                  "interactively to set up:\n"
                  "  strata-gateway   (or: python -m gateway)",
                  file=sys.stderr)
            return None
        console.note(f"No {config_path} found - starting setup.")
        try:
            outcome = cli.run_setup(console, config_path)
        except cli.ConflictError as exc:
            console.fail(f"gateway: {exc}")
            return None
        except cli.Cancelled:
            if console.eof_seen:
                # An unattended run (closed stdin) must not prompt or
                # generate credentials: point at the interactive command.
                print(f"gateway: {config_path} is missing; run interactively "
                      "to set up:\n"
                      "  strata-gateway   (or: python -m gateway)",
                      file=sys.stderr)
            else:
                console.note("cancelled; nothing was written.")
            return None
        if outcome != "saved":
            return None
        try:
            return load_config(config_path)
        except ConfigError as exc:
            print(f"gateway: {exc}", file=sys.stderr)
            return None

    # unreadable / malformed / invalid: show actionable diagnostics, allow retry
    if not console.interactive:
        print(f"gateway: {state.error}", file=sys.stderr)
        return None
    try:
        while True:
            console.note(f"gateway: {state.error}")
            console.note("Fix the file in an editor, then press Enter to retry "
                         "(q to quit). The file is never rewritten automatically.")
            line = console.line_prompt("retry (Enter) / quit (q): ").lower()
            if line == "q":
                return None
            try:
                return load_config(config_path)
            except ConfigError as exc:
                console.note(f"gateway: {exc}")
                continue
    except cli.Cancelled:
        console.note("cancelled; nothing was written.")
        return None


if __name__ == "__main__":
    sys.exit(main())