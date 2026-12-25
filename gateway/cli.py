"""Management CLI: status, listing and model registration without a server.

Commands (review item P1.4): --status, --models (interactive menu),
--list-models, --add-model, --edit-model, --remove-model/--rm-model, with
--verbose and --json modifiers for listing and status.

Rules implemented here:

- Management never takes the instance lock, never starts listeners or
  watchers and never imports the aiohttp stack; HTTP probes use urllib.
- Writes to gateway.json are serialized by ConfigWriteLock, taken only during
  the save. Inside the lock the file is re-read, external changes made while
  the wizard was open are detected, the mutation is applied to the fresh
  document, the COMPLETE candidate is validated, and the file is atomically
  replaced from the same directory in its original encoding and permission
  bits. Unrelated fields are never touched.
- User feedback distinguishes saved / activated / unverified / rejected
  (P1.4.5): the running gateway's reload status is polled after a save to
  confirm activation; without a running gateway the change is "unverified".
- The owner key is editable only during setup; the add/edit/remove wizards
  never expose it (P1.4.3).
- Removal persists an exclusion (``enabled: false``) across rediscovery,
  re-registration re-enables, and the server entry (shared worker, model
  files) is preserved (P1.4.4).
"""
from __future__ import annotations

import json
import os
import secrets
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request

from .config import (ConfigError, DEFAULTS, _ENV_NAME, _SAFE_NAME,
                     _normalize_origin, detect_encoding, read_config_data,
                     validate_config)
from .ids import load_or_create_secret, public_id
from .locking import ConfigWriteLock, LockError

PROBE_TIMEOUT_S = 2.0
DISCOVERY_TIMEOUT_S = 5.0
ACTIVATION_WAIT_S = 4.0
SAVE_RETRY_ATTEMPTS = 10
SAVE_RETRY_DELAY_S = 0.25


# ---------------------------------------------------------------------------
# errors and console
# ---------------------------------------------------------------------------

class Cancelled(Exception):
    """The user cancelled (EOF or an explicit cancel answer); nothing written."""


class ConflictError(Exception):
    """The document changed under the wizard; the mutation no longer applies."""


class ConfigState:
    """Outcome of inspecting the config file (P1.4.1 classification)."""

    __slots__ = ("kind", "data", "error")

    def __init__(self, kind, data=None, error=None):
        self.kind = kind          # ok | missing | empty | unreadable |
        self.data = data          # malformed | invalid
        self.error = error


