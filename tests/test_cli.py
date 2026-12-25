"""Management CLI behaviour (review item P1.4 + P2.1 lazy startup).

Covers:
- P2.1: management, help and duplicate paths import nothing heavy (no aiohttp,
  no gateway.app); the server path is the only heavy importer.
- P1.4.1: missing/empty/unreadable/malformed classification, unattended exit,
  duplicate exit before setup, setup wizard, second start skips setup.
- P1.4.2: dispatch, conflicting modes, --config on either side, spaces.
- P1.4.3: add/edit wizards — discovery, manual offline entries, duplicates,
  aliases, shared-server warning, no owner-key exposure.
- P1.4.4: removal defaults No, persisted exclusion, re-registration,
  preserved server entry; offline/online/verbose/JSON listing output.
- P1.4.5: external-change detection, conflict, concurrent-editor serialization,
  interrupted write, BOM and permission preservation.
"""
from __future__ import annotations

import io
import json
import logging
import os
import stat
import subprocess
import sys

import pytest

from gateway import cli, locking
from gateway.ids import load_or_create_secret, public_id
from gateway.__main__ import (_load_or_setup, build_parser, default_config_path,
                              main)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = logging.getLogger("test-cli")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class FakeStdin:
    """Queued input lines; ``tty`` controls the interactivity decision."""

    def __init__(self, lines=(), tty=True):
        self._lines = list(lines)
        self._tty = tty

    def isatty(self):
        return self._tty

    def readline(self):
        if self._lines:
            return self._lines.pop(0) + "\n"
        return ""                      # EOF


def make_console(lines=(), tty=True):
    stdin = FakeStdin(lines, tty)
    out, err = io.StringIO(), io.StringIO()
    console = cli.Console(stdin, out, err)
    return console, stdin, out, err


def base_config(**over):
    cfg = {
        "listen": "127.0.0.1",
        "port": 18080,
        "public_read_only_port": 18085,
        "api_key": "owner-key",
        "servers": [{"name": "mf", "origin": "http://100.106.3.72:8081"}],
    }
    cfg.update(over)
    return cfg


