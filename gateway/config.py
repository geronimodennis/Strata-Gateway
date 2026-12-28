"""gateway.json loading and validation.

Rules from the plan (Phase 2), updated by review item P1.7:
- Only the top-level ``api_key`` unlocks the gateway. Missing, empty or duplicate
  key fields are rejected before serving. No environment or command-line override.
- Single-port mode is the default (P1.7): ``public_read_only_port`` is omitted,
  one listener serves public monitoring and (server-side authenticated) admin
  and inference. An explicit ``public_read_only_port`` opts in to the legacy
  dual-listener deployment; validation never injects a default, so omitted and
  explicit values stay distinct (an explicit ``null`` is rejected, not treated
  as omitted).
- Server entries: unique names, allowed origins (http/https, optional path
  prefix, no query/fragment/embedded credentials), secrets named by environment
  variables (``api_key_env``), no self-routing loops. An empty or omitted inline
  backend key means anonymous access; only the owner key stays mandatory.
- Optional per-server ``models`` entries declare per-model policy: a config-level
  ``alias`` pinned to a specific (server, model), ``enabled`` (false persists an
  exclusion across rediscovery), ``monitor`` and ``display_name`` — the
  explicitly approved human-readable public label for the model (P1.13
  revision; native Strata is the source of truth for model names, so omitted
  -> clients see the native model's own name).
- Optional per-server ``capabilities`` declares capabilities the worker does
  not report over HTTP (P2.7): ``tools`` and ``reasoning`` (booleans). Verified
  worker data (limits, modalities, vision, image generation from ``/v1/models``)
  always wins for what it verifies; declarations fill only the gaps; an
  undeclared capability stays unknown (None) — never inferred from a model name
  or context size.
- Invalid config is rejected with a clear error; callers keep the last valid
  registry instead of replacing it.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse

#: Name characters allowed for internal server labels. These never surface
#: publicly (P0.6 hashes them into opaque tokens in :mod:`gateway.ids`), but
#: config and CLI references stay readable, so the pattern stays strict.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Default presentation title (browser tab + page header) for every rendered
#: page when ``pageTitle`` is not configured (owner directive, 20 December
#: 2026). Omitted from gateway.json -> this value.
DEFAULT_PAGE_TITLE = "Strata Gateway"

DEFAULTS = {
    "listen": "127.0.0.1",
    "port": 8080,
    # P1.7: ``public_read_only_port`` is deliberately NOT a default. Omitting
    # it selects single-port mode (one listener, server-side auth); an explicit
    # value opts in to the legacy dual-listener deployment.
    "metrics_interval_seconds": 1.0,
    "history_seconds": 900.0,
    "public_requests_per_minute_per_ip": 120,
    "max_public_streams": 32,
    # Inference concurrency is admitted by Strata Serve. The gateway cap is
    # per client identity PER resolved backend server (owner decision, 25
    # December 2026): all models on one server share that server's bucket and
    # the same model on different servers has independent buckets. Zero
    # disables the gateway's duplicate per-client/per-server rejection while
    # retaining active-stream accounting for monitoring. The legacy name
    # ``max_streams_per_ip`` is accepted as an alias when this key is absent.
    "max_streams_per_client_per_server": 0,
    "api_key": "",
    # Presentation: the title rendered in the browser tab and the page header
    # of every page. Omitted -> DEFAULT_PAGE_TITLE. Read per request from the
    # live config, so it hot-reloads like every other field.
    "pageTitle": DEFAULT_PAGE_TITLE,
    # Adaptive discovery (DESIGN section 3, 28 December 2026):
    # ``discovery_interval_seconds`` is the per-server BASE — the minimum
    # catalog spacing and the first backoff delay. Healthy, unchanged
    # workers are probed at ``discovery_healthy_interval_seconds``
    # (None -> three times the base: 30 s with the default base, longer
    # than the old fixed 10 s all-worker poll). Failing workers back off
    # exponentially from the base up to ``discovery_max_interval_seconds``,
    # which is also the slow recovery-probe cap for offline workers. Every
    # scheduled delay carries +/-20% jitter so workers never drift into
    # synchronized discovery bursts.
    "discovery_interval_seconds": 10.0,
    "discovery_healthy_interval_seconds": None,
    "discovery_max_interval_seconds": 300.0,
    "probe_timeout_seconds": 3.0,
    "servers": [],
}

#: ``public_read_only_port`` is known but has no default: omitted -> single-port.
# ``max_streams_per_ip`` is the LEGACY alias for
# ``max_streams_per_client_per_server`` (owner decision, 25 December 2026):
# accepted when the canonical key is absent; both together is a ConfigError.
_KNOWN_KEYS = set(DEFAULTS) | {"public_read_only_port", "max_streams_per_ip"}
_SERVER_KEYS = {"name", "origin", "api_key", "api_key_env", "expected_model",
                "models", "capabilities"}
_MODEL_KEYS = {"id", "alias", "enabled", "monitor", "display_name"}

#: P2.7: capability declarations a Strata worker does not report over HTTP.
#: ``tools``/``reasoning`` are engine features with no verified HTTP signal;
#: everything else (limits, modalities, vision, image generation) comes from
#: the worker's own ``/v1/models`` entry. Unknown stays unknown.
_CAPABILITY_KEYS = ("tools", "reasoning")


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


def _check_nonnegative_integer(value, name):
    """Validate an integer setting where zero explicitly disables a cap."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be a non-negative integer, got {value!r}")
    if value < 0:
        raise ConfigError(f"{name} must not be negative, got {value!r}")
    return value


def _normalize_origin(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name}.origin must be a non-empty string, got {value!r}")
    parsed = urlparse(value.strip())
    if parsed.scheme not in ("http", "https"):
        raise ConfigError(f"{name}.origin must be http:// or https://, got {value!r}")
    if not parsed.hostname:
        raise ConfigError(f"{name}.origin must include a host, got {value!r}")
    if parsed.query or parsed.fragment:
        raise ConfigError(f"{name}.origin must not include query or fragment, got {value!r}")
    if parsed.username or parsed.password:
        raise ConfigError(f"{name}.origin must not embed credentials, got {value!r}")
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    host = parsed.hostname.lower()
    if ":" in host:                       # IPv6 literal: restore the brackets
        host = f"[{host}]"
    origin = f"{parsed.scheme}://{host}"
    # Omit the port only when it is the scheme default.
    if port != (443 if parsed.scheme == "https" else 80):
        origin += f":{port}"
    # Path prefixes are allowed (reverse proxies / Tailscale Serve mappings);
    # a trailing slash is normalized away so ``origin + "/v1/models"`` composes.
    origin += parsed.path.rstrip("/")
    return origin


def _validate_models(models_raw, where: str, server_name: str,
                     seen_aliases: dict[str, str]):
    """Validate a server's optional ``models`` list.

    Entries declare per-model policy: ``id`` (the backend model ID exactly as
    served), an optional config-level ``alias`` pinned to this (server, model)
    pair, ``enabled`` (false persists an exclusion across rediscovery),
    ``monitor`` and an optional ``display_name`` — the explicitly approved
    human-readable public label (P1.13). ``models=None`` (no entries) keeps the
    default behavior: every discovered model is published, enabled and
    monitored, and clients see the opaque public ID as its label fallback.
    """
    if models_raw is None:
        return None
    if not isinstance(models_raw, list):
        raise ConfigError(f"{where}.models must be a list, got {type(models_raw).__name__}")
    models = []
    seen_ids: set[str] = set()
    for index, m_entry in enumerate(models_raw):
        mwhere = f"{where}.models[{index}]"
        if not isinstance(m_entry, dict):
            raise ConfigError(f"{mwhere} must be an object")
        extra = set(m_entry) - _MODEL_KEYS
        if extra:
            raise ConfigError(f"{mwhere}: unknown keys {', '.join(sorted(extra))}")

        model_id = m_entry.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ConfigError(f"{mwhere}.id must be a non-empty string")
        model_id = model_id.strip()
        if model_id in seen_ids:
            raise ConfigError(f"{mwhere}.id duplicates {model_id!r} on {server_name!r}")
        seen_ids.add(model_id)

        alias = m_entry.get("alias")
        if alias is not None:
            if not isinstance(alias, str) or not _SAFE_NAME.match(alias):
                raise ConfigError(
                    f"{mwhere}.alias must match {_SAFE_NAME.pattern}, got {alias!r}")
            # Reserve both generated formats even while a worker is absent.
            # Validation must be independent of discovery and secret storage.
            if re.fullmatch(r"(?:m_|[a-z0-9-]+-)?[a-z2-7]{16}", alias):
                raise ConfigError(
                    f"{mwhere}.alias {alias!r} matches a reserved computed "
                    "model ID; choose a different alias")
            if alias in seen_aliases:
                raise ConfigError(
                    f"{mwhere}.alias {alias!r} duplicates the alias on {seen_aliases[alias]!r}")
            seen_aliases[alias] = server_name

        # P1.13 revision: the explicitly approved human-readable public label.
        # Native Strata is the source of truth for model names — when this is
        # omitted, clients see the native model's own name (the safe native id
        # when the native reports no name). An approved label here takes
        # precedence. Unlike the alias it is a display value, not a routing
        # key: duplicates across servers are allowed (two workers serving the
        # same model may carry the same label). Non-empty string only; stored
        # stripped. The safety check (an infrastructure-bearing label never
        # becomes a public label) is resolved by the registry at publication,
        # exactly like server display names — an unsafe label falls back with
        # a local warning, it is never rejected here.
        display_name = m_entry.get("display_name")
        if display_name is not None:
            if not isinstance(display_name, str) or not display_name.strip():
                raise ConfigError(
                    f"{mwhere}.display_name must be a non-empty string, "
                    f"got {display_name!r}")
            display_name = display_name.strip()

        enabled = m_entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{mwhere}.enabled must be true or false, got {enabled!r}")
        monitor = m_entry.get("monitor", True)
        if not isinstance(monitor, bool):
            raise ConfigError(f"{mwhere}.monitor must be true or false, got {monitor!r}")

        models.append(ModelConfig(id=model_id, alias=alias,
                                  enabled=enabled, monitor=monitor,
                                  display_name=display_name))
    return tuple(models)


def _validate_capabilities(raw, where: str):
    """Validate the optional per-server ``capabilities`` declaration (P2.7).

    Declares capabilities the worker does not report over HTTP (tool calling,
    reasoning). Booleans only; unknown keys rejected; an absent declaration
    leaves every declared capability unknown rather than guessed.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}.capabilities must be an object, "
                          f"got {type(raw).__name__}")
    extra = set(raw) - set(_CAPABILITY_KEYS)
    if extra:
        raise ConfigError(f"{where}.capabilities: unknown keys "
                          f"{', '.join(sorted(extra))}")
    out = {}
    for key in _CAPABILITY_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, bool):
            raise ConfigError(f"{where}.capabilities.{key} must be true or false, "
                              f"got {value!r}")
        out[key] = value
    return out or None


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

    # Owner decision (25 December 2026): the canonical name for the
    # per-client/per-server inference cap is ``max_streams_per_client_per_server``.
    # The legacy ``max_streams_per_ip`` is accepted as an alias when the
    # canonical key is absent; specifying both is rejected.
    if "max_streams_per_ip" in data:
        if "max_streams_per_client_per_server" in data:
            raise ConfigError(
                "max_streams_per_client_per_server and its legacy alias "
                "max_streams_per_ip cannot both be set "
                "(keep max_streams_per_client_per_server)"
            )
        data = dict(data)
        data["max_streams_per_client_per_server"] = data.pop("max_streams_per_ip")

    merged = dict(DEFAULTS)
    merged.update(data)

    listen = merged["listen"]
    if not isinstance(listen, str) or not listen.strip():
        raise ConfigError(f"listen must be a non-empty string, got {listen!r}")
    listen = listen.strip().lower()
    port = _check_port(merged["port"], "port")

    # P1.7: single-port mode is the default. ``public_read_only_port`` is read
    # from the raw document, never injected from a default: omitting it keeps
    # ``public_port`` None (one listener), an explicit value opts in to the
    # legacy dual listeners, and an explicit null is rejected as invalid.
    if "public_read_only_port" in data:
        public_port = _check_port(data["public_read_only_port"],
                                  "public_read_only_port")
        if public_port == port:
            raise ConfigError(
                f"public_read_only_port ({public_port}) must differ from port ({port})"
            )
    else:
        public_port = None

    api_key = merged["api_key"]
    if not isinstance(api_key, str) or not api_key.strip():
        raise ConfigError(
            "api_key must be a non-empty string in gateway.json "
            "(missing or empty key fields are rejected before serving)"
        )
    api_key = api_key.strip()

    # Presentation title: optional (omitted -> DEFAULT_PAGE_TITLE via DEFAULTS).
    # When present it must be a non-empty string; it is stored stripped.
    page_title = merged["pageTitle"]
    if not isinstance(page_title, str) or not page_title.strip():
        raise ConfigError(
            f"pageTitle must be a non-empty string, got {page_title!r} "
            f"(omit it to use {DEFAULT_PAGE_TITLE!r})"
        )
    page_title = page_title.strip()

    servers_raw = merged["servers"]
    if not isinstance(servers_raw, list):
        raise ConfigError(f"servers must be a list, got {type(servers_raw).__name__}")

    # Self-routing check against every listener this config actually opens.
    endpoint_keys = [_endpoint_key(listen, port)]
    if public_port is not None:
        endpoint_keys.append(_endpoint_key(listen, public_port))

    servers = []
    seen_names = set()
    seen_aliases: dict[str, str] = {}      # alias -> server name (unique config-wide)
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
        if _endpoint_key(parsed.hostname, parsed.port) in endpoint_keys:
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
            if not isinstance(value, str):
                raise ConfigError(f"{where}.api_key must be a string")
            # An empty inline backend key means anonymous access; only the
            # owner key stays mandatory. (A named environment variable that
            # is unset or empty still fails closed above.)
            server_key = value.strip() or None

        expected_model = entry.get("expected_model")
        if expected_model is not None:
            if not isinstance(expected_model, str) or not expected_model.strip():
                raise ConfigError(f"{where}.expected_model must be a non-empty string")
            expected_model = expected_model.strip()

        models = _validate_models(entry.get("models"), where, name, seen_aliases)
        capabilities = _validate_capabilities(entry.get("capabilities"), where)

        servers.append(
            ServerConfig(
                name=name,
                origin=origin,
                api_key=server_key,
                api_key_env=entry.get("api_key_env"),
                expected_model=expected_model,
                models=models,
                capabilities=capabilities,
            )
        )

    # Adaptive discovery bounds (DESIGN section 3): the base interval is
    # the per-server minimum and first backoff delay; the healthy cadence
    # is an explicit target or three times the base when omitted; the
    # maximum caps both backoff growth and the slow recovery probes of
    # offline workers. A maximum below the base is contradictory and
    # fails closed at validation, never at probe time.
    discovery_base = float(
        _check_positive_number(merged["discovery_interval_seconds"],
                               "discovery_interval_seconds")
    )
    discovery_max = float(
        _check_positive_number(merged["discovery_max_interval_seconds"],
                               "discovery_max_interval_seconds")
    )
    if discovery_max < discovery_base:
        raise ConfigError(
            f"discovery_max_interval_seconds ({discovery_max:g}) must be at "
            f"least discovery_interval_seconds ({discovery_base:g})"
        )
    healthy_raw = merged["discovery_healthy_interval_seconds"]
    discovery_healthy = (
        None if healthy_raw is None else
        float(_check_positive_number(healthy_raw,
                                     "discovery_healthy_interval_seconds"))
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
        max_streams_per_client_per_server=_check_nonnegative_integer(
            merged["max_streams_per_client_per_server"],
            "max_streams_per_client_per_server"),
        api_key=api_key,
        discovery_interval_seconds=discovery_base,
        discovery_healthy_interval_seconds=discovery_healthy,
        discovery_max_interval_seconds=discovery_max,
        probe_timeout_seconds=float(
            _check_positive_number(merged["probe_timeout_seconds"], "probe_timeout_seconds")
        ),
        page_title=page_title,
        servers=tuple(servers),
    )


@dataclass(frozen=True)
class ModelConfig:
    """Per-model policy declared in a server entry (optional).

    ``alias`` is pinned to this (server, model) pair config-wide; ``enabled``
    false persists an exclusion across rediscovery; ``monitor`` false opts the
    model out of telemetry sampling. ``display_name`` is the explicitly
    approved human-readable public label (P1.13 revision) — native Strata is
    the source of truth for model names, so when ``display_name`` is omitted
    clients see the native model's own name (the safe native id when the
    native reports no name); an approved label takes precedence. The registry
    resolves label safety at publication; an unsafe label never becomes a
    public label (it falls back with a local warning), exactly like server
    display names.
    """

    id: str
    alias: str | None = None
    enabled: bool = True
    monitor: bool = True
    display_name: str | None = None


@dataclass(frozen=True)
class ServerConfig:
    name: str
    origin: str
    api_key: str | None
    api_key_env: str | None = None
    expected_model: str | None = None
    models: tuple[ModelConfig, ...] | None = None
    #: P2.7: optional declared capabilities (``tools``/``reasoning`` booleans).
    #: The worker does not report these over HTTP; an absent declaration keeps
    #: them unknown. Verified worker data always wins for what it verifies.
    capabilities: dict | None = None

    @property
    def monitored(self) -> bool:
        """False only when model entries exist and every enabled one opts out
        of monitoring. ``models=None`` (no entries) means monitored."""
        if not self.models:
            return True
        return any(m.monitor for m in self.models if m.enabled)

    def alias_index(self) -> dict[str, tuple[str, str]]:
        """alias -> (server is implicit, model id); empty when none declared."""
        if not self.models:
            return {}
        return {m.alias: m.id for m in self.models if m.alias}


@dataclass(frozen=True)
class GatewayConfig:
    listen: str
    port: int
    #: P1.7: None = single-port mode (one listener, server-side auth). An
    #: explicit value opts in to the legacy dual-listener deployment.
    public_read_only_port: int | None
    metrics_interval_seconds: float
    history_seconds: float
    public_requests_per_minute_per_ip: int
    max_public_streams: int
    #: Inference cap per client identity PER resolved backend server (owner
    #: decision, 25 December 2026 — canonical name; the legacy config key
    #: ``max_streams_per_ip`` is accepted as an alias when it is absent).
    #: Zero means unlimited at the gateway; Strata Serve owns admission.
    max_streams_per_client_per_server: int
    api_key: str
    discovery_interval_seconds: float
    probe_timeout_seconds: float
    servers: tuple[ServerConfig, ...]
    #: Adaptive discovery (DESIGN section 3): healthy catalog cadence —
    #: None means three times ``discovery_interval_seconds`` (30 s with
    #: the default base). Clamped into [base, maximum] at probe time.
    discovery_healthy_interval_seconds: float | None = None
    #: Upper bound for backoff growth and offline recovery probes
    #: (>= ``discovery_interval_seconds``, enforced at validation).
    discovery_max_interval_seconds: float = 300.0
    #: Presentation title for every rendered page (browser tab + header).
    #: Omitted from gateway.json -> DEFAULT_PAGE_TITLE.
    page_title: str = DEFAULT_PAGE_TITLE
    source_path: str = ""


def _decode_config_text(raw: bytes, path):
    """Decode raw file bytes. Windows editors commonly prepend a byte-order
    mark: PowerShell's Set-Content -Encoding utf8 writes a UTF-8 BOM and
    Out-File defaults to UTF-16. Accept both; plain UTF-8 without a mark
    decodes unchanged."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    try:
        return json.loads(text, object_pairs_hook=_dup_keys_hook)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} is not valid text (expected UTF-8): {exc}"
                          ) from exc