def inspect_config(path) -> ConfigState:
    """Classify the config file without mutating it: missing, empty,
    unreadable, malformed (JSON/duplicate keys) or invalid (schema)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return ConfigState("missing", None, f"{path} does not exist")
    except OSError as exc:
        return ConfigState("unreadable", None, f"cannot read {path}: {exc}")
    if not raw.strip():
        return ConfigState("empty", None, f"{path} is empty")
    try:
        data = read_config_data(path)
    except ConfigError as exc:
        return ConfigState("malformed", None, str(exc))
    try:
        validate_config(data)
    except ConfigError as exc:
        return ConfigState("invalid", data, str(exc))
    return ConfigState("ok", data, None)


class Console:
    """Interactive I/O with an injectable stdin so tests can drive wizards.

    ``interactive`` is True only when stdin is a terminal; a closed or piped
    stdin makes every wizard run unattended (P1.4.1: missing config with
    closed stdin exits nonzero without prompting or generating credentials).
    """

    def __init__(self, stdin=None, stdout=None, stderr=None):
        self._stdin = stdin if stdin is not None else sys.stdin
        self._stdout = stdout if stdout is not None else sys.stdout
        self._stderr = stderr if stderr is not None else sys.stderr
        self.eof_seen = False       # an input stream ended without a line

    @property
    def interactive(self) -> bool:
        try:
            return bool(self._stdin is not None and self._stdin.isatty())
        except (ValueError, AttributeError):
            return False

    def note(self, text: str) -> None:
        self._stdout.write(text + "\n")

    def fail(self, text: str) -> None:
        self._stderr.write(text + "\n")

    def line_prompt(self, prompt: str) -> str:
        """Public single-line prompt; EOF or a closed stream cancels."""
        return self._prompt(prompt)

    def _prompt(self, text: str) -> str:
        """Write a prompt and read one line; EOF or a closed stream cancels."""
        self._stdout.write(text)
        self._stdout.flush()
        try:
            line = self._stdin.readline()
        except ValueError:               # closed stream
            self.eof_seen = True
            raise Cancelled
        if line == "":
            self.eof_seen = True
            raise Cancelled              # EOF
        return line.strip()

    def ask(self, prompt: str, default=None, validate=None, required=False):
        """One question with retry. Empty input takes ``default`` (or None for
        optional fields); ``required`` fields reject empty input; ``validate``
        retries on bad input."""
        suffix = f" [{default}]" if default not in (None, "") else ""
        while True:
            line = self._prompt(f"{prompt}{suffix}: ")
            if not line:
                if default is not None:
                    # the default itself must satisfy the validator too
                    return validate(default) if validate else default
                if not required:
                    return None
                self.note("  (required)")
                continue
            if validate is not None:
                try:
                    return validate(line)
                except (ValueError, ConfigError) as exc:
                    self.note(f"  {exc}")
                    continue
            return line

    def ask_secret(self, prompt: str) -> str:
        """Masked input on a real terminal; a plain read otherwise (and for
        an injected stdin, so tests never hit the console API). The key lands
        only in the config file, never in any other saved state."""
        if self.interactive and self._stdin is sys.stdin:
            import getpass
            try:
                return getpass.getpass(f"{prompt}: ").strip()
            except Exception:
                pass
        return self._prompt(f"{prompt}: ")

    def confirm(self, prompt: str, default: bool) -> bool:
        mark = "Y/n" if default else "y/N"
        while True:
            line = self._prompt(f"{prompt} [{mark}]: ").lower()
            if not line:
                return default
            if line in ("y", "yes"):
                return True
            if line in ("n", "no"):
                return False
            self.note("  answer y or n")

    def menu(self, prompt: str, options) -> int:
        """Numbered menu; returns the chosen index, 'q' cancels."""
        while True:
            self.note(prompt)
            for i, opt in enumerate(options, 1):
                self.note(f"  {i}) {opt}")
            line = self._prompt("choose: ").lower()
            if line in ("q", "quit", "exit"):
                raise Cancelled
            if line.isdigit() and 1 <= int(line) <= len(options):
                return int(line) - 1
            self.note(f"  choose 1-{len(options)} (q to cancel)")


# ---------------------------------------------------------------------------
# validators reused by the wizards
# ---------------------------------------------------------------------------

def _port_validator(text):
    try:
        value = int(text)
    except ValueError:
        raise ValueError(f"port must be an integer, got {text!r}")
    if not (1 <= value <= 65535):
        raise ValueError(f"port out of range: {value}")
    return value


def _listen_validator(text):
    text = text.strip()
    if not text:
        raise ValueError("listen address must not be empty")
    return text.lower()


def _name_validator(text):
    if not _SAFE_NAME.match(text):
        raise ValueError(f"name must match {_SAFE_NAME.pattern}, got {text!r}")
    return text


def _alias_validator(text):
    if not _SAFE_NAME.match(text):
        raise ValueError(f"alias must match {_SAFE_NAME.pattern}, got {text!r}")
    return text


def _display_name_validator(text):
    """P1.13: an explicitly approved human-readable public label. Any
    non-empty string is accepted (it is a display value, not a routing key);
    the registry enforces infrastructure-safety at publication."""
    text = text.strip()
    if not text:
        raise ValueError("display name must not be empty")
    return text


def _env_name_validator(text):
    if not _ENV_NAME.match(text):
        raise ValueError(f"not a valid variable name: {text!r}")
    return text


def _origin_validator(text):
    return _normalize_origin(text, "origin")    # raises ConfigError naming the field


def _page_title_validator(text):
    text = text.strip()
    if not text:
        raise ValueError("page title must not be empty")
    return text


def _stream_limit_validator(text):
    """Inference cap per client per server: a non-negative whole number.
    Zero means unlimited at the gateway (Strata Serve owns admission).
    Booleans, fractions and other non-numbers are rejected; the empty-input
    default path also reaches this validator with the int ``0``."""
    if isinstance(text, bool):
        raise ValueError(f"must be a whole number, got {text!r}")
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise ValueError(f"must be a whole number, got {text!r}")
    if value < 0:
        raise ValueError(f"must not be negative, got {value}")
    return value


# ---------------------------------------------------------------------------
# HTTP probes (stdlib only — management never imports aiohttp)
# ---------------------------------------------------------------------------

def _http_json(url, headers=None, timeout=PROBE_TIMEOUT_S):
    """GET url; returns (data, None) on success or (None, error) otherwise."""
    req = urllib.request.Request(url, headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, str(getattr(exc, "reason", exc) or exc)
    try:
        return json.loads(body.decode("utf-8")), None
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, "invalid JSON response"


def _probe_host(listen) -> str:
    host = (listen or "").strip()
    if host in ("", "0.0.0.0", "*", "::"):
        return "127.0.0.1"
    return host


def probe_gateway(listen, port, path, api_key=None):
    """Probe one endpoint of the private listener; (data, None) or (None, err)."""
    base = f"http://{_probe_host(listen)}:{port}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return _http_json(base + path, headers=headers)


def discover_models(origin, api_key=None, timeout=DISCOVERY_TIMEOUT_S):
    """GET {origin}/v1/models; returns (ids, None) or (None, error)."""
    data, err = _http_json(origin.rstrip("/") + "/v1/models",
                           headers={"Authorization": f"Bearer {api_key}"}
                           if api_key else {}, timeout=timeout)
    if err:
        return None, err
    ids = []
    for entry in (data or {}).get("data", []):
        if isinstance(entry, dict) and entry.get("id"):
            ids.append(str(entry["id"]))
    return ids, None


def _server_key(entry, env=None) -> str | None:
    """The backend key a raw server entry carries (inline or via env name)."""
    env = os.environ if env is None else env
    if entry.get("api_key_env"):
        return env.get(entry["api_key_env"]) or None
    return (entry.get("api_key") or "").strip() or None


# ---------------------------------------------------------------------------
# persistence (P1.4.5)
# ---------------------------------------------------------------------------

def _read_raw(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _atomic_write(path, data, previous_raw):
    """Atomically replace ``path`` from the same directory, keeping the
    original encoding (BOM preservation) and permission bits. Windows
    refuses to replace a read-only target, so its write bit is cleared for
    the replace and the original mode is restored afterwards."""
    encoding = detect_encoding(previous_raw) if previous_raw else "utf-8"
    raw = (json.dumps(data, indent=2, ensure_ascii=True) + "\n").encode(encoding)
    directory = os.path.dirname(os.path.abspath(path)) or "."
    original_mode = None
    if previous_raw is not None:
        try:
            original_mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            original_mode = None

    fd, tmp = tempfile.mkstemp(prefix=".gateway-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if original_mode is not None and not (original_mode & 0o200):
            try:
                os.chmod(path, original_mode | stat.S_IWUSR)
            except OSError:
                pass
        os.replace(tmp, path)
        if original_mode is not None:
            try:
                os.chmod(path, original_mode)      # permissions preserved
            except OSError:
                pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_document(console, path, mutate, expected_raw, retries=SAVE_RETRY_ATTEMPTS,
                  retry_delay=SAVE_RETRY_DELAY_S):
    """Persist one mutation under ConfigWriteLock (the lock is held only for
    the save, never while waiting for user input).

    ``expected_raw`` is the file content observed before the wizard ran. Under
    the lock the file is re-read; external changes are detected, the mutation
    is re-applied to the fresh document (ConflictError when its target is
    gone), the complete candidate is validated, and the file is replaced
    atomically. Returns (outcome, code, message) with outcome saved/rejected.
    """
    lock = ConfigWriteLock(path)
    acquired = False
    for _ in range(max(1, retries)):
        try:
            if lock.acquire():
                acquired = True
                break
            time.sleep(retry_delay)
        except LockError as exc:
            return "rejected", 1, str(exc)
    if not acquired:
        return ("rejected", 1,
                f"{path}.lock is held by another management command; "
                "retry the operation")

    try:
        current_raw = _read_raw(path)
        if expected_raw is None:
            # a fresh setup: the file must be absent or still empty/whitespace
            if current_raw is not None and current_raw.strip():
                raise ConflictError(f"{path} appeared while the wizard was open")
            data = {}
        else:
            if current_raw != expected_raw:
                if current_raw is None:
                    raise ConflictError(f"{path} was deleted while the wizard was open")
                console.note("gateway.json changed while you were answering; "
                             "applying the change to the current content.")
            try:
                data = read_config_data(path)
            except ConfigError as exc:
                raise ConflictError(str(exc))
        try:
            mutate(data)
        except ConflictError:
            raise
        try:
            validate_config(data)
        except ConfigError as exc:
            return "rejected", 2, f"validation rejected the change: {exc}"
        _atomic_write(path, data, current_raw)
        return "saved", 0, ""
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# activation feedback (P1.4.5: saved vs activated vs unverified vs rejected)
# ---------------------------------------------------------------------------

def _reload_state(config_path):
    """Probe the running gateway's /admin/config; None when not running or
    the config is not usable."""
    state = inspect_config(config_path)
    if state.kind != "ok":
        return None
    data = state.data
    listen = data.get("listen", DEFAULTS["listen"])
    port = data.get("port", DEFAULTS["port"])
    api_key = (data.get("api_key") or "").strip()
    status, _ = probe_gateway(listen, port, "/admin/config", api_key)
    return status


def _activation_feedback(console, config_path, before) -> str:
    """Distinguish activated from unverified: with the gateway running, poll
    /admin/config for the reload the saved change must trigger."""
    state = inspect_config(config_path)
    if state.kind == "ok":
        data = state.data
        listen = data.get("listen", DEFAULTS["listen"])
        port = data.get("port", DEFAULTS["port"])
        api_key = (data.get("api_key") or "").strip()
    else:
        listen, port, api_key = DEFAULTS["listen"], DEFAULTS["port"], ""
    if before is None:
        return ("unverified: the gateway is not running, so the saved change "
                "will be picked up at the next start.")
    deadline = time.monotonic() + ACTIVATION_WAIT_S
    while time.monotonic() < deadline:
        status, _ = probe_gateway(listen, port, "/admin/config", api_key)
        if status is not None and status != before:
            return ("activated: the running gateway confirmed the reload "
                    "(see /admin/config for details).")
        time.sleep(0.5)
    return ("unverified: saved, but the running gateway did not confirm a "
            f"reload within {ACTIVATION_WAIT_S:.0f}s.")


# ---------------------------------------------------------------------------
# setup wizard (P1.4.1)
# ---------------------------------------------------------------------------

def run_setup(console: Console, path) -> str:
    """First-run setup: listeners, owner key, page title, inference limit,
    optional first server.

    P1.7 single-port mode is the default: the wizard asks for the listen
    address and ONE gateway port — no mandatory public port. Legacy dual
    listeners remain an explicit ``public_read_only_port`` edit afterwards.

    The inference cap is asked explicitly (owner decision, 25 December 2026)
    and always written under the canonical key
    ``max_streams_per_client_per_server``; the legacy ``max_streams_per_ip``
    alias is never asked for.

    Builds a minimal document (the remaining advanced fields default from the
    schema, no placeholder credentials), shows a redacted summary, confirms,
    validates and saves exactly once. Returns "saved" or "rejected";
    Cancelled leaves no partial file and no retained lock.
    """
    console.note("Strata Gateway setup")
    console.note(f"Configuration file: {path}")

    listen = console.ask("Listen address", default=DEFAULTS["listen"],
                         validate=_listen_validator)
    port = console.ask("Gateway port", default=str(DEFAULTS["port"]),
                       validate=_port_validator)
    console.note(f"  Single-port mode: the gateway listens only on "
                 f"{listen}:{port}.")
    console.note("  The same endpoint serves public monitoring, the admin")
    console.note("  dashboard and the model API (credentials checked on the")
    console.note("  server). Legacy dual listeners: add \"public_read_only_port\"")
    console.note("  to gateway.json after setup.")
    if listen.lower() not in ("127.0.0.1", "localhost", "::1"):
        console.note(f"  Note: {listen} exposes the gateway on all interfaces.")
        console.note("  Remote clients should use HTTPS (Tailscale Serve or")
        console.note("  Funnel); remote credential transmission requires HTTPS.")

    console.note("Owner key: unlocks the dashboard and the model API.")
    choice = console.menu("How should the owner key be set?",
                          ["type it (masked input)", "generate a secure key"])
    if choice == 0:
        key = console.ask_secret("Owner key")
        while not key:
            console.note("  (required)")
            key = console.ask_secret("Owner key")
    else:
        key = secrets.token_urlsafe(32)
        console.note("Generated key (displayed once; stored only in the config):")
        console.note(f"  {key}")

    console.note("Page title: shown in the browser tab and the page header "
                 "of every page.")
    page_title = console.ask("Page title", default=DEFAULTS["pageTitle"],
                             validate=_page_title_validator)

    console.note("Advanced settings use schema defaults "
                 "(metrics interval, history, rate limits, timeouts).")

    # Owner decision (25 December 2026): the inference cap is asked
    # explicitly instead of relying only on the schema default. Setup always
    # writes the CANONICAL key; the legacy ``max_streams_per_ip`` alias is
    # never asked for.
    console.note("Inference limit: maximum concurrent streams per client, PER")
    console.note("resolved backend server — all models on one server share that")
    console.note("server's limit; the same model on different servers is limited")
    console.note("independently. 0 = unlimited at the gateway; Strata Serve")
    console.note("controls inference admission.")
    stream_limit = console.ask(
        "Maximum concurrent streams per client per server",
        default=str(DEFAULTS["max_streams_per_client_per_server"]),
        validate=_stream_limit_validator)

    servers = []
    if console.confirm("Add a Strata server now?", default=True):
        servers.append(_new_server_entry(console))

    document = {
        "listen": listen,
        "port": port,
        "api_key": key,
        "pageTitle": page_title,
        "max_streams_per_client_per_server": stream_limit,
        "servers": servers,
    }
    _print_summary(console, document, generated_key=(choice == 1))
    if not console.confirm("Save and continue?", default=True):
        raise Cancelled

    expected_raw = _read_raw(path)
    if expected_raw is not None and not expected_raw.strip():
        expected_raw = None          # an empty file is a fresh setup
    elif expected_raw is not None:
        console.note(f"Note: {path} already had content; setup replaces it "
                     "after validation.")
    mutate = lambda data: (data.clear(), data.update(document))
    outcome, code, message = save_document(console, path, mutate, expected_raw)
    if outcome == "saved":
        console.note(f"saved: {path} written.")
    else:
        console.fail(f"gateway: {message}")
    return outcome


def _print_summary(console, document, generated_key=False) -> None:
    console.note("Summary (secrets redacted):")
    if "listen" in document:
        console.note(f"  listen: {document['listen']}")
        console.note(f"  port: {document['port']}")
        if "public_read_only_port" in document:
            console.note(f"  public_read_only_port: {document['public_read_only_port']}")
        else:
            console.note("  public_read_only_port: omitted (single-port mode)")
    if "api_key" in document:
        console.note("  api_key: "
                     + ("(generated, shown once above)" if generated_key else "****"))
    if "pageTitle" in document:
        console.note(f"  pageTitle: {document['pageTitle']}")
    if "max_streams_per_client_per_server" in document:
        # Not a secret — shown verbatim (setup always writes the canonical
        # key; other flows show it only when the config carries it).
        console.note(f"  max_streams_per_client_per_server: "
                     f"{document['max_streams_per_client_per_server']}")
    for server in document.get("servers", []):
        if server.get("api_key"):
            key = "****"
        elif server.get("api_key_env"):
            key = f"env {server['api_key_env']}"
        else:
            key = "(anonymous)"
        console.note(f"  server {server.get('name')} -> {server.get('origin')}"
                     f"  backend key: {key}")
        for model in server.get("models", []):
            alias = f"  alias {model['alias']}" if model.get("alias") else ""
            display = (f"  display {model['display_name']}"
                       if model.get("display_name") else "")
            console.note(f"    model {model.get('id')}{alias}{display}"
                         f"  enabled={model.get('enabled', True)}"
                         f"  monitor={model.get('monitor', True)}")


def _new_server_entry(console) -> dict:
    """Ask for one new server entry: name, origin, optional backend key.
    The owner key is never asked here (setup only)."""
    entry = {"name": console.ask("Server name", required=True,
                                 validate=_name_validator)}
    entry["origin"] = console.ask(
        "Server origin (http://host:port, optional path prefix)",
        required=True, validate=_origin_validator)
    if console.confirm("Use an environment variable for the backend key?",
                       default=False):
        entry["api_key_env"] = console.ask("Environment variable name",
                                           required=True,
                                           validate=_env_name_validator)
    else:
        console.note("Backend key: optional, masked. Empty means anonymous access.")
        key = console.ask_secret("Backend API key")
        if key:
            entry["api_key"] = key
    return entry


# ---------------------------------------------------------------------------
# model operations on the raw document
# ---------------------------------------------------------------------------

def _server_by_name(data, name):
    for entry in data.get("servers") or []:
        if entry.get("name") == name:
            return entry
    return None


def _model_entry(server, model_id):
    for entry in server.get("models") or []:
        if entry.get("id") == model_id:
            return entry
    return None


def _all_aliases(data) -> set:
    aliases = set()
    for server in data.get("servers") or []:
        for model in server.get("models") or []:
            if model.get("alias"):
                aliases.add(model["alias"])
    return aliases


def _shared_warning(console, data, server_name) -> None:
    server = _server_by_name(data, server_name)
    others = (server or {}).get("models") or []
    if len(others) >= 1:
        console.note(f"Note: server {server_name!r} also serves "
                     f"{len(others)} other model(s); only the selected entry "
                     "changes (shared worker and model files are preserved).")


def _pick_server(console, data):
    """Menu: existing servers or a new one. Returns (entry, created) — the
    raw entry, appended to data when new."""
    servers = data.get("servers") or []
    options = [f"{s['name']}  ({s.get('origin', '?')})" for s in servers]
    options.append("Add a new server")
    choice = console.menu("Which server should serve the model?", options)
    if choice == len(servers):
        entry = _new_server_entry(console)
        while _server_by_name(data, entry["name"]) is not None:
            console.note("  that name is already used by another server")
            entry = _new_server_entry(console)
        data.setdefault("servers", []).append(entry)
        return entry, True
    return servers[choice], False


def _select_models(console, entry) -> list:
    """Discover models on the server; choose one, several, all, or enter ids
    manually (offline support). Returns the chosen model ids."""
    key = _server_key(entry)
    ids, err = discover_models(entry["origin"], key)
    if ids is None:
        console.note(f"Discovery failed on {entry['name']} ({err}); "
                     "entering a model id manually (offline entry).")
    elif not ids:
        console.note(f"{entry['name']} serves no models yet; "
                     "entering a model id manually.")
    else:
        console.note(f"Discovered {len(ids)} model(s) on {entry['name']}:")
        for i, model_id in enumerate(ids, 1):
            console.note(f"  {i}) {model_id}")
        while True:
            sel = console.line_prompt(
                "choose models (numbers like '1' or '1,2', 'a' for all, "
                "'m' for manual, q to cancel): ").lower()
            if sel == "q":
                raise Cancelled
            if sel == "a":
                return list(ids)
            if sel == "m":
                return [console.ask("Model id", required=True)]
            parts = [p.strip() for p in sel.split(",") if p.strip()]
            if parts and all(p.isdigit() and 1 <= int(p) <= len(ids)
                             for p in parts):
                chosen, seen = [], set()
                for p in parts:
                    if ids[int(p) - 1] not in seen:
                        seen.add(ids[int(p) - 1])
                        chosen.append(ids[int(p) - 1])
                return chosen
            console.note("  invalid selection")

    return [console.ask("Model id", required=True)]


def run_add_model(console: Console, path, data: dict, expected_raw) -> tuple:
    """Add-model wizard (P1.4.3): reuse or add a server, discover or enter
    models manually, set alias/enabled/monitor, confirm, save once."""
    entry, created_new_server = _pick_server(console, data)
    # identity fields of a server created by the wizard: the fresh document
    # under the save lock will not contain them, so the mutation re-adds them
    new_server_fields = ({k: entry[k] for k in ("name", "origin",
                                                "api_key", "api_key_env")
                          if k in entry} if created_new_server else None)
    _shared_warning(console, data, entry["name"])

    chosen = _select_models(console, entry)

    existing = {m["id"]: m for m in entry.get("models") or []}
    new_entries = []
    re_registered = []
    for model_id in chosen:
        if model_id in existing:
            old = existing[model_id]
            if not old.get("enabled", True):
                if console.confirm(f"Model {model_id!r} is excluded; "
                                   f"re-register (enable) it?", default=True):
                    old["enabled"] = True
                    re_registered.append(model_id)
                    console.note(f"  re-registered {model_id} on {entry['name']}")
                else:
                    console.note(f"  left {model_id} excluded")
            else:
                console.note(f"  {model_id} is already registered on "
                             f"{entry['name']}; left unchanged")
            continue

        model = {"id": model_id}
        alias = console.ask(f"Alias for {model_id} (optional)", default=None,
                            validate=_alias_validator)
        while alias and alias in _all_aliases(data):
            console.note(f"  alias {alias!r} is already used on another model; "
                         "aliases are unique config-wide")
            alias = console.ask(f"Alias for {model_id} (optional)",
                                default=None, validate=_alias_validator)
        if alias:
            model["alias"] = alias
        display_name = console.ask(f"Display name for {model_id} (optional)",
                                   default=None,
                                   validate=_display_name_validator)
        if display_name:
            model["display_name"] = display_name
        new_entries.append(model)

    if len(new_entries) == 1:
        single = new_entries[0]
        single["enabled"] = console.confirm(f"Enable {single['id']!r}?", default=True)
        single["monitor"] = console.confirm(f"Monitor {single['id']!r}?", default=True)
    elif len(new_entries) > 1:
        enable_all = console.confirm("Enable these models?", default=True)
        monitor_all = console.confirm("Monitor these models?", default=True)
        for model in new_entries:
            model["enabled"] = enable_all
            model["monitor"] = monitor_all

    document = json.loads(json.dumps(data))     # a copy for the summary
    target = _server_by_name(document, entry["name"])
    target.setdefault("models", [])
    known = {m["id"] for m in target["models"]}
    for model in new_entries:
        if model["id"] not in known:
            target["models"].append(model)
    _print_summary(console, document)
    if not console.confirm("Save this registration?", default=True):
        raise Cancelled

    def mutate(fresh):
        server = _server_by_name(fresh, entry["name"])
        if server is None:
            if new_server_fields is None:
                raise ConflictError(
                    f"server {entry['name']!r} changed or disappeared "
                    "under the wizard")
            server = dict(new_server_fields)
            fresh.setdefault("servers", []).append(server)
        server.setdefault("models", [])
        known_ids = {m.get("id") for m in server["models"]}
        for model in new_entries:
            if model["id"] not in known_ids:
                server["models"].append(dict(model))
        for model_id in re_registered:
            live = _model_entry(server, model_id)
            if live is not None:
                live["enabled"] = True

    outcome, code, message = save_document(console, path, mutate, expected_raw)
    if outcome == "saved":
        console.note(f"saved: model registration written to {path}")
    else:
        console.fail(f"gateway: {message}")
    return outcome, code


def run_edit_model(console: Console, path, data: dict, expected_raw) -> tuple:
    """Edit-model wizard (P1.4.3): alias, enabled, monitor per entry. The
    owner key is never offered."""
    rows = []
    for server in data.get("servers") or []:
        models = server.get("models") or []
        if models:
            for model in models:
                rows.append((server, model))
        else:
            rows.append((server, None))
    if not rows:
        console.note("No registered models: no servers in the configuration.")
        return "noop", 0

    options = []
    for server, model in rows:
        if model is None:
            options.append(f"{server['name']}  (all discovered models)")
        else:
            state = "enabled" if model.get("enabled", True) else "excluded"
            options.append(f"{server['name']} / {model['id']}  [{state}]")
    choice = console.menu("Which model entry to edit?", options)
    server, model = rows[choice]
    name = server["name"]
    _shared_warning(console, data, name)

    if model is None:
        console.note(f"No entry exists for {name}: editing creates one with "
                     "the chosen values.")
        mid = console.ask("Model id to pin", required=True)
        alias = console.ask("Alias (optional)", default=None,
                            validate=_alias_validator)
        display_name = console.ask("Display name (optional)", default=None,
                                   validate=_display_name_validator)
        updates = {"id": mid,
                   "enabled": console.confirm("Enabled?", default=True),
                   "monitor": console.confirm("Monitor?", default=True)}
        if alias:
            updates["alias"] = alias
        if display_name:
            updates["display_name"] = display_name
        target_id = mid
        created = True
    else:
        console.note(f"Current: alias={model.get('alias') or '(none)'}  "
                     f"enabled={model.get('enabled', True)}  "
                     f"monitor={model.get('monitor', True)}  "
                     f"display={model.get('display_name') or '(none)'}")
        alias = console.ask("Alias (Enter keeps current)", default=None,
                            validate=_alias_validator)
        display_name = console.ask(
            "Display name (Enter keeps current, type - to clear)",
            default=None)
        updates = {"enabled": console.confirm(
                       "Enabled? (Enter keeps current)",
                       default=bool(model.get("enabled", True))),
                   "monitor": console.confirm(
                       "Monitor? (Enter keeps current)",
                       default=bool(model.get("monitor", True)))}
        if alias:
            updates["alias"] = alias
        if display_name is not None:
            display_name = display_name.strip()
            if display_name == "-":
                updates["display_name"] = None      # explicit clear
            elif display_name:
                updates["display_name"] = display_name
            else:
                console.note("  empty display name keeps the current one")
        target_id = model["id"]
        created = False

    document = json.loads(json.dumps(data))
    target = _server_by_name(document, name)
    target.setdefault("models", [])
    if created:
        target["models"].append(dict(updates))
    else:
        live = _model_entry(target, target_id)
        if live is not None:
            live.update(updates)
    _print_summary(console, document)
    if not console.confirm("Save these changes?", default=True):
        raise Cancelled

    def mutate(fresh):
        srv = _server_by_name(fresh, name)
        if srv is None:
            raise ConflictError(f"server {name!r} changed or disappeared")
        srv.setdefault("models", [])
        live = _model_entry(srv, target_id)
        if created:
            if live is None:
                srv["models"].append(dict(updates))
            else:
                raise ConflictError(
                    f"entry {target_id!r} appeared under the wizard")
        else:
            if live is None:
                raise ConflictError(
                    f"model {target_id!r} on {name!r} changed under the wizard")
            live.update(updates)

    outcome, code, message = save_document(console, path, mutate, expected_raw)
    if outcome == "saved":
        console.note(f"saved: model entry updated in {path}")
    else:
        console.fail(f"gateway: {message}")
    return outcome, code


def run_remove_model(console: Console, path, data: dict, expected_raw) -> tuple:
    """Remove-model wizard (P1.4.4): removal persists an exclusion
    (enabled=false) across rediscovery; the server entry, the shared worker
    and the backend's model files are preserved. Confirmation defaults No."""
    rows = []
    for server in data.get("servers") or []:
        models = server.get("models") or []
        if models:
            for model in models:
                rows.append((server, model))
        else:
            rows.append((server, None))
    if not rows:
        console.note("No registered models to remove.")
        return "noop", 0

    options = []
    for server, model in rows:
        if model is None:
            options.append(f"{server['name']}  (all discovered models)")
        else:
            state = "enabled" if model.get("enabled", True) else "excluded"
            options.append(f"{server['name']} / {model['id']}  [{state}]")
    choice = console.menu("Which model to remove (exclude)?", options)
    server, model = rows[choice]
    name = server["name"]

    if model is None:
        console.note(f"{name} publishes every discovered model (no entry yet); "
                     "removal pins an exclusion entry.")
        model_id = console.ask("Model id to exclude", required=True)
    else:
        if not model.get("enabled", True):
            console.note(f"{model['id']} is already excluded; nothing to do.")
            return "noop", 0
        model_id = model["id"]

    if not console.confirm(f"Remove {model_id!r} from {name!r}? The server "
                           "and backend model files are preserved.",
                           default=False):
        console.note("cancelled; nothing was written.")
        return "cancelled", 0

    def mutate(fresh):
        srv = _server_by_name(fresh, name)
        if srv is None:
            raise ConflictError(f"server {name!r} changed or disappeared")
        srv.setdefault("models", [])
        live = _model_entry(srv, model_id)
        if live is None:
            srv["models"].append({"id": model_id, "enabled": False})
        else:
            live["enabled"] = False

    outcome, code, message = save_document(console, path, mutate, expected_raw)
    if outcome == "saved":
        console.note(f"saved: {model_id!r} excluded on {name!r} (persists "
                     "across rediscovery; re-register to re-enable)")
    else:
        console.fail(f"gateway: {message}")
    return outcome, code


# ---------------------------------------------------------------------------
# listing and status
# ---------------------------------------------------------------------------

def _telemetry_for(metrics_by_name, name):
    met = metrics_by_name.get(name)
    if met is None:
        return None
    return {
        "decode_tok_s": met.get("live_decode_tok_s"),
        "prefill_tok_s": met.get("live_prefill_tok_s"),
        "metrics_missing": bool(met.get("metrics_missing", False)),
    }


def _build_rows(data, servers_payload, metrics_payload, secret):
    """Model rows from the raw document, overlaid with live state when the
    gateway is running. Missing telemetry is marked unavailable. Public IDs
    are the opaque secret-derived tokens (P0.6) — the same ones the running
    gateway publishes, because the secret file is shared."""
    live_state: dict = {}
    live_routes: dict = {}
    for info in (servers_payload or {}).get("servers", []):
        live_state[info["name"]] = info
        live_routes[info["name"]] = info.get("models") or []
    metrics_by_name = {row["server"]: row
                       for row in (metrics_payload or {}).get("servers", [])}

    rows = []
    for server in data.get("servers") or []:
        name = server.get("name", "?")
        entries = server.get("models") or []
        for model in entries:
            row = {
                "server": name,
                "model_id": model.get("id"),
                "alias": model.get("alias"),
                "enabled": bool(model.get("enabled", True)),
                "monitor": bool(model.get("monitor", True)),
                "public_id": public_id(secret, name, model.get("id", "")),
                # Owner decision (21 December 2026): the readable public ID
                # from live discovery metadata when the gateway is running;
                # None offline (the readable components come from native
                # metadata, which only a live worker reports).
                "readable_id": None,
                "state": "unknown",
                "context": None,
                "output_limit": None,
                "origin": server.get("origin"),
                "telemetry": None,
            }
            info = live_state.get(name)
            if info is not None:
                row["state"] = info.get("state", "unknown")
                for route in live_routes.get(name, []):
                    if route.get("model_id") == row["model_id"]:
                        row["context"] = route.get("context")
                        row["output_limit"] = route.get("output_limit")
                        row["readable_id"] = route.get("readable_id")
            row["telemetry"] = _telemetry_for(metrics_by_name, name)
            rows.append(row)
        if not entries:
            summary = {
                "server": name,
                "model_id": None,
                "alias": None,
                "enabled": True,
                "monitor": True,
                "public_id": None,
                "readable_id": None,
                "state": "unknown",
                "context": None,
                "output_limit": None,
                "origin": server.get("origin"),
                "telemetry": _telemetry_for(metrics_by_name, name),
                "all_discovered": True,
            }
            info = live_state.get(name)
            if info is not None:
                summary["state"] = info.get("state", "unknown")
            rows.append(summary)
            for route in live_routes.get(name, []):
                rows.append({
                    "server": name,
                    "model_id": route.get("model_id"),
                    "alias": None,
                    "enabled": True,
                    "monitor": True,
                    "public_id": public_id(secret, name, route.get("model_id", "")),
                    "readable_id": route.get("readable_id"),
                    "state": (info or {}).get("state", "unknown"),
                    "context": route.get("context"),
                    "output_limit": route.get("output_limit"),
                    "origin": server.get("origin"),
                    "telemetry": _telemetry_for(metrics_by_name, name),
                })
    return rows