def write_config(path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


class Args:
    """Stand-in for the parsed CLI args."""

    def __init__(self, json=False, verbose=False):
        self.json = json
        self.verbose = verbose


@pytest.fixture
def machine_lock(tmp_path, monkeypatch):
    """Redirect the machine-wide lock path into tmp_path (as in test_locking)."""
    path = tmp_path / "gateway.lock"
    monkeypatch.setattr(locking, "machine_lock_path", lambda: str(path))
    return str(path)


def _no_discovery(monkeypatch, result):
    monkeypatch.setattr(cli, "discover_models",
                        lambda origin, api_key=None, timeout=None: result)


# ---------------------------------------------------------------------------
# P2.1 · lazy startup
# ---------------------------------------------------------------------------

def test_importing_the_cli_stack_loads_no_aiohttp():
    """Importing gateway.__main__ must not pull the aiohttp/app stack."""
    code = (
        "import sys\n"
        "from gateway import __main__\n"
        "assert 'aiohttp' not in sys.modules, 'aiohttp imported'\n"
        "assert 'gateway.app' not in sys.modules, 'gateway.app imported'\n"
        "print('lazy-ok')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "lazy-ok"


def test_help_exits_zero_without_importing_app():
    code = (
        "import sys\n"
        "from gateway.__main__ import main\n"
        "try:\n"
        "    main(['--help'])\n"
        "except SystemExit as exc:\n"
        "    code = exc.code\n"
        "print('exit', code)\n"
        "print('aiohttp' in sys.modules, 'gateway.app' in sys.modules)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stderr
    assert "exit 0" in proc.stdout
    assert "False False" in proc.stdout


def test_management_command_does_not_import_app(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    code = (
        "import sys\n"
        "from gateway.__main__ import main\n"
        f"rc = main(['--list-models', '--config', {str(cfg)!r}, '--json'])\n"
        "print('rc', rc)\n"
        "print('gateway.app' in sys.modules, 'aiohttp' in sys.modules)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stderr
    assert "rc 0" in proc.stdout
    assert "False False" in proc.stdout


# ---------------------------------------------------------------------------
# P1.4.1 · first-run classification and unattended behaviour
# ---------------------------------------------------------------------------

def test_inspect_classifies_every_state(tmp_path):
    missing = tmp_path / "missing.json"
    assert cli.inspect_config(str(missing)).kind == "missing"

    empty = tmp_path / "empty.json"
    empty.write_text("   \n", encoding="utf-8")
    assert cli.inspect_config(str(empty)).kind == "empty"

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")
    assert cli.inspect_config(str(malformed)).kind == "malformed"

    invalid = tmp_path / "invalid.json"
    write_config(invalid, base_config(unknown_field=1))
    assert cli.inspect_config(str(invalid)).kind == "invalid"

    unreadable = tmp_path / "dir.json"
    unreadable.mkdir()
    assert cli.inspect_config(str(unreadable)).kind == "unreadable"

    ok = write_config(tmp_path / "ok.json", base_config())
    assert cli.inspect_config(str(ok)).kind == "ok"


def test_unattended_missing_config_exits_two_with_hint(tmp_path):
    """Closed stdin: nonzero exit naming the interactive command, no file,
    no credential generation (P1.4.1). The machine lock is isolated via
    ProgramData (V1): a live owner instance on the real %ProgramData% path
    must not flap this result into an exit 3."""
    missing = tmp_path / "nope.json"
    code = (
        "import os, sys\n"
        f"os.environ['ProgramData'] = {str(tmp_path)!r}\n"
        "from gateway.__main__ import main\n"
        f"rc = main(['--config', {str(missing)!r}])\n"
        "print('rc', rc, 'exists', os.path.exists(" + repr(str(missing)) + "))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, cwd=REPO_ROOT, stdin=subprocess.DEVNULL)
    assert "rc 2 exists False" in proc.stdout
    assert "run interactively" in proc.stderr
    assert not missing.exists()


def test_duplicate_launch_exits_three_before_setup(tmp_path, machine_lock):
    held = locking.SingleInstanceLock()
    assert held.acquire()
    missing = tmp_path / "nope.json"
    try:
        assert main(["--config", str(missing)]) == 3
    finally:
        held.release()
    assert not missing.exists()          # setup never started


def test_management_runs_while_instance_holds_lock(tmp_path, machine_lock):
    """Administrative commands are independent of the instance lock."""
    held = locking.SingleInstanceLock()
    assert held.acquire()
    cfg = write_config(tmp_path / "gateway.json", base_config())
    try:
        assert main(["--status", "--config", str(cfg)]) == 0
        assert main(["--list-models", "--config", str(cfg)]) == 0
    finally:
        held.release()


def test_duplicate_path_does_not_import_the_server_stack(tmp_path):
    """P2.1: a confirmed duplicate exits before any heavy import. In a fresh
    process (isolated lock via ProgramData), neither aiohttp nor gateway.app
    is loaded when the duplicate path exits 3."""
    missing = tmp_path / "nope.json"
    code = (
        "import os, sys\n"
        f"os.environ['ProgramData'] = {str(tmp_path)!r}\n"
        "from gateway import locking\n"
        "from gateway.__main__ import main\n"
        "lock = locking.SingleInstanceLock()\n"
        "assert lock.acquire()\n"
        f"rc = main(['--config', {str(missing)!r}])\n"
        "print('rc', rc)\n"
        "print('aiohttp' in sys.modules, 'gateway.app' in sys.modules)\n"
        "lock.release()\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, cwd=REPO_ROOT, stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stderr
    assert "rc 3" in proc.stdout
    assert "False False" in proc.stdout     # nothing heavy was imported
    assert not missing.exists()             # setup never started


def test_default_config_resolves_project_root(tmp_path, monkeypatch):
    pkg = tmp_path / "proj" / "gateway"
    pkg.mkdir(parents=True)
    fake = pkg / "__main__.py"
    fake.write_text("", encoding="utf-8")
    cfg = tmp_path / "proj" / "gateway.json"
    write_config(cfg, base_config())

    assert default_config_path(str(fake)) == str(cfg)

    # regardless of the working directory
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert default_config_path(str(fake)) == str(cfg)

    # installed package (no project-root config): cwd fallback
    cfg.unlink()
    cwd_cfg = tmp_path / "gateway.json"
    write_config(cwd_cfg, base_config())
    monkeypatch.chdir(tmp_path)
    assert default_config_path(str(fake)) == str(cwd_cfg)


def test_config_path_with_spaces_honoured(tmp_path):
    d = tmp_path / "dir with spaces"
    d.mkdir()
    cfg = write_config(d / "my config.json", base_config())
    assert main(["--status", "--config", str(cfg)]) == 0


def test_setup_wizard_writes_minimal_config(tmp_path):
    cfg = tmp_path / "gateway.json"
    # defaults for the listener, generated key, page title, stream limit,
    # no server, save
    stdin = FakeStdin(["", "", "2", "", "", "n", ""])
    config = _load_or_setup(str(cfg), stdin, LOG)
    assert config is not None
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["listen"] == "127.0.0.1"
    assert data["port"] == 8080
    # P1.7: single-port mode — the wizard never writes a public port.
    assert "public_read_only_port" not in data
    assert len(data["api_key"]) >= 32          # generated secure key
    assert data["pageTitle"] == "Strata Gateway"   # default title, written
    # Owner decision (25 December 2026): the stream limit is asked and stored
    # under the canonical key; the empty answer keeps the default 0.
    assert data["max_streams_per_client_per_server"] == 0
    assert data["servers"] == []               # zero workers allowed
    # advanced fields default from the schema: not written as placeholders
    assert "metrics_interval_seconds" not in data
    assert "history_seconds" not in data


def test_setup_wizard_page_title_written(tmp_path):
    """The setup wizard asks for the page title and writes ``pageTitle``;
    the answer is shown in the summary. A custom value is stored as typed
    (stripped); an empty answer keeps the schema default (covered by
    test_setup_wizard_writes_minimal_config)."""
    cfg = tmp_path / "gateway.json"
    # listen default, port default, generated key, custom title, limit
    # default, no server, save
    stdin = FakeStdin(["", "", "2", "  My Lab Gateway  ", "", "n", ""])
    out = io.StringIO()
    console = cli.Console(stdin, out, io.StringIO())
    outcome = cli.run_setup(console, str(cfg))
    assert outcome == "saved"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["pageTitle"] == "My Lab Gateway"     # stored stripped
    assert "pageTitle: My Lab Gateway" in out.getvalue()   # shown in summary


def test_setup_wizard_stream_limit_persisted_and_summarized(tmp_path):
    """The wizard asks the inference limit explicitly (owner decision, 25
    December 2026): a positive value is stored under the CANONICAL key and
    shown in the redacted summary; the owner key stays shown once."""
    cfg = tmp_path / "gateway.json"
    # listen default, port default, generated key, title default, limit 18,
    # no server, save
    stdin = FakeStdin(["", "", "2", "", "18", "n", ""])
    out = io.StringIO()
    console = cli.Console(stdin, out, io.StringIO())
    outcome = cli.run_setup(console, str(cfg))
    assert outcome == "saved"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["max_streams_per_client_per_server"] == 18
    assert "max_streams_per_client_per_server: 18" in out.getvalue()
    # the semantics are explained in the wizard output
    assert "0 = unlimited at the gateway" in out.getvalue()
    key = data["api_key"]
    assert out.getvalue().count(key) == 1      # key shown once, redacted in summary


def test_setup_wizard_stream_limit_rejects_bad_input(tmp_path):
    """Negative, fractional and non-numeric answers are rejected by the
    console validator and re-prompted; the first valid answer is stored."""
    cfg = tmp_path / "gateway.json"
    stdin = FakeStdin(["", "", "2", "", "-4", "1.5", "many", "7", "n", ""])
    out = io.StringIO()
    console = cli.Console(stdin, out, io.StringIO())
    outcome = cli.run_setup(console, str(cfg))
    assert outcome == "saved"
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["max_streams_per_client_per_server"] == 7
    text = out.getvalue()
    assert "must not be negative" in text       # -4 rejected
    assert text.count("whole number") == 2      # 1.5 and "many" rejected


def test_setup_wizard_8981_opens_only_8981(tmp_path):
    """P1.7 listener gate: selecting 8981 must open only 8981 — no second
    port prompt and no implicit bind. The wizard writes no public port, and
    validation never injects the old implicit 8085."""
    cfg = tmp_path / "gateway.json"
    stdin = FakeStdin(["", "8981", "2", "", "", "n", ""])   # listen, ONE port, key, title, limit default, no server, save
    config = _load_or_setup(str(cfg), stdin, LOG)
    assert config is not None
    assert config.port == 8981
    assert config.public_read_only_port is None     # no implicit 8085 bind
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["port"] == 8981
    assert "public_read_only_port" not in data


def test_setup_wizard_rejects_bad_port_and_retries(tmp_path):
    """P1.7 listener gate: an out-of-range port (80081) is rejected by the
    wizard before anything is written; the user retries with a valid port."""
    cfg = tmp_path / "gateway.json"
    stdin = FakeStdin(["", "80081", "8981", "2", "", "", "n", ""])
    config = _load_or_setup(str(cfg), stdin, LOG)
    assert config is not None
    assert config.port == 8981


def test_generated_key_displayed_once_and_redacted_in_summary(tmp_path):
    cfg = tmp_path / "gateway.json"
    stdin = FakeStdin(["", "", "2", "", "", "n", ""])
    out = io.StringIO()
    console = cli.Console(stdin, out, io.StringIO())
    # drive through run_setup directly to inspect the output
    outcome = cli.run_setup(console, str(cfg))
    assert outcome == "saved"
    key = json.loads(cfg.read_text(encoding="utf-8"))["api_key"]
    assert out.getvalue().count(key) == 1      # shown once
    assert "(generated, shown once above)" in out.getvalue()


def test_setup_cancelled_leaves_no_file(tmp_path):
    cfg = tmp_path / "gateway.json"
    stdin = FakeStdin(["", "", "2", "", "", "n", "n"])   # title + limit default, decline at save
    assert _load_or_setup(str(cfg), stdin, LOG) is None
    assert not cfg.exists()


def test_setup_with_first_server(tmp_path):
    cfg = tmp_path / "gateway.json"
    stdin = FakeStdin([
        "", "",                 # listener defaults (single port, P1.7)
        "2",                 # generated key
        "",                 # page title default
        "",                 # stream limit default
        "y",                 # add a server
        "local",             # name
        "http://127.0.0.1:8081",   # origin
        "n",                 # no env var for the backend key
        "",                 # anonymous backend key
        "",                 # confirm save
    ])
    config = _load_or_setup(str(cfg), stdin, LOG)
    assert config is not None
    assert len(config.servers) == 1
    assert config.servers[0].name == "local"
    assert config.servers[0].api_key is None      # anonymous


def test_second_start_skips_setup_and_preserves_values(tmp_path):
    cfg = tmp_path / "gateway.json"
    first = _load_or_setup(str(cfg), FakeStdin(["", "", "2", "", "", "n", ""]), LOG)
    assert first is not None
    # a closed stdin would cancel any wizard; the config must simply load
    second = _load_or_setup(str(cfg), FakeStdin([], tty=False), LOG)
    assert second is not None
    assert second.api_key == first.api_key
    assert second.port == first.port
    assert second.public_read_only_port == first.public_read_only_port


def test_setup_then_same_invocation_starts_listeners_and_reload(tmp_path,
                                                                machine_lock):
    """P1.4.1 + P1.7: after the setup wizard saves, the SAME invocation
    continues into normal startup — the single listener comes up (no
    secondary port), the admin surface answers the owner key, and the config
    watcher hot-applies an edit without any restart (the process is stopped
    only by the test)."""
    import asyncio
    import contextlib
    import socket
    import time

    import aiohttp

    import gateway.app as app_mod

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    port = free_port()
    cfg = tmp_path / "gateway.json"
    real_run = app_mod.run
    results: dict = {}

    async def run_and_probe(config, config_path=""):
        server_task = asyncio.ensure_future(real_run(config, config_path))

        # The single listener must come up from this very invocation.
        deadline = time.monotonic() + 20
        single_ok = False
        while time.monotonic() < deadline and not single_ok:
            async with aiohttp.ClientSession() as s:
                try:
                    async with s.get(f"http://127.0.0.1:{config.port}/health",
                                     timeout=aiohttp.ClientTimeout(total=1)) as r:
                        single_ok = r.status == 200
                except (aiohttp.ClientError, TimeoutError, OSError):
                    pass
            await asyncio.sleep(0.1)
        results["single"] = single_ok

        # V1: a failed server task surfaces here instead of hanging the
        # probe below — the listener never came up because startup itself
        # raised, and the exception must not be masked by a dead socket.
        if server_task.done():
            server_task.result()

        # The admin surface answers the owner key and exposes the reloader.
        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{config.port}/admin/config",
                             headers={"Authorization":
                                      f"Bearer {config.api_key}"},
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
                results["admin_config"] = await r.json()

        # Hot reload: an edit applies through the watcher, no restart.
        data = json.loads(cfg.read_text(encoding="utf-8"))
        data["history_seconds"] = 600
        cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
        reloaded = False
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            async with aiohttp.ClientSession() as s:
                try:
                    async with s.get(f"http://127.0.0.1:{config.port}/admin/config",
                                     headers={"Authorization":
                                              f"Bearer {config.api_key}"},
                                     timeout=aiohttp.ClientTimeout(total=5)) as r:
                        status = await r.json()
                    if status.get("status") == "valid" and status.get("reloads", 0) >= 1:
                        reloaded = True
                        break
                except (aiohttp.ClientError, TimeoutError, OSError):
                    pass
            await asyncio.sleep(0.2)
        results["reloaded"] = reloaded

        # Stop the server; main() must return 0 for the clean shutdown.
        server_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await server_task

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_mod, "run", run_and_probe)
    try:
        # P1.7: the wizard asks listen + ONE gateway port only.
        stdin = FakeStdin(["", str(port), "2", "", "", "n", ""])
        rc = main(["--config", str(cfg)], stdin=stdin)
    finally:
        monkeypatch.undo()

    assert rc == 0
    assert results["single"]
    assert results["admin_config"]["status"] == "valid"   # reloader is wired
    assert results["admin_config"]["reloads"] == 0        # nothing applied yet
    assert results["reloaded"]                            # the edit hot-applied
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["port"] == port                      # setup values kept
    assert "public_read_only_port" not in data       # single-port mode (P1.7)
    assert data["history_seconds"] == 600


def test_empty_file_treated_as_fresh_setup(tmp_path):
    cfg = tmp_path / "gateway.json"
    cfg.write_text("   \n", encoding="utf-8")
    config = _load_or_setup(str(cfg), FakeStdin(["", "", "2", "", "", "n", ""]), LOG)
    assert config is not None
    assert json.loads(cfg.read_text(encoding="utf-8"))["servers"] == []


def test_malformed_config_never_reset_and_retryable(tmp_path):
    cfg = tmp_path / "gateway.json"
    original = b"{invalid json"
    cfg.write_bytes(original)

    # unattended: exit 2, file untouched
    assert _load_or_setup(str(cfg), FakeStdin([], tty=False), LOG) is None
    assert cfg.read_bytes() == original

    # interactive: q quits, file untouched
    assert _load_or_setup(str(cfg), FakeStdin(["q"]), LOG) is None
    assert cfg.read_bytes() == original

    # interactive: user fixes the file, retry succeeds
    class FixOnFirstRetry(FakeStdin):
        def readline(self):
            line = super().readline()
            cfg.write_text(json.dumps(base_config()), encoding="utf-8")
            return line

    config = _load_or_setup(str(cfg), FixOnFirstRetry([""]), LOG)
    assert config is not None
    assert json.loads(cfg.read_text(encoding="utf-8"))["port"] == 18080


def test_unreadable_config_reports_without_reset(tmp_path):
    d = tmp_path / "dir.json"
    d.mkdir()
    assert _load_or_setup(str(d), FakeStdin([], tty=False), LOG) is None
    assert d.is_dir()


# ---------------------------------------------------------------------------
# P1.4.2 · dispatch rules
# ---------------------------------------------------------------------------

def test_conflicting_modes_rejected(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    assert main(["--status", "--list-models", "--config", str(cfg)]) == 2
    assert main(["--add-model", "--remove-model", "--config", str(cfg)]) == 2


def test_modifiers_without_operation_rejected(tmp_path):
    assert main(["--verbose"]) == 2
    assert main(["--json"]) == 2


def test_config_accepted_on_either_side(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    assert main(["--status", "--config", str(cfg)]) == 0
    assert main(["--config", str(cfg), "--status"]) == 0


def test_remove_model_alias_flag(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    assert build_parser().parse_args(
        ["--rm-model", "--config", str(cfg)]).remove_model is True


# ---------------------------------------------------------------------------
# P1.4.3 · add and edit wizards
# ---------------------------------------------------------------------------

def test_add_model_discovery_select_all(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    _no_discovery(monkeypatch, (["alpha", "beta"], None))
    console, _, out, _ = make_console(
        ["1",        # pick server mf
         "a",        # all models
         "", "",     # aliases: none (per model)
         "", "",     # display names: none (per model)
         "",         # enable all
         "",         # monitor all
         "",         # confirm save
         ])
    expected = cfg.read_bytes()
    outcome, code = cli.run_add_model(console, str(cfg),
                                      cli.inspect_config(str(cfg)).data,
                                      expected)
    assert (outcome, code) == ("saved", 0)
    models = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]["models"]
    assert models == [{"id": "alpha", "enabled": True, "monitor": True},
                      {"id": "beta", "enabled": True, "monitor": True}]


def test_add_model_manual_offline_entry(tmp_path, monkeypatch):
    """Discovery failure falls back to a manual entry (offline support)."""
    cfg = write_config(tmp_path / "gateway.json", base_config())
    _no_discovery(monkeypatch, (None, "connection refused"))
    console, _, out, _ = make_console(
        ["1",              # pick server mf
         "offline-model",  # manual id
         "", "", "", "", "",  # alias, display name, enable, monitor, save
         ])
    outcome, code = cli.run_add_model(console, str(cfg),
                                      cli.inspect_config(str(cfg)).data,
                                      cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    assert "Discovery failed" in out.getvalue()
    models = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]["models"]
    assert models == [{"id": "offline-model", "enabled": True, "monitor": True}]


def test_add_model_new_server_duplicate_name_retries(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config(
        servers=[{"name": "mf", "origin": "http://a:8081"},
                 {"name": "ally", "origin": "http://b:8081"}]))
    _no_discovery(monkeypatch, (["alpha"], None))
    console, _, out, _ = make_console(
        ["3",              # Add a new server
         "mf",             # name -> duplicate -> retry
         "http://c:8081",  # origin
         "n",              # no env var
         "",               # anonymous backend key
         "ally",           # name -> duplicate -> retry
         "http://b:8081",  # origin
         "n",              # no env var
         "",               # anonymous backend key
         "worker3",        # name accepted
         "http://c:8081",  # origin
         "n",              # no env var
         "",               # anonymous backend key
         "1",              # select discovered model
         "", "", "", "", "",
         ])
    outcome, code = cli.run_add_model(console, str(cfg),
                                      cli.inspect_config(str(cfg)).data,
                                      cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    names = [s["name"] for s in json.loads(cfg.read_text(encoding="utf-8"))["servers"]]
    assert names == ["mf", "ally", "worker3"]
    assert "already used" in out.getvalue()


def test_add_model_alias_collision_retries(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1", "alias": "taken"}]}]))
    _no_discovery(monkeypatch, (["m2"], None))
    console, _, out, _ = make_console(
        ["1",       # pick server mf
         "1",       # select m2
         "taken",   # collision -> retry
         "fresh",   # accepted
         "", "", "", "",
         ])
    outcome, code = cli.run_add_model(console, str(cfg),
                                      cli.inspect_config(str(cfg)).data,
                                      cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    entry = [m for m in json.loads(cfg.read_text(encoding="utf-8"))
             ["servers"][0]["models"] if m["id"] == "m2"][0]
    assert entry["alias"] == "fresh"
    assert "already used on another model" in out.getvalue()


def test_edit_model_updates_entry_and_warns_shared(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1", "alias": "old", "enabled": True,
                     "monitor": True},
                    {"id": "m2"}]}]))
    console, _, out, _ = make_console(
        ["1",       # edit mf / m1
         "",        # alias: keep current
         "",        # display name: keep current (none)
         "",        # enabled: keep current (True)
         "n",       # monitor -> False
         "",        # confirm save
         ])
    outcome, code = cli.run_edit_model(console, str(cfg),
                                       cli.inspect_config(str(cfg)).data,
                                       cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    models = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]["models"]
    assert models[0] == {"id": "m1", "alias": "old", "enabled": True,
                         "monitor": False}
    assert models[1] == {"id": "m2"}                # untouched
    assert "shared worker" in out.getvalue()        # shared-server warning
    assert "Owner key" not in out.getvalue()        # never exposed


def test_edit_creates_entry_for_default_server(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    console, _, out, _ = make_console(
        ["1",        # edit mf (all discovered models)
         "pinned",   # model id to pin
         "",         # alias none
         "",         # display name none
         "",         # enabled default yes
         "",         # monitor default yes
         "",         # confirm save
         ])
    outcome, code = cli.run_edit_model(console, str(cfg),
                                       cli.inspect_config(str(cfg)).data,
                                       cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    models = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]["models"]
    assert models == [{"id": "pinned", "enabled": True, "monitor": True}]


def test_add_model_rerun_on_existing_is_noop_entry(tmp_path, monkeypatch):
    """Re-running add on an already-enabled model leaves it unchanged."""
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1", "enabled": True, "monitor": True}]}]))
    _no_discovery(monkeypatch, (["m1"], None))
    console, _, out, _ = make_console(["1", "1", ""])
    outcome, code = cli.run_add_model(console, str(cfg),
                                      cli.inspect_config(str(cfg)).data,
                                      cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    assert "already registered" in out.getvalue()
    models = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]["models"]
    assert models == [{"id": "m1", "enabled": True, "monitor": True}]


# ---------------------------------------------------------------------------
# P1.4.4 · removal, exclusions and listing
# ---------------------------------------------------------------------------

def test_remove_defaults_to_no(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1"}, {"id": "m2"}]}]))
    before = cfg.read_bytes()
    console, _, out, _ = make_console(["1", ""])      # m1, empty -> No
    outcome, code = cli.run_remove_model(console, str(cfg),
                                         cli.inspect_config(str(cfg)).data,
                                         before)
    assert (outcome, code) == ("cancelled", 0)
    assert cfg.read_bytes() == before                 # nothing written


def test_remove_persists_exclusion_and_preserves_server(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1"}, {"id": "m2"}]}]))
    console, _, out, _ = make_console(["1", "y"])
    outcome, code = cli.run_remove_model(console, str(cfg),
                                         cli.inspect_config(str(cfg)).data,
                                         cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    server = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]
    assert server["name"] == "mf"                     # worker preserved
    assert server["models"] == [{"id": "m1", "enabled": False},
                                {"id": "m2"}]         # other model untouched


def test_remove_reregisters_excluded_model(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1", "enabled": False}]}]))
    _no_discovery(monkeypatch, (["m1", "m2"], None))
    console, _, out, _ = make_console(
        ["1",       # pick server mf
         "1",       # re-register m1
         "",        # confirm re-register: yes
         "",        # confirm save: yes
         ])
    outcome, code = cli.run_add_model(console, str(cfg),
                                      cli.inspect_config(str(cfg)).data,
                                      cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    models = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]["models"]
    assert models[0]["enabled"] is True


def test_remove_already_excluded_is_noop(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1", "enabled": False}]}]))
    before = cfg.read_bytes()
    console, _, out, _ = make_console(["1"])
    outcome, code = cli.run_remove_model(console, str(cfg),
                                         cli.inspect_config(str(cfg)).data,
                                         before)
    assert (outcome, code) == ("noop", 0)
    assert cfg.read_bytes() == before
    assert "already excluded" in out.getvalue()


def test_remove_pins_exclusion_for_default_server(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    console, _, out, _ = make_console(["1", "brand-new", "y"])
    outcome, code = cli.run_remove_model(console, str(cfg),
                                         cli.inspect_config(str(cfg)).data,
                                         cfg.read_bytes())
    assert (outcome, code) == ("saved", 0)
    server = json.loads(cfg.read_text(encoding="utf-8"))["servers"][0]
    assert server["models"] == [{"id": "brand-new", "enabled": False}]


def test_list_offline_marks_unknown_and_unavailable(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1", "alias": "a1", "enabled": False,
                     "monitor": True}]}]))
    console, _, out, _ = make_console()
    assert cli.run_list(console, str(cfg), verbose=True) == 0
    text = out.getvalue()
    assert "state: unknown" in text
    assert "metrics: unavailable" in text
    assert "excluded" in text
    expected = public_id(load_or_create_secret(str(cfg)), "mf", "m1")
    assert expected in text


def test_list_json_clean_document(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1"}]}]))
    console, _, out, _ = make_console()
    assert cli.run_list(console, str(cfg), as_json=True) == 0
    data = json.loads(out.getvalue())
    assert data["config_state"] == "ok"
    assert data["gateway_running"] is False
    row = data["models"][0]
    assert row["public_id"] == public_id(load_or_create_secret(str(cfg)), "mf", "m1")
    assert row["telemetry"] is None
    assert row["state"] == "unknown"


def test_list_missing_config_reports_without_writing(tmp_path):
    missing = tmp_path / "nope.json"
    console, _, out, _ = make_console()
    assert cli.run_list(console, str(missing)) == 0
    assert "No registered models" in out.getvalue()
    console, _, out, _ = make_console()
    assert cli.run_list(console, str(missing), as_json=True) == 0
    assert json.loads(out.getvalue())["models"] == []
    assert not missing.exists()


def test_list_online_overlay(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config(servers=[
        {"name": "mf", "origin": "http://a:8081",
         "models": [{"id": "m1"}]}]))

    def fake_probe(listen, port, path, api_key=None):
        if path == "/health":
            return {"status": "ok"}, None
        if path == "/admin/servers":
            return {"servers": [{"name": "mf", "state": "healthy",
                                 "models": [{"public_id": public_id(
                                     load_or_create_secret(str(cfg)), "mf", "m1"),
                                             "model_id": "m1",
                                             "context": 262144,
                                             "output_limit": 32768}]}]}, None
        if path == "/admin/metrics":
            return {"servers": [{"server": "mf", "live_decode_tok_s": 12.3,
                                 "live_prefill_tok_s": 45.6,
                                 "metrics_missing": False}]}, None
        return None, "no route"

    monkeypatch.setattr(cli, "probe_gateway", fake_probe)
    console, _, out, _ = make_console()
    assert cli.run_list(console, str(cfg), verbose=True) == 0
    text = out.getvalue()
    assert "gateway running" in text
    assert "healthy" in text
    assert "context: 262144" in text
    assert "decode: 12.3 tok/s" in text


def test_list_invalid_config_exit_two(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config(unknown_field=1))
    console, _, _, err = make_console()
    assert cli.run_list(console, str(cfg)) == 2
    assert "unknown top-level keys" in err.getvalue()


# ---------------------------------------------------------------------------
# P1.4.5 · persistence
# ---------------------------------------------------------------------------

def test_save_detects_external_change_and_merges(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    expected = cfg.read_bytes()

    # an external editor adds a model while the wizard was open
    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["servers"][0].setdefault("models", []).append({"id": "external"})
    cfg.write_text(json.dumps(data), encoding="utf-8")

    console, _, out, _ = make_console()

    def mutate(fresh):
        fresh["servers"][0].setdefault("models", []).append({"id": "mine"})

    outcome, code, message = cli.save_document(console, str(cfg), mutate,
                                               expected, retries=1)
    assert (outcome, code) == ("saved", 0)
    assert "changed while you were answering" in out.getvalue()
    models = [m["id"] for m in json.loads(cfg.read_text(encoding="utf-8"))
              ["servers"][0]["models"]]
    assert models == ["external", "mine"]             # both edits survive


def test_save_conflict_when_target_deleted(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    expected = cfg.read_bytes()

    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["servers"] = []                              # server removed externally
    cfg.write_text(json.dumps(data), encoding="utf-8")

    console, _, out, _ = make_console()

    def mutate(fresh):
        server = cli._server_by_name(fresh, "mf")
        if server is None:
            raise cli.ConflictError("server 'mf' changed or disappeared")
        server.setdefault("models", []).append({"id": "m"})

    with pytest.raises(cli.ConflictError):
        cli.save_document(console, str(cfg), mutate, expected, retries=1)


def test_concurrent_editors_serialized(tmp_path):
    """A second save waits for the write lock; when it stays busy it is
    rejected with a retry hint (no silent fallback)."""
    cfg = write_config(tmp_path / "gateway.json", base_config())
    expected = cfg.read_bytes()
    holder = cli.ConfigWriteLock(str(cfg))
    assert holder.acquire()
    try:
        console, _, out, _ = make_console()
        outcome, code, message = cli.save_document(
            console, str(cfg),
            lambda d: d["servers"][0].setdefault("models", []).append({"id": "m"}),
            expected, retries=2, retry_delay=0.05)
        assert outcome == "rejected"
        assert code == 1
        assert "held by another management command" in message
    finally:
        holder.release()
    # after release the same save succeeds
    outcome, code, _ = cli.save_document(
        console, str(cfg),
        lambda d: d["servers"][0].setdefault("models", []).append({"id": "m"}),
        cfg.read_bytes(), retries=1)
    assert (outcome, code) == ("saved", 0)


def test_interrupted_write_preserves_original(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    original = cfg.read_bytes()

    def boom(*args):
        raise OSError("disk on fire")

    monkeypatch.setattr(cli.os, "replace", boom)
    with pytest.raises(OSError):
        cli._atomic_write(str(cfg), {"patched": True}, original)
    assert cfg.read_bytes() == original               # original intact
    assert not list(tmp_path.glob(".gateway-*.tmp"))  # no temp left behind


def test_save_preserves_bom_and_permissions(tmp_path):
    cfg = tmp_path / "gateway.json"
    raw = b"\xef\xbb\xbf" + json.dumps(base_config()).encode("utf-8")
    cfg.write_bytes(raw)
    os.chmod(cfg, 0o444)
    expected = cfg.read_bytes()

    console, _, out, _ = make_console()
    outcome, code, _ = cli.save_document(
        console, str(cfg), lambda d: d.__setitem__("api_key", "rotated"),
        expected, retries=1)
    assert (outcome, code) == ("saved", 0)
    new = cfg.read_bytes()
    assert new[:3] == b"\xef\xbb\xbf"                 # BOM preserved
    assert json.loads(new.decode("utf-8-sig"))["api_key"] == "rotated"
    assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o444  # permissions preserved


# ---------------------------------------------------------------------------
# P1.4.1 · first-run management flows
# ---------------------------------------------------------------------------

def test_add_model_missing_config_runs_setup_then_registers(tmp_path, machine_lock,
                                                             monkeypatch,
                                                             capsys):
    """Setup + one registration, no server started, no instance lock taken.
    The machine lock is isolated via the fixture (V1): the final probe must
    not contend with a live owner instance on the real %ProgramData% path."""
    cfg = tmp_path / "gateway.json"
    _no_discovery(monkeypatch, (None, "connection refused"))
    stdin = FakeStdin([
        "",                   # confirm: run setup first (default yes)
        "", "",               # listener defaults (single port, P1.7)
        "2",                  # generated key
        "",                   # page title default
        "",                   # stream limit default
        "n",                  # no first server during setup
        "",                   # confirm save setup
        "1",                  # add-model: Add a new server
        "local",              # name
        "http://127.0.0.1:9",  # origin (unreachable -> manual entry)
        "n",                  # no env var
        "",                   # anonymous backend key
        "model-x",            # manual model id
        "",                   # alias none
        "",                   # display name none
        "",                   # enable yes
        "",                   # monitor yes
        "",                   # confirm save
    ])
    rc = cli.run_management("add_model", Args(), str(cfg), stdin=stdin)
    assert rc == 0
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["servers"][0]["name"] == "local"
    assert data["servers"][0]["models"] == [
        {"id": "model-x", "enabled": True, "monitor": True}]
    assert "unverified" in capsys.readouterr().out   # no gateway running

    # management never took the instance lock
    probe = locking.SingleInstanceLock()
    assert probe.acquire()
    probe.release()


def test_unattended_add_model_missing_config_exit_two(tmp_path):
    cfg = tmp_path / "nope.json"
    rc = cli.run_management("add_model", Args(), str(cfg),
                            stdin=FakeStdin([], tty=False))
    assert rc == 2
    assert not cfg.exists()


def test_edit_remove_missing_config_report_without_writing(tmp_path):
    missing = tmp_path / "nope.json"
    assert cli.run_management("edit_model", Args(), str(missing),
                              stdin=FakeStdin([], tty=False)) == 0
    assert cli.run_management("remove_model", Args(), str(missing),
                              stdin=FakeStdin([], tty=False)) == 0
    assert not missing.exists()


def test_menu_offers_setup_when_missing(tmp_path):
    cfg = tmp_path / "gateway.json"
    # decline setup
    rc = cli.run_management("models", Args(), str(cfg),
                            stdin=FakeStdin(["n"]))
    assert rc == 0
    assert not cfg.exists()

    # accept setup, list, quit
    rc = cli.run_management(
        "models", Args(), str(cfg),
        stdin=FakeStdin(["y", "", "", "2", "", "", "n", "", "0", "4"]))
    assert rc == 0
    assert cfg.exists()


def test_menu_unattended_missing_config_exit_two(tmp_path):
    cfg = tmp_path / "nope.json"
    rc = cli.run_management("models", Args(), str(cfg),
                            stdin=FakeStdin([], tty=False))
    assert rc == 2


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

def test_status_offline(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    console, _, out, _ = make_console()
    assert cli.run_status(console, str(cfg)) == 0
    text = out.getvalue()
    assert "[ok]" in text
    assert "not running" in text


def test_status_missing_config(tmp_path):
    console, _, out, _ = make_console()
    assert cli.run_status(console, str(tmp_path / "nope.json")) == 0
    assert "[missing]" in out.getvalue()


def test_status_json(tmp_path):
    cfg = write_config(tmp_path / "gateway.json", base_config())
    console, _, out, _ = make_console()
    assert cli.run_status(console, str(cfg), as_json=True) == 0
    data = json.loads(out.getvalue())
    assert data["config_state"] == "ok"
    assert data["gateway_running"] is False
    assert data["port"] == 18080


def test_status_running_with_reload(tmp_path, monkeypatch):
    cfg = write_config(tmp_path / "gateway.json", base_config())

    def fake_probe(listen, port, path, api_key=None):
        if path == "/health":
            return {"status": "ok"}, None
        if path == "/admin/config":
            return {"status": "valid", "reloads": 3, "failures": 0,
                    "apply_failures": 0}, None
        return None, "no route"

    monkeypatch.setattr(cli, "probe_gateway", fake_probe)
    console, _, out, _ = make_console()
    assert cli.run_status(console, str(cfg)) == 0
    text = out.getvalue()
    assert "running (health OK)" in text
    assert "reloads=3" in text