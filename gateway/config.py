"""gateway.json loading and validation.

Rules from the plan (Phase 2):
- Only the top-level ``api_key`` unlocks the gateway. Missing, empty or duplicate
  key fields are rejected before serving. No environment or command-line override.
- Server entries: unique names, allowed origins, secrets named by environment
  variables (``api_key_env``), no self-routing loops.
- Invalid config is rejected with a clear error; callers keep the last valid
  registry instead of replacing it.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse

#: Name characters allowed for server labels. `--` inside a name is allowed but
#: triggers escaping in :mod:`gateway.ids` when it would collide.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

DEFAULTS = {
    "listen": "127.0.0.1",
    "port": 8080,
    "public_read_only_port": 8085,
    "metrics_interval_seconds": 1.0,
    "history_seconds": 900.0,
    "public_requests_per_minute_per_ip": 120,
    "max_public_streams": 32,
    "max_streams_per_ip": 3,
    "api_key": "",
    "discovery_interval_seconds": 10.0,
    "probe_timeout_seconds": 3.0,
    "servers": [],
}

_KNOWN_KEYS = set(DEFAULTS)
_SERVER_KEYS = {"name", "origin", "api_key", "api_key_env", "expected_model"}


class ConfigError(ValueError):
    """Raised for any invalid configuration; the message names the offending field."""


def _dup_keys_hook(pairs):
    """object_pairs_hook that rejects duplicate keys (json module keeps the last)."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise ConfigError(f"duplicate key field {key!r} in gateway.json")
        out[key] = value
    return out


def _check_port(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer port, got {value!r}")
    if not (1 <= value <= 65535):
        raise ConfigError(f"{name} out of range: {value}")
    return value


def _check_positive_number(value, name, *, integer=False, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number, got {value!r}")
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value!r}")
    if integer and not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer, got {value!r}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} too large: {value}")
    return value


def _normalize_origin(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name}.origin must be a non-empty string, got {value!r}")
    parsed = urlparse(value.strip())
    if parsed.scheme not in ("http", "https"):
        raise ConfigError(f"{name}.origin must be http:// or https://, got {value!r}")
    if not parsed.hostname:
        raise ConfigError(f"{name}.origin must include a host, got {value!r}")
    if parsed.path not in ("", "/"):
        raise ConfigError(f"{name}.origin must not include a path, got {value!r}")
    if parsed.query or parsed.fragment:
        raise ConfigError(f"{name}.origin must not include query or fragment, got {value!r}")
    if parsed.username or parsed.password:
        raise ConfigError(f"{name}.origin must not embed credentials, got {value!r}")
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    origin = f"{parsed.scheme}://{parsed.hostname.lower()}"
    # Omit the port only when it is the scheme default.
    if port != (443 if parsed.scheme == "https" else 80):
        origin += f":{port}"
    return origin


def _endpoint_key(host, port):
    host = host.lower()
    if host in ("localhost",):
        host = "127.0.0.1"
    if host == "0.0.0.0":
        host = "*"
    return (host, port)