def run_list(console: Console, path, verbose=False, as_json=False) -> int:
    """List registered models without starting anything (P1.4.4 output rules).

    Online rows carry live state, context and telemetry; offline rows mark
    state unknown and telemetry unavailable. --json prints a clean document.
    """
    state = inspect_config(path)
    if state.kind in ("missing", "empty"):
        if as_json:
            console.note(json.dumps({"config_path": str(path),
                                     "config_state": state.kind,
                                     "gateway_running": False,
                                     "models": []}, indent=2))
        else:
            console.note(f"No registered models: {path} is {state.kind}.")
        return 0
    if state.kind in ("unreadable", "malformed", "invalid"):
        console.fail(f"gateway: {state.error}")
        return 2

    data = state.data
    listen = data.get("listen", DEFAULTS["listen"])
    port = data.get("port", DEFAULTS["port"])
    api_key = (data.get("api_key") or "").strip()
    health, _ = probe_gateway(listen, port, "/health")
    running = health is not None
    servers_payload = metrics_payload = None
    if running:
        servers_payload, _ = probe_gateway(listen, port, "/admin/servers", api_key)
        if not isinstance(servers_payload, dict):
            servers_payload = None
        metrics_payload, _ = probe_gateway(listen, port, "/admin/metrics", api_key)
        if not isinstance(metrics_payload, dict):
            metrics_payload = None

    rows = _build_rows(data, servers_payload, metrics_payload,
                       load_or_create_secret(str(path)))

    if as_json:
        console.note(json.dumps({
            "config_path": str(path),
            "config_state": "ok",
            "gateway_running": running,
            "models": [{k: v for k, v in row.items() if k != "all_discovered"}
                       for row in rows],
        }, indent=2))
        return 0

    scope = "gateway running" if running else "gateway not running (offline view)"
    console.note(f"Registered models ({scope}, config: {path}):")
    if not rows:
        console.note("  (none)")
    for row in rows:
        if row.get("all_discovered"):
            console.note(f"  {row['server']}: all discovered models "
                         f"[state: {row['state']}; no per-model entries]")
            continue
        flags = ("enabled" if row["enabled"] else "excluded") + ", " + \
                ("monitored" if row["monitor"] else "unmonitored")
        # Owner decision (21 December 2026): the readable public ID is the
        # advertised identifier; the opaque token stays the backward-
        # compatible routing key and is shown alongside it. Offline rows
        # carry only the opaque public ID (readable components come from
        # live native metadata).
        if row.get("readable_id"):
            ident = (f"id: {row['readable_id']}  "
                     f"(opaque: {row['public_id']})")
        else:
            ident = f"public id: {row['public_id']}"
        console.note(f"  {row['server']} / {row['model_id']}  [{flags}]  "
                     f"{ident}  state: {row['state']}")
        if verbose:
            console.note(f"    origin: {row['origin']}")
            if row["context"] is not None:
                console.note(f"    context: {row['context']}  "
                             f"output limit: {row['output_limit']}")
            telemetry = row["telemetry"]
            if telemetry and not telemetry["metrics_missing"]:
                console.note(f"    decode: {telemetry['decode_tok_s']} tok/s  "
                             f"prefill: {telemetry['prefill_tok_s']} tok/s")
            else:
                console.note("    metrics: unavailable")
    return 0