def detect_encoding(raw: bytes) -> str:
    """The encoding a file was written in, so the management CLI can save a
    candidate back in the same encoding (BOM preservation)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    if raw[:3] == b"\xef\xbb\xbf":
        return "utf-8-sig"
    return "utf-8"


def read_config_data(path):
    """Read and JSON-decode gateway.json WITHOUT schema validation; duplicate
    key fields are still rejected. The management CLI edits the raw document
    and validates a complete candidate before saving it."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    return _decode_config_text(raw, str(path))


def load_config(path, env=None):
    """Read and validate gateway.json. Raises ConfigError on any problem."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    data = _decode_config_text(raw, str(path))
    config = validate_config(data, env=env)
    return GatewayConfig(**{**config.__dict__, "source_path": str(path)})


def example_config() -> dict:
    """The sample configuration, for gateway.json.example and tests.

    P1.7: single-port mode — ``public_read_only_port`` is omitted, so one
    listener serves public monitoring and authenticated admin/inference.
    Legacy dual listeners: add an explicit ``public_read_only_port``.

    P1.13 revision: ``pageTitle`` sets the browser-tab title and page header
    of every page (omitted -> ``Strata Gateway``); the per-model ``models``
    entry demonstrates ``display_name`` — the explicitly approved
    human-readable public label. Native Strata is the source of truth for
    model names, so omitting it publishes the native model's own name.
    """
    return json.loads(
        """
        {
           "listen": "127.0.0.1",
           "port": 8080,
           "metrics_interval_seconds": 1,
          "history_seconds": 900,
          "public_requests_per_minute_per_ip": 120,
          "max_public_streams": 32,
          "max_streams_per_client_per_server": 0,
          "api_key": "owner-secret",
          "pageTitle": "Strata Gateway",
          "discovery_interval_seconds": 10,
          "discovery_healthy_interval_seconds": 30,
          "discovery_max_interval_seconds": 300,
          "probe_timeout_seconds": 3,
           "servers": [
             {
               "name": "local",
               "origin": "http://127.0.0.1:8081",
               "api_key": "",
               "expected_model": "qwen4-iq3-s",
               "models": [
                 {"id": "qwen4-iq3-s", "alias": "local-qwen4",
                  "enabled": true, "monitor": true,
                  "display_name": "Qwen4 IQ3"}
               ],
               "capabilities": {"tools": true, "reasoning": true}
             },
             {
               "name": "remote",
               "origin": "https://worker.example.ts.net",
               "api_key_env": "STRATA_REMOTE_KEY",
               "expected_model": "qwen4-iq3-s",
               "models": [
                 {"id": "qwen4-iq3-s", "enabled": true, "monitor": true}
               ],
               "capabilities": {"tools": true, "reasoning": false}
             }
           ]
        }
        """
    )