def validate_config(data, env=None):
    """Validate parsed gateway.json content. Returns a GatewayConfig.

    ``data`` must be a dict already loaded with duplicate-key detection
    (:func:`load_config` does this). ``env`` defaults to ``os.environ``.
    """
    env = os.environ if env is None else env
    if not isinstance(data, dict):
        raise ConfigError("gateway.json must contain a JSON object")

    unknown = set(data) - _KNOWN_KEYS
    if unknown:
        raise ConfigError(f"unknown top-level keys: {', '.join(sorted(unknown))}")

    merged = dict(DEFAULTS)
    merged.update(data)

    listen = merged["listen"]
    if not isinstance(listen, str) or not listen.strip():
        raise ConfigError(f"listen must be a non-empty string, got {listen!r}")
    listen = listen.strip().lower()
    port = _check_port(merged["port"], "port")
    public_port = _check_port(merged["public_read_only_port"], "public_read_only_port")
    if public_port == port:
        raise ConfigError(
            f"public_read_only_port ({public_port}) must differ from port ({port})"
        )

    api_key = merged["api_key"]
    if not isinstance(api_key, str) or not api_key.strip():
        raise ConfigError(
            "api_key must be a non-empty string in gateway.json "
            "(missing or empty key fields are rejected before serving)"
        )
    api_key = api_key.strip()

    servers_raw = merged["servers"]
    if not isinstance(servers_raw, list):
        raise ConfigError(f"servers must be a list, got {type(servers_raw).__name__}")

    private_key = _endpoint_key(listen, port)
    public_key = _endpoint_key(listen, public_port)

    servers = []
    seen_names = set()
    for index, entry in enumerate(servers_raw):
        where = f"servers[{index}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{where} must be an object")
        extra = set(entry) - _SERVER_KEYS
        if extra:
            raise ConfigError(f"{where}: unknown keys {', '.join(sorted(extra))}")

        name = entry.get("name")
        if not isinstance(name, str) or not _SAFE_NAME.match(name):
            raise ConfigError(
                f"{where}.name must match {_SAFE_NAME.pattern}, got {name!r}"
            )
        if name in seen_names:
            raise ConfigError(f"{where}.name duplicates {name!r}")
        seen_names.add(name)

        origin = _normalize_origin(entry.get("origin"), where)
        parsed = urlparse(origin)
        if _endpoint_key(parsed.hostname, parsed.port) in (private_key, public_key):
            raise ConfigError(
                f"{where}.origin {origin} routes back to the gateway itself "
                "(self-routing loop)"
            )

        has_inline = "api_key" in entry
        has_env = "api_key_env" in entry
        if has_inline and has_env:
            raise ConfigError(f"{where}: give api_key or api_key_env, not both")
        server_key = None
        if has_env:
            env_name = entry["api_key_env"]
            if not isinstance(env_name, str) or not _ENV_NAME.match(env_name):
                raise ConfigError(f"{where}.api_key_env is not a valid variable name")
            value = env.get(env_name)
            if not value:
                raise ConfigError(
                    f"{where}.api_key_env names {env_name}, which is unset or empty"
                )
            server_key = value
        elif has_inline:
            value = entry["api_key"]
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"{where}.api_key must be a non-empty string")
            server_key = value.strip()

        expected_model = entry.get("expected_model")
        if expected_model is not None:
            if not isinstance(expected_model, str) or not expected_model.strip():
                raise ConfigError(f"{where}.expected_model must be a non-empty string")
            expected_model = expected_model.strip()

        servers.append(
            ServerConfig(
                name=name,
                origin=origin,
                api_key=server_key,
                api_key_env=entry.get("api_key_env"),
                expected_model=expected_model,
            )
        )

    return GatewayConfig(
        listen=listen,
        port=port,
        public_read_only_port=public_port,
        metrics_interval_seconds=float(
            _check_positive_number(merged["metrics_interval_seconds"], "metrics_interval_seconds")
        ),
        history_seconds=float(
            _check_positive_number(merged["history_seconds"], "history_seconds")
        ),
        public_requests_per_minute_per_ip=int(
            _check_positive_number(merged["public_requests_per_minute_per_ip"],
                                   "public_requests_per_minute_per_ip", integer=True)
        ),
        max_public_streams=int(
            _check_positive_number(merged["max_public_streams"], "max_public_streams", integer=True)
        ),
        max_streams_per_ip=int(
            _check_positive_number(merged["max_streams_per_ip"], "max_streams_per_ip", integer=True)
        ),
        api_key=api_key,
        discovery_interval_seconds=float(
            _check_positive_number(merged["discovery_interval_seconds"], "discovery_interval_seconds")
        ),
        probe_timeout_seconds=float(
            _check_positive_number(merged["probe_timeout_seconds"], "probe_timeout_seconds")
        ),
        servers=tuple(servers),
    )


@dataclass(frozen=True)
class ServerConfig:
    name: str
    origin: str
    api_key: str | None
    api_key_env: str | None = None
    expected_model: str | None = None


@dataclass(frozen=True)
class GatewayConfig:
    listen: str
    port: int
    public_read_only_port: int
    metrics_interval_seconds: float
    history_seconds: float
    public_requests_per_minute_per_ip: int
    max_public_streams: int
    max_streams_per_ip: int
    api_key: str
    discovery_interval_seconds: float
    probe_timeout_seconds: float
    servers: tuple[ServerConfig, ...]
    source_path: str = ""


def load_config(path, env=None):
    """Read and validate gateway.json. Raises ConfigError on any problem."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(raw, object_pairs_hook=_dup_keys_hook)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    except ConfigError:
        raise
    config = validate_config(data, env=env)
    return GatewayConfig(**{**config.__dict__, "source_path": str(path)})


def example_config() -> dict:
    """The plan's sample configuration, for gateway.json.example and tests."""
    return json.loads(
        """
        {
          "listen": "127.0.0.1",
          "port": 8080,
          "public_read_only_port": 8085,
          "metrics_interval_seconds": 1,
          "history_seconds": 900,
          "public_requests_per_minute_per_ip": 120,
          "max_public_streams": 32,
          "max_streams_per_ip": 3,
          "api_key": "owner-secret",
          "discovery_interval_seconds": 10,
          "probe_timeout_seconds": 3,
          "servers": [
            {"name": "local", "origin": "http://127.0.0.1:8081"},
            {"name": "remote", "origin": "https://worker.example.ts.net",
             "api_key_env": "STRATA_REMOTE_KEY"}
          ]
        }
        """
    )