def run_status(console: Console, path, as_json=False) -> int:
    """--status: config classification, listener settings, gateway liveness
    and reload status. Never starts anything."""
    state = inspect_config(path)
    data = state.data or {}
    listen = data.get("listen", DEFAULTS["listen"])
    port = data.get("port", DEFAULTS["port"])
    # P1.7: raw document only — omitted means single-port mode (None), an
    # explicit value selects the legacy dual listeners. Never inject 8085.
    public_port = data.get("public_read_only_port")
    health, health_err = probe_gateway(listen, port, "/health")
    running = health is not None
    info = {
        "config_path": str(path),
        "config_state": state.kind,
        "config_error": state.error,
        "listen": listen,
        "port": port,
        "public_read_only_port": public_port,
        "gateway_running": running,
        "health_error": None if running else health_err,
        "reload": None,
    }
    if running and state.kind == "ok":
        status, _ = probe_gateway(listen, port, "/admin/config",
                                  (data.get("api_key") or "").strip())
        info["reload"] = status
    if as_json:
        console.note(json.dumps(info, indent=2))
        return 0
    console.note(f"config: {info['config_path']} [{info['config_state']}]")
    if info["config_error"]:
        console.note(f"  problem: {info['config_error']}")
    if info["public_read_only_port"] is None:
        console.note(f"listeners: single port :{info['port']} "
                     "(public monitoring + authenticated admin)")
    else:
        console.note(f"listeners: private :{info['port']}, "
                     f"public read-only :{info['public_read_only_port']}")
    if running:
        console.note("gateway: running (health OK)")
        reload = info["reload"]
        if reload is not None:
            console.note(f"  config reload: status={reload.get('status')} "
                         f"reloads={reload.get('reloads')} "
                         f"failures={reload.get('failures')} "
                         f"apply_failures={reload.get('apply_failures')}")
    else:
        console.note("gateway: not running")
    return 0


# ---------------------------------------------------------------------------
# interactive menu and dispatcher
# ---------------------------------------------------------------------------

def run_menu(console: Console, config_path) -> int:
    """--models: interactive model management. With a missing config it
    offers setup (P1.4.1)."""
    while True:
        state = inspect_config(config_path)
        if state.kind in ("missing", "empty"):
            if not console.interactive:
                console.fail(f"gateway: {config_path} not found; run "
                             "interactively to set up (strata-gateway)")
                return 2
            if not console.confirm(f"{config_path} not found. Run setup now?",
                                   default=True):
                console.note("No registered models.")
                return 0
            outcome = run_setup(console, config_path)
            if outcome == "cancelled":
                return 0
            if outcome != "saved":
                return 2
            continue
        if state.kind != "ok":
            console.fail(f"gateway: {state.error}")
            return 2

        choice = console.menu("Model management",
                              ["list models", "add model", "edit model",
                               "remove model", "quit"])
        if choice == 0:
            run_list(console, config_path, verbose=False, as_json=False)
            continue
        if choice == 4:
            return 0

        before = _reload_state(config_path)
        expected_raw = _read_raw(config_path)
        state = inspect_config(config_path)
        try:
            if choice == 1:
                outcome, code = run_add_model(console, config_path,
                                              state.data, expected_raw)
            elif choice == 2:
                outcome, code = run_edit_model(console, config_path,
                                               state.data, expected_raw)
            else:
                outcome, code = run_remove_model(console, config_path,
                                                 state.data, expected_raw)
            if outcome == "saved":
                console.note(_activation_feedback(console, config_path, before))
        except Cancelled:
            console.note("cancelled; nothing was written.")
            continue
    return 0


def run_management(operation: str, args, config_path, stdin=None) -> int:
    """Dispatch one management operation. Never takes the instance lock and
    never starts listeners, watchers or the aiohttp stack."""
    console = Console(stdin)
    try:
        if operation == "status":
            return run_status(console, config_path,
                              as_json=bool(getattr(args, "json", False)))
        if operation == "list_models":
            return run_list(console, config_path,
                            verbose=bool(getattr(args, "verbose", False)),
                            as_json=bool(getattr(args, "json", False)))
        if operation == "models":
            return run_menu(console, config_path)

        # write operations: add / edit / remove
        state = inspect_config(config_path)
        if state.kind in ("missing", "empty"):
            if operation != "add_model":
                # List, edit and remove report no registered models
                # without writing (P1.4.1).
                console.note(f"No registered models: {config_path} is "
                             f"{state.kind}.")
                return 0
            if not console.interactive:
                console.fail(f"gateway: {config_path} not found; run "
                             "interactively to set up (strata-gateway)")
                return 2
            # Missing config with --add-model runs setup first, then the
            # registration once, without starting the server (P1.4.1).
            if not console.confirm("gateway.json not found. Run setup first?",
                                   default=True):
                console.note("No registered models; nothing registered.")
                return 0
            outcome = run_setup(console, config_path)
            if outcome == "cancelled":
                console.note("cancelled; nothing was written.")
                return 0
            if outcome != "saved":
                return 2
            state = inspect_config(config_path)
        if state.kind != "ok":
            console.fail(f"gateway: {state.error}")
            return 2

        before = _reload_state(config_path)
        expected_raw = _read_raw(config_path)
        if operation == "add_model":
            outcome, code = run_add_model(console, config_path,
                                          state.data, expected_raw)
        elif operation == "edit_model":
            outcome, code = run_edit_model(console, config_path,
                                           state.data, expected_raw)
        else:
            outcome, code = run_remove_model(console, config_path,
                                             state.data, expected_raw)

        if outcome == "cancelled" or outcome == "noop":
            return 0
        if outcome == "saved":
            console.note(_activation_feedback(console, config_path, before))
            return 0
        return code
    except Cancelled:
        console.note("cancelled; nothing was written.")
        return 0
    except ConflictError as exc:
        console.fail(f"gateway: {exc}")
        return 1
    except LockError as exc:
        console.fail(f"gateway: {exc}")
        return 1
    except OSError as exc:
        console.fail(f"gateway: {exc}")
        return 1