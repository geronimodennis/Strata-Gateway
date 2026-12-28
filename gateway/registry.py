"""Server registry: discovery, health states and the immutable route snapshot.

Plan Phase 2 behaviour:
- Poll every origin's ``GET /v1/models`` concurrently on startup; afterwards
  each worker is probed on its own ADAPTIVE schedule (DESIGN section 3):
  healthy workers at the longer catalog interval
  (``discovery_healthy_interval_seconds``, default three times the
  ``discovery_interval_seconds`` base), failing workers on bounded
  exponential backoff up to ``discovery_max_interval_seconds``, offline
  workers as slow bounded recovery probes only, and one coalesced immediate
  refresh on recovery or a model-identity mismatch — every scheduled delay
  jittered +/-20% so workers never probe in synchronized bursts. A short
  ``GET /status`` distinguishes ready from busy. Probes never trigger
  generation.
- Publish opaque secret-derived public IDs (``gateway.ids``, P0.6) and verified
  limits; accept only valid model IDs; reject collisions defensively.
- P1.17/P2.7: every route carries sanitized per-model capabilities — the
  worker's verified ``architecture`` modalities (vision, image generation)
  from ``/v1/models``, plus native ``/props`` evidence for tool calling and
  reasoning (P2.7 follow-up, 21 December 2026): ``chat_template_caps``
  ``supports_tool_calls`` proves tool-call rendering and
  reasoning requires a generation flag or a verified generation branch, both
  applied ONLY to the route whose model matches the worker's loaded
  ``model_alias`` (model-matched native evidence — never from names or
  context size). Explicit config declarations fill what native evidence
  leaves unknown; native evidence takes precedence when present. The
  model family's reasoning-effort vocabulary is derived from the worker's
  own ``/props`` chat template definition (the levels its template accepts
  — never a hardcoded per-model list) and the currently selected level
  from the worker's shared settings; support stays true even when the
  selected level is ``off``. Unknown stays unknown; the catalog is
  refreshed with every discovery cycle, so reloads, model switches and worker
  restarts republish it automatically (the snapshot IS the cache —
  catalog reads never probe upstream).
- P1.13 revision (21 December 2026): native Strata is the source of truth for
  model metadata. Discovery stores each worker's OWN ``/v1/models`` entry on
  the route — sanitized server-side (credentials, addresses, paths and other
  infrastructure references replaced) — and the catalog publishes it with only
  the gateway-required overrides: the stable opaque ``id`` and the client
  display ``name`` (:func:`public_label`). The native model id stays server-
  side on the route for upstream routing; a safe human-readable native id is
  published in ``name`` before ``id`` is overridden.
- Owner decision (21 December 2026): readable public model IDs
  ``{model}-{server}-{computed-id}`` (gateway.ids.readable_model_id) are
  computed once per publication (:meth:`Registry._merge`) from the sanitized
  native model name and the approved server display name, followed by the
  FULL secret-derived token (``m_`` prefix stripped). The readable ID is the
  advertised catalog ``id``; the opaque ``m_`` token stays a valid routing
  key and both resolve to the SAME published route (snapshot.readable). The
  client display ``name`` (:func:`public_label`) appends the worker display
  name — ``"model (worker)"`` — so every model-worker combination is
  distinct. IDs are routing identifiers, never credentials; lookup is by the
  FULL identifier only, never by parsing the readable parts.
- Track ``starting``/``ready``/``busy``/``unloaded``/``unauthorized``/
  ``unreachable``/``incompatible`` per server. Failed routes stay visible with
  their last success time but are excluded from new traffic; a valid probe
  recovers them.
- Config validation reserves generated ID formats even while a worker is
  offline. Publication also checks actual IDs against aliases. Lookup uses the
  FULL identifier only — parsed labels are never trusted for routing.
- The snapshot is swapped atomically under one lock; backend admission (including
  the cached ``expected_model`` pre-filter) takes the same lock. The lock does
  NOT serialize a worker load — the worker can swap models between discovery
  and dispatch — so ``verify_worker_model`` (P0.5) proves the worker's loaded
  model at dispatch time, before any token is generated.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field, replace
from enum import Enum

import aiohttp

from .config import ConfigError, GatewayConfig, ServerConfig
from .ids import (FALLBACK_SECRET, IdError, load_or_create_secret, public_id,
                  readable_model_id, server_label, worker_revision)
from .redact import (ErrorSanitizer, ServerDirectory, classify_infrastructure,
                     is_infrastructure_like_name, normalize_origin)

log = logging.getLogger("gateway.registry")


class ServerState(str, Enum):
    STARTING = "starting"
    READY = "ready"
    BUSY = "busy"
    UNLOADED = "unloaded"
    UNAUTHORIZED = "unauthorized"
    INCOMPATIBLE = "incompatible"
    UNREACHABLE = "unreachable"


#: States whose routes accept new traffic. Busy workers stay visible and routable.
ROUTABLE_STATES = frozenset({ServerState.READY, ServerState.BUSY, ServerState.UNLOADED})

#: DESIGN section 3: with no explicit ``discovery_healthy_interval_seconds``,
#: a healthy worker is probed this many times the ``discovery_interval_seconds``
#: base apart (10 s base -> 30 s catalog interval — inside the design's
#: 30-60 s target range, and longer than the old fixed 10 s all-worker poll).
DISCOVERY_HEALTHY_FACTOR = 3.0

#: Jitter applied to every scheduled probe delay (DESIGN section 3): the
#: delay scales into [1-0.2, 1+0.2] of its value from the injected random
#: source, so independent workers never drift into synchronized bursts.
DISCOVERY_JITTER = 0.2

#: Outcomes of the opt-in worker identity check (P0.5). ``verify_worker_model``
#: returns one of these; the proxy maps stale -> 409 ``stale_identity`` and
#: unknown -> 503 ``identity_unverified``.
WORKER_IDENTITY_OK = "ok"          # the worker confirms it serves the expectation
WORKER_IDENTITY_STALE = "stale"    # the worker serves a different model (or none)
WORKER_IDENTITY_UNKNOWN = "unknown"  # the probe failed: identity unproven


@dataclass(frozen=True)
class Route:
    public_id: str
    server: str
    model_id: str
    #: P1.13: the explicitly approved human-readable public label for this
    #: route (``servers[].models[].display_name``), already resolved for
    #: safety at publication — an infrastructure-bearing label never reaches
    #: this field. ``None`` means no approved label exists and clients fall
    #: back to :func:`public_label` (the native name, the safe native label
    #: or the opaque ``public_id``). Never derived from the alias, the raw
    #: backend id, a path or a network address (P0.6).
    display_name: str | None = None
    #: P1.13 revision: the worker's OWN ``/v1/models`` entry for this route —
    #: the native Strata model object, sanitized server-side at discovery
    #: (credentials, addresses, filesystem paths and other infrastructure
    #: references replaced). Native Strata is the source of truth for model
    #: metadata: the catalog publishes this object with only the gateway-
    #: required overrides (the opaque ``id`` and the display ``name``).
    #: ``None`` only for synthetic routes (stale alias identity) that are
    #: never published as catalog entries.
    native: dict | None = None
    #: P1.13 revision: the safe human-readable label derived from the native
    #: model id at discovery — the native ``id`` itself when it carries no
    #: infrastructure (P0.6/P1.13), ``None`` when it does (an address-shaped
    #: id never becomes a public label; the owner is warned server-side). The
    #: raw id stays server-side on :attr:`model_id` for upstream routing.
    native_label: str | None = None
    context: int | None = None
    output_limit: int | None = None
    published_at: float = 0.0
    #: P1.17/P2.7: sanitized per-model capabilities from the worker's own
    #: ``/v1/models`` entry (verified) plus native ``/props`` evidence and
    #: explicit config declarations (P2.7). Keys: ``input_modalities``,
    #: ``output_modalities`` (lists or None), ``vision``,
    #: ``image_generation`` (bool or None — verified), ``tool_calling``,
    #: ``reasoning`` (bool or None — native ``/props`` ``chat_template_caps``
    #: when the worker reports them for THIS model; config declarations fill
    #: what native evidence leaves unknown). Unknown stays None; support is
    #: never inferred from a model name or context size.
    capabilities: dict = field(default_factory=dict)
    #: P2.7 follow-up: the model family's reasoning-effort evidence from the
    #: worker's own ``/props`` — ``{"supported": [levels] | None,
    #: "selected": level | None}``. ``supported`` is the vocabulary the
    #: worker's chat template itself accepts (derived from its template
    #: definition, never a hardcoded per-model list); ``selected`` is the
    #: worker's current shared-default level. Support stays true even when
    #: the selected level is ``off``. ``None`` when the worker reports no
    #: template evidence for this model (unknown stays unknown).
    effort: dict | None = None
    #: Owner decision (21 December 2026): the readable public model ID
    #: ``{model}-{server}-{computed-id}`` — the sanitized native model name
    #: and the approved server display name (both normalized, URL-safe)
    #: followed by the FULL secret-derived token (the ``m_`` prefix
    #: stripped). Computed once at publication (:meth:`Registry._merge`),
    #: never per request; the opaque :attr:`public_id` stays the
    #: backward-compatible routing key and both resolve through the
    #: registry. ``None`` only for synthetic routes (never published).
    readable_id: str | None = None
    #: The approved server display name for this route's worker
    #: (:meth:`Registry.safe_display_name`) — the same value the client
    #: surfaces carry, resolved at publication. ``public_label`` appends it
    #: in parentheses so every model-worker combination has a distinct
    #: human-readable name. ``None`` only for synthetic routes.
    server_display: str | None = None


@dataclass(frozen=True)
class ServerInfo:
    name: str
    origin: str
    state: ServerState = ServerState.STARTING
    routes: tuple[Route, ...] = ()
    last_probe: float | None = None
    last_success: float | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    busy_detail: dict = field(default_factory=dict)
    #: P1.8: the monitoring channel's own outcome, independent of the routing
    #: ``state``. ``"ok"`` — /status answered with the busy flag; ``"unknown"``
    #: — a 200 without phase evidence; ``"unsupported"`` — the optional
    #: monitoring endpoint is absent (404/405; routes stay valid);
    #: ``"unauthorized"``/``"forbidden"`` — the worker rejected the configured
    #: credentials on its monitoring channel; ``"unavailable"`` — another
    #: status or a network failure; ``None`` — not probed. A failed monitoring
    #: endpoint never masks inference availability, and inference availability
    #: never masks a failed monitoring channel.
    monitoring: str | None = None


@dataclass(frozen=True)
class RegistrySnapshot:
    """Immutable view handed to routing, dashboard and public payloads."""

    published_at: float
    servers: tuple[ServerInfo, ...]
    routes: dict[str, Route]  # routable public IDs only
    #: Owner decision (21 December 2026): the same routable routes keyed by
    #: their readable IDs — the backward-compatible lookup table admission
    #: and catalog detail resolve against. Lookup is by FULL identifier:
    #: the readable model/server portions are never parsed or trusted on
    #: their own.
    readable: dict[str, Route] = field(default_factory=dict)

    def server(self, name: str) -> ServerInfo | None:
        for info in self.servers:
            if info.name == name:
                return info
        return None


class UnknownModel(KeyError):
    """No route with this public ID exists."""


def public_label(route: Route) -> str:
    """The client-facing human-readable label for a route (P1.13 revision).

    Resolution priority — every step is already safety-resolved server-side,
    so an infrastructure-bearing value never reaches a client:

    1. the explicitly approved config label (``servers[].models[].
       display_name``), when the owner set one;
    2. the native model's own ``name`` — native Strata is the source of
       truth for model metadata (sanitized at discovery);
    3. the safe label derived from the worker's own native model id
       (:attr:`Route.native_label`), published when the native reports no
       ``name`` and its id carries no infrastructure;
    4. the opaque public ID — the stable fallback (P0.6).

    Owner decision (21 December 2026): the approved server display name
    (:attr:`Route.server_display`, resolved at publication) is appended as
    ``"label (worker)"`` so identical models served by multiple workers are
    distinguishable; ``None`` (synthetic routes) leaves the bare label."""
    if route.display_name:
        label = route.display_name
    else:
        native = route.native or {}
        name = native.get("name")
        if isinstance(name, str) and name.strip():
            label = name
        else:
            label = route.native_label or route.public_id
    if route.server_display:
        return f"{label} ({route.server_display})"
    return label


def _id_label(route: Route) -> str | None:
    """The readable model component of a route's public ID (owner decision,
    21 December 2026: "use the sanitized native model name").

    Priority — the sanitized native ``name`` first, then the safe native id
    (:attr:`Route.native_label`, already infrastructure-checked at
    discovery), then the approved config label. ``None`` when no readable
    component exists: the ID falls back to the bare computed token. The raw
    backend id and the alias are never label sources (P0.6)."""
    native = route.native or {}
    name = native.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    if route.native_label:
        return route.native_label
    return route.display_name


class ServerUnavailable(Exception):
    """The route exists but its server is not accepting new traffic."""

    def __init__(self, route: Route, state: ServerState):
        super().__init__(f"{route.public_id} on {route.server} is {state.value}")
        self.route = route
        self.state = state


class StaleIdentity(Exception):
    """The backend no longer serves the model the route promises (or an
    ``expected_model`` mismatch). Triggers a discovery refresh."""

    def __init__(self, route: Route, expected: str | None, message: str | None = None):
        super().__init__(message if message is not None else
                         f"{route.public_id}: backend identity is stale "
                         f"(expected {expected!r})")
        self.route = route
        self.expected = expected


class AmbiguousIdError(ConfigError):
    """R1 (P0): a config alias collides with a computed public ID of a
    DIFFERENT (server, model) pair — the identifier has two resolution rules
    that disagree. The ambiguous revision is rejected and the previously
    published world stays intact; a hot reload records the apply failure and
    keeps the last valid configuration active until the alias is renamed.
    Raised by :meth:`Registry._merge` at publication; an alias equal to its
    OWN pin's computed ID is consistent and never raises."""


def _first_present(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _capabilities_from_entry(entry: dict) -> dict:
    """P1.17/P2.7: the verified per-model capabilities from one ``/v1/models``
    entry — the worker's own report, nothing inferred.

    ``architecture`` carries the input/output modalities (the real workers
    report ``["text", "image"]`` inputs for vision models); vision and image
    generation derive from them. Tool calling and reasoning have no signal in
    the ``/v1/models`` entry itself — the worker's ``/props`` evidence fills
    them during discovery (``_native_caps_from_props`` below), and config
    declarations fill what native evidence leaves unknown (P2.7).
    """
    architecture = entry.get("architecture")
    architecture = architecture if isinstance(architecture, dict) else {}
    input_mods = architecture.get("input_modalities")
    output_mods = architecture.get("output_modalities")
    input_mods = [m for m in input_mods if isinstance(m, str)] \
        if isinstance(input_mods, list) else None
    output_mods = [m for m in output_mods if isinstance(m, str)] \
        if isinstance(output_mods, list) else None
    vision = ("image" in input_mods) if input_mods else None
    image_gen = ("image" in output_mods) if output_mods else None
    return {"input_modalities": input_mods, "output_modalities": output_mods,
            "vision": vision, "image_generation": image_gen,
            "tool_calling": None, "reasoning": None}


#: A chat template's own reasoning-effort membership check — the template
#: source validates ``reasoning_effort`` against a literal tuple of the
#: levels it accepts (Qwen4: ``reasoning_effort not in ('xhigh', 'high',
#: 'low', 'off')``). Deriving the vocabulary from the template definition
#: keeps it model-family-specific with no hardcoded model names and no
#: template execution; anything else stays unknown (None).
_EFFORT_MEMBERSHIP = re.compile(
    r"reasoning_effort\s+(?:not\s+)?in\s*\(\s*"
    r"((?:'[^']*'|\"[^\"]*\")(?:\s*,\s*(?:'[^']*'|\"[^\"]*\"))*)\s*\)")
_EFFORT_WORD = re.compile(r"'([^']*)'|\"([^\"]*)\"")


def _template_code(source):
    if not isinstance(source, str) or len(source) > 512_000:
        return ""
    code = re.sub(r"\{#.*?#\}", "", source, flags=re.S)
    return "" if "{#" in code or re.search(r"\{%-?\s*raw\b", code) else code


def _effort_levels_from_template(source: str) -> list[str] | None:
    """The reasoning-effort levels the worker's chat template accepts.

    P2.7 follow-up: parse the template's own membership check over
    ``reasoning_effort`` — the vocabulary is the model family's, defined by
    the template itself. Quoted words keep their order, duplicates collapse,
    empty/unknown shapes yield None (never an empty list: unknown stays
    unknown). The template is never executed and never published — only the
    derived level words leave the gateway.
    """
    if not isinstance(source, str) or not source:
        return None
    match = _EFFORT_MEMBERSHIP.search(_template_code(source))
    if match is None:
        return None
    words: list[str] = []
    for found in _EFFORT_WORD.finditer(match.group(1)):
        word = (found.group(1) if found.group(1) is not None
                else found.group(2) or "")
        word = word.strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", word) or len(words) >= 32:
            return None
        if word not in words:
            words.append(word)
    return words or None


def _native_caps_from_props(props: dict) -> dict:
    """P2.7: the tool/reasoning evidence from the worker's ``/props``.

    Strata's supports_preserve_reasoning probes rendering of a past turn.
    For generation, require explicit support or the validated effort
    vocabulary together with conditional opening/closing of a thinking turn.
    """
    caps = props.get("chat_template_caps")
    caps = caps if isinstance(caps, dict) else {}

    def flag(key: str):
        value = caps.get(key)
        return value if isinstance(value, bool) else None

    reasoning = flag("supports_reasoning")
    source = _template_code(props.get("chat_template"))
    levels = _effort_levels_from_template(source)
    if reasoning is None and levels and "off" in levels and len(levels) > 1:
        compact = " ".join(source.replace("{%-", "{%").replace("-%}", "%}")
                           .replace("{{-", "{{").replace("-}}", "}}").split())
        if ("{% if reasoning_effort is not none and reasoning_effort not in (" in compact
                and "{{ raise_exception(" in compact and (
                    "{% if enable_thinking %}<think>{% else %}<think></think>{% endif %}" in compact
                    or ("{% if add_generation_prompt %}" in compact and
                        "{{ '<think>' }} {% if effort == 'off' %} {{ '</think>' }} {% endif %}"
                        in compact))):
            reasoning = True
    return {"tool_calling": flag("supports_tool_calls"), "reasoning": reasoning}


def _selected_effort(settings_payload) -> str | None:
    """P2.7: the worker's currently selected reasoning-effort level.

    The level comes from the worker's OWN shared client defaults (native
    ``GET /settings`` → ``defaults.reasoning_effort``) — the value the worker
    applies to requests that do not specify one. Only a non-empty string
    counts; anything else stays None (unknown). The value is published
    verbatim — never interpreted against the template vocabulary, and never
    conflated with support: a model can support reasoning at level ``off``
    while the selected level is ``off``."""
    if not isinstance(settings_payload, dict):
        return None
    defaults = settings_payload.get("defaults")
    defaults = defaults if isinstance(defaults, dict) else {}
    value = defaults.get("reasoning_effort")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value.strip()):
        return value.strip()
    return None


def _limits_from_model(entry: dict) -> tuple[int | None, int | None]:
    meta = entry.get("meta") or {}
    llamaswap = meta.get("llamaswap") or {}
    limit = entry.get("limit") or {}
    context = _first_present(
        entry.get("max_model_len"), entry.get("context_length"),
        entry.get("max_context_length"), meta.get("n_ctx"), limit.get("context"),
    )
    output = _first_present(limit.get("output"), llamaswap.get("max_output_tokens"))
    return (context if type(context) is int and 0 <= context < 2**63 else None,
            output if type(output) is int and 0 <= output < 2**63 else None)


@dataclass
class _DiscoveryState:
    """Per-server adaptive discovery state (DESIGN section 3).

    One entry per configured worker, created on first sight (due
    immediately) and kept across probe rounds. ``next_probe_at`` is the
    monotonic due time of the next scheduled catalog probe;
    ``last_attempt`` / ``last_success`` bracket the probe history;
    ``consecutive_failures`` drives the bounded exponential backoff;
    ``stale`` records a catalog-identity contradiction whose first retry
    is due immediately (cleared only by the next successful probe);
    ``identities`` is the sorted model-id set of the last proven catalog;
    ``in_flight`` mirrors whether a catalog probe of this worker is
    running right now — the single-flight probe itself lives in
    ``Registry._probe_tasks``, and every probe updates this state exactly
    once when its task finishes."""

    next_probe_at: float = 0.0
    last_attempt: float | None = None
    last_success: float | None = None
    consecutive_failures: int = 0
    stale: bool = False
    identities: tuple[str, ...] = ()
    in_flight: bool = False


class Registry:
    def __init__(self, config: GatewayConfig, session: aiohttp.ClientSession | None = None,
                 id_secret: bytes | None = None):
        self._config = config
        self._session = session
        self._owns_session = session is None
        # P0.6: the dedicated persistent secret behind the opaque public IDs.
        # Explicit injection wins (tests); otherwise the secret file next to
        # the config is loaded or created; without a source path the
        # deterministic fallback applies. The secret survives hot reloads
        # (apply_config swaps _config only) and owner-key rotation, so public
        # IDs stay stable across restarts.
        if id_secret is not None:
            self._id_secret = id_secret
        elif config.source_path:
            self._id_secret = load_or_create_secret(config.source_path)
        else:
            self._id_secret = FALLBACK_SECRET
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        #: In-flight catalog probes keyed by server name -> (generation,
        #: task): ONE catalog probe per server at a time (DESIGN section 3 —
        #: two catalog probes of the same worker never overlap). Concurrent
        #: discovery rounds join the in-flight probe of the SAME generation;
        #: a different generation is never joined (P0.2: replacement origins
        #: and credentials must be proven fresh).
        self._probe_tasks: dict[str, tuple[int, asyncio.Task]] = {}
        #: Single-flight immediate-refresh tasks keyed by server name: a
        #: burst of identity failures shares ONE refresh coroutine and one
        #: publication per server instead of one coroutine per trigger
        #: (review finding, 28 December 2026). Cleared by its completion
        #: callback on success, failure, cancellation and generation
        #: change; ``stop()`` cancels and drains whatever is left.
        self._refresh_tasks: dict[str, asyncio.Task] = {}
        #: Adaptive discovery state per server (DESIGN section 3): schedule,
        #: backoff, stale flag, known model identities and in-flight
        #: mirror. Updated exactly once per finished single-flight probe.
        self._discovery: dict[str, _DiscoveryState] = {}
        #: Injectable monotonic clock and jitter source: tests drive the
        #: schedule deterministically without waiting real seconds and pin
        #: the jitter factor to prove its bounds.
        self._clock = time.monotonic
        self._random = random.Random()
        #: Bumped on every config replacement. In-flight probes capture the
        #: generation before they start and yield their results when the
        #: generation has moved on, so an old probe can never overwrite the
        #: state of a newer configuration (P0.2).
        self._generation = 0
        #: The generation of the config that ``_by_name`` and the alias index
        #: belong to. ``apply_config`` swaps ``_config`` immediately but
        #: stages ``_by_name`` with the snapshot at publication, so admission
        #: during replacement discovery never pairs old routes with
        #: replacement credentials (P0.2).
        self._by_name_gen = 0
        self._alias_index: dict[str, tuple[str, str]] = {}
        self._alias_generation = -1
        self._snapshot = RegistrySnapshot(
            published_at=time.time(),
            servers=tuple(
                ServerInfo(name=s.name, origin=s.origin, state=ServerState.STARTING)
                for s in config.servers
            ),
            routes={},
        )
        self._by_name = {s.name: s for s in config.servers}
        #: Safe client-facing display names, keyed by the internal name
        #: (owner directive, 20 December 2026): an approved logical label
        #: passes through; a name that carries infrastructure itself falls
        #: back to the opaque worker label. Staged with the snapshot at
        #: publication (P0.2), so every surface observes one coherent world.
        self._display_names: dict[str, str] = {}
        #: Server-side address -> display-name directory for server-aware
        #: error sanitization. Rebuilt at publication; never client-facing.
        self._redact_dir = ServerDirectory()
        #: Configured credential values (owner key + worker keys) replaced
        #: verbatim wherever they would leak into a diagnostic.
        self._secret_values: tuple[str, ...] = ()
        #: Internal names already warned about locally (once per name).
        self._warned_names: set[str] = set()
        #: Unsafe model labels already warned about locally (once per label,
        #: P1.13): an infrastructure-bearing display_name falls back to the
        #: opaque public ID and the owner is warned server-side only.
        self._warned_labels: set[str] = set()
        #: R1: the last discovery rejection signature, logged once per change
        #: so a periodically ambiguous config does not spam the log.
        self._last_probe_error: str | None = None
        self._rebuild_presentation(config)

    def generation(self) -> int:
        """The current config generation; components sample it around network
        waits and discard results taken against an older generation."""
        return self._generation

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="gateway-discovery")

    async def apply_config(self, config: GatewayConfig) -> None:
        """Hot reload: swap the config, rebind server entries and re-probe.

        The config swap happens under the same lock admission uses, and the
        generation counter invalidates in-flight probes: results taken against
        the previous configuration yield to this replacement instead of
        overwriting it. P0.2: ``_by_name`` is NOT swapped here — the server
        entries are staged together with the new snapshot at publication
        (:meth:`_publish`), so an admit during replacement discovery resolves
        against one coherent revision (old routes with old origins and
        credentials) instead of pairing old routes with replacement
        credentials. Only affected components change: the outbound session is
        kept, the discovery loop picks up the new interval on its next
        wake-up, and a removed server drops out of routing at publication
        (new requests get 404/503) while in-flight requests keep the server
        object they were admitted with, so they drain gracefully.
        """
        async with self._lock:
            previous = self._config
            self._generation += 1
            generation = self._generation
            self._config = config
        try:
            await self.probe_all()
        except AmbiguousIdError:
            async with self._lock:
                if generation == self._generation:
                    self._config = previous
                    self._generation += 1
            raise

    def _publish(self, snapshot: RegistrySnapshot, config: GatewayConfig,
                 generation: int) -> None:
        """Stage one coherent revision under the caller's lock hold (P0.2).

        The published snapshot, the server entries it routes through and the
        alias index all flip together, tagged with the generation of the
        config they were probed against. Admission, telemetry and routing
        therefore never observe a half-applied world: old routes never pair
        with replacement origins or credentials, and a removed server leaves
        routing only when its routes leave the published world.
        """
        self._snapshot = snapshot
        self._by_name = {s.name: s for s in config.servers}
        self._by_name_gen = generation
        self._alias_generation = -1      # the alias index rebuilds on demand
        self._rebuild_presentation(config)

    def _display_map(self, config: GatewayConfig) -> dict[str, str]:
        """Safe client-facing display names for one config revision: an
        approved logical label passes through; a name that carries
        infrastructure itself falls back to the opaque worker label
        (owner directive, 20 December 2026)."""
        origin_hosts = frozenset(
            (normalize_origin(s.origin) or ("", "", 0, ""))[1]
            for s in config.servers)
        return {s.name: (server_label(self._id_secret, s.name)
                         if is_infrastructure_like_name(s.name, origin_hosts)
                         else s.name)
                for s in config.servers}

    def _rebuild_presentation(self, config: GatewayConfig) -> None:
        """Rebuild the client-facing presentation state from one config
        revision (owner directive, 20 December 2026).

        Called at construction and at every publication, so safe display
        names, the server-aware redaction directory and the credential
        canaries always belong to one coherent revision — hot reloads,
        worker replacement and admission never observe a stale mapping.

        A configured name that carries infrastructure itself (an IP, a
        hostname, a URL, a connection string) never becomes a display name:
        it falls back to the opaque worker label, and the owner is warned
        locally about it. Internal identity and routing keep the raw name."""
        origin_hosts = frozenset(
            (normalize_origin(s.origin) or ("", "", 0, ""))[1]
            for s in config.servers)
        unsafe = [s.name for s in config.servers
                  if is_infrastructure_like_name(s.name, origin_hosts)]
        self._display_names = self._display_map(config)
        self._redact_dir = ServerDirectory(
            (server.name, server.origin, self._display_names[server.name])
            for server in config.servers)
        secrets = {config.api_key} if config.api_key else set()
        secrets.update(server.api_key for server in config.servers
                       if server.api_key)
        self._secret_values = tuple(sorted(secrets, key=len, reverse=True))
        # Warn the owner locally (never on a client surface) about names that
        # carry infrastructure; once per name, only when it actually changes.
        for name in unsafe:
            if name not in self._warned_names:
                self._warned_names.add(name)
                log.warning("server name %r carries an upstream address; "
                            "clients see the opaque label %s — rename it to a "
                            "logical label to show a readable name",
                            name, self._display_names[name])

    def safe_display_name(self, name: str) -> str:
        """The client-facing display name for a configured worker.

        An approved logical label (``strata-ally``) passes through unchanged;
        a name that carries infrastructure itself is replaced with the opaque
        worker label — an address-based name never becomes a display name,
        and an address-based display name never replaces another address.
        Internal identity, routing and the opaque ``s_``/``m_``/``w_`` tokens
        are unaffected. A name absent from the live config (a removed worker
        draining an in-flight request) falls back to its opaque label."""
        display = self._display_names.get(name)
        if display is not None:
            return display
        return server_label(self._id_secret, name)

    def resolve_server(self, ref: str) -> str | None:
        """Resolve a raw configured name OR a safe display name to the raw
        name (worker-settings lookups accept either). ``None`` when unknown."""
        if ref in self._by_name:
            return ref
        for raw, display in self._display_names.items():
            if display == ref:
                return raw
        return None

    def redaction_directory(self) -> ServerDirectory:
        """The live server-side address -> display-name directory."""
        return self._redact_dir

    def error_sanitizer(self) -> ErrorSanitizer:
        """One published revision's server-aware sanitization bundle: the
        directory plus the configured credential canaries. Handed to the
        proxy per request; never serialized to any client."""
        return ErrorSanitizer(self._redact_dir, self._secret_values)

    def sanitize_error(self, text: str, context: str | None = None) -> str:
        """Server-aware sanitization of a diagnostic string against the live
        config: an infrastructure reference becomes the identified worker's
        safe display name, or ``[redacted]`` when unidentifiable."""
        return classify_infrastructure(text, self._redact_dir, context,
                                       self._secret_values)

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        # Refresh coroutines and catalog probes still in flight must not
        # outlive the registry (or the outbound session it would otherwise
        # keep open). Awaiters see the cancellation through their shield;
        # each shared task itself is cancelled exactly once here.
        # Refreshes first — cancelling one never kills the probe it
        # shields — then every registered probe. With the single-flight
        # invariant of _probe_shared (a displaced task is always drained
        # before its replacement starts), every live probe of every
        # generation is in this map.
        refreshes = list(self._refresh_tasks.values())
        self._refresh_tasks.clear()
        for task in refreshes:
            task.cancel()
        if refreshes:
            await asyncio.gather(*refreshes, return_exceptions=True)
        inflight = [task for _generation, task in self._probe_tasks.values()]
        self._probe_tasks.clear()
        for task in inflight:
            task.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def _run(self) -> None:
        """Adaptive discovery loop (DESIGN section 3).

        Startup probes every worker once. Afterwards each server is probed
        on ITS OWN schedule: healthy servers at the longer catalog
        interval, failing servers on bounded exponential backoff, offline
        servers as slow recovery probes only. The loop wakes for the
        EARLIEST due server and probes exactly the due ones (each joinable
        through the single-flight probe), so a slow or failing worker
        never delays or multiplies the probing of healthy workers. Every
        scheduled delay carries jitter, so workers never drift into
        synchronized discovery bursts. Immediate refreshes (identity
        mismatch, stale admission, recovery) bypass the schedule and
        coalesce into one probe of the same worker."""
        await self._probe_all_guarded()
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(),
                                       timeout=self._next_wake_in())
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            await self._tick_guarded()

    async def _probe_all_guarded(self) -> None:
        await self._guarded(self.probe_all)

    async def _tick_guarded(self) -> None:
        await self._guarded(self._tick)

    async def _guarded(self, operation) -> None:
        """R1: discovery that survives an ambiguous-ID rejection — the
        previous published world stays intact and the next cycle retries,
        logged once per distinct rejection (never an unbounded history).
        Only :class:`AmbiguousIdError` is held here; any other failure
        propagates as before."""
        try:
            await operation()
            self._last_probe_error = None
        except AmbiguousIdError as exc:
            sig = str(exc)
            if sig != self._last_probe_error:
                self._last_probe_error = sig
                log.error("[ID NAMESPACE] discovery cannot publish a new "
                          "revision: %s — the previous world stays active", sig)

    # -- probing ----------------------------------------------------------

    async def _session_or_new(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _probe_shared(self, server: ServerConfig,
                            generation: int) -> ServerInfo:
        """Run one catalog probe per server at a time (DESIGN section 3:
        never two overlapping catalog probes for the same worker).

        Concurrent discovery rounds — the periodic tick, an immediate
        stale-identity refresh, a config re-probe of the same revision —
        JOIN the in-flight probe of the same generation instead of stacking
        another one, so a burst of refresh triggers costs one bounded probe.
        Across configuration generations (P0.2, review finding 28 December
        2026): a NEWER generation's caller cancels and DRAINS the obsolete
        probe before starting its own — the old origin/credentials never
        run beside the replacement's, and no displaced task can outlive
        ``stop()`` — while an obsolete caller joins the replacement's fresh
        probe instead of disturbing it (its publication is discarded by its
        own generation guard anyway). The join is shielded, so one caller's
        cancellation never kills the probe other callers wait on. Catalog
        reads never enter here — ``GET /v1/models`` serves the published
        snapshot with no network wait."""
        while True:
            entry = self._probe_tasks.get(server.name)
            if entry is None or entry[1].done():
                break                       # start a fresh probe below
            if entry[0] >= generation:
                # Same generation joins; an obsolete caller joins the
                # replacement's probe rather than stack or cancel it.
                self._discovery_for(server.name).in_flight = True
                return await asyncio.shield(entry[1])
            # A NEWER generation meets an obsolete probe: cancel and drain
            # it FIRST — two probes of one worker never overlap across
            # config generations, and the displaced task is finished
            # before its replacement (or stop()) can look for it.
            obsolete = entry[1]
            obsolete.cancel()
            # return_exceptions absorbs the EXPECTED cancellation of the
            # obsolete probe; cancellation of THIS caller still propagates
            # (never swallowed — the caller stops without starting a probe).
            await asyncio.gather(obsolete, return_exceptions=True)
            # Re-check: another caller may have registered a probe while
            # we drained (never two probes, never an orphaned one).
        if self._stop.is_set():
            # stop() has already run: a probe created now would outlive
            # the registry and its session. Refuse instead of orphaning it.
            raise RuntimeError("registry is stopped")
        task = asyncio.ensure_future(self._probe_server(server))
        self._probe_tasks[server.name] = (generation, task)
        task.add_done_callback(
            lambda done, name=server.name: self._probe_forgotten(name, done))
        self._discovery_for(server.name).in_flight = True
        return await asyncio.shield(task)

    def _probe_forgotten(self, name: str, task: asyncio.Task) -> None:
        """Drop a finished probe from the in-flight map and record its
        outcome in the server's discovery state — exactly once per probe.

        Only when the task is still the registered one (a newer probe may
        have replaced the entry while this one ran): a superseded probe's
        outcome no longer describes the schedule, and probes cancelled by
        :meth:`stop` are dropped with the cleared map itself."""
        entry = self._probe_tasks.get(name)
        if entry is None or entry[1] is not task:
            if task.done() and not task.cancelled():
                # Retrieve defensively so a cancelled creator can never
                # surface "exception never retrieved" for a probe whose
                # failure is already handled there.
                task.exception()
            return
        del self._probe_tasks[name]
        state = self._discovery.get(name)
        if state is not None:
            state.in_flight = False
        if task.done() and not task.cancelled():
            exc = task.exception()          # retrieves; never raises
            self._note_outcome(name, task.result() if exc is None else exc)

    # -- adaptive schedule (DESIGN section 3) -----------------------------

    def _discovery_for(self, name: str) -> _DiscoveryState:
        """The server's discovery state, created on first sight (due now)."""
        state = self._discovery.get(name)
        if state is None:
            state = _DiscoveryState()
            self._discovery[name] = state
        return state

    def _jitter(self, delay: float) -> float:
        """Scale ``delay`` by +/-``DISCOVERY_JITTER`` from the injected
        random source (tests pin the source to prove the exact bounds)."""
        return delay * (1.0 + DISCOVERY_JITTER
                        * (2.0 * self._random.random() - 1.0))

    def _healthy_interval(self) -> float:
        """The catalog interval of a healthy, unchanged server: the
        configured ``discovery_healthy_interval_seconds`` (or three times
        the base when omitted), clamped into [base, maximum]."""
        base = self._config.discovery_interval_seconds
        configured = self._config.discovery_healthy_interval_seconds
        target = (base * DISCOVERY_HEALTHY_FACTOR
                  if configured is None else configured)
        return min(max(target, base),
                   self._config.discovery_max_interval_seconds)

    def _backoff_delay(self, failures: int) -> float:
        """Bounded exponential backoff for a failing server: the base
        doubles per consecutive failure and never exceeds the configured
        maximum (10 s -> 20 -> 40 -> 80 -> 160 -> 300 with the defaults)."""
        base = self._config.discovery_interval_seconds
        growth = 2 ** min(max(failures, 1) - 1, 30)
        return min(base * growth, self._config.discovery_max_interval_seconds)

    def _note_outcome(self, name: str, outcome) -> None:
        """Record ONE finished catalog probe in the server's discovery
        state (called exactly once per single-flight probe, from its
        completion callback).

        A probe whose DISCOVERY succeeded — a non-empty catalog, or a
        reachable worker whose optional monitoring channel failed — resets
        the backoff, clears the stale flag and schedules the healthy
        cadence. A failed discovery grows the bounded backoff and keeps
        the last-known identities; the published catalog itself is only
        ever replaced by a complete successful response (:meth:`_merge`)."""
        state = self._discovery_for(name)
        now = self._clock()
        state.last_attempt = now
        ok = not isinstance(outcome, BaseException) and (
            bool(outcome.routes)
            or outcome.state not in (ServerState.UNREACHABLE,
                                     ServerState.UNAUTHORIZED,
                                     ServerState.INCOMPATIBLE)
        )
        if ok:
            state.consecutive_failures = 0
            state.last_success = now
            state.stale = False
            if outcome.routes:
                state.identities = tuple(
                    sorted(r.model_id for r in outcome.routes))
            state.next_probe_at = now + self._jitter(self._healthy_interval())
        else:
            state.consecutive_failures += 1
            state.next_probe_at = now + self._jitter(
                self._backoff_delay(state.consecutive_failures))

    def _mark_stale(self, name: str) -> None:
        """Record a catalog-identity contradiction (DESIGN section 3): the
        server becomes due IMMEDIATELY, so the next wake probes it right
        away; concurrent triggers coalesce into that one single-flight
        probe. Only the next successful probe clears the flag (and with it
        the contradiction); failed retries follow the normal backoff."""
        state = self._discovery_for(name)
        state.stale = True
        state.next_probe_at = self._clock()

    def _due_servers(self, now: float) -> list[ServerConfig]:
        """The servers whose own schedule says probe now."""
        return [server for server in self._config.servers
                if self._discovery_for(server.name).next_probe_at <= now]

    def _next_wake_in(self) -> float:
        """Seconds until the earliest server is due (0.0 = due now); the
        configured base interval when no server is configured."""
        servers = self._config.servers
        if not servers:
            return self._config.discovery_interval_seconds
        now = self._clock()
        return max(0.0, min(self._discovery_for(server.name).next_probe_at
                            - now for server in servers))

    async def _tick(self) -> RegistrySnapshot:
        """Probe exactly the servers that are due on their own schedule.

        Servers that are not due are carried over from the published
        snapshot untouched — never re-probed, never re-classified — so a
        slow or failing worker cannot delay, duplicate or starve the
        probing of healthy workers, and publication stays complete either
        way. Each due server probes through the single-flight helper, so a
        tick concurrent with an immediate refresh joins the same probe
        instead of stacking a second one."""
        generation = self._generation
        config = self._config
        due = self._due_servers(self._clock())
        if not due:
            async with self._lock:
                return self._snapshot
        results = await asyncio.gather(
            *(self._probe_shared(server, generation) for server in due),
            return_exceptions=True,
        )
        probed: dict[str, ServerInfo] = {}
        for server, result in zip(due, results):
            if isinstance(result, BaseException):
                log.warning("probe of %s raised %r", server.name, result)
                probed[server.name] = ServerInfo(
                    name=server.name, origin=server.origin,
                    state=ServerState.UNREACHABLE, last_error=repr(result),
                    last_probe=time.monotonic())
            else:
                probed[server.name] = result
        previous = {info.name: info for info in self._snapshot.servers}
        assembled = [info for info in
                     (probed.get(server.name) or previous.get(server.name)
                      for server in config.servers)
                     if info is not None]
        snapshot = self._merge(assembled, config)
        async with self._lock:
            if generation != self._generation:
                # A newer configuration replaced this one while probing; the
                # stale results yield instead of overwriting the new state.
                log.debug("discarding probe results of generation %d (now %d)",
                          generation, self._generation)
                return self._snapshot
            self._publish(snapshot, config, generation)
        return snapshot

    async def probe_all(self) -> RegistrySnapshot:
        generation = self._generation
        config = self._config          # sampled once: probes and publication
        servers = config.servers       # must belong to the same revision
        if not servers:
            async with self._lock:
                if generation != self._generation:
                    return self._snapshot
                # No servers configured: the published world is empty — rows,
                # routes and (via metrics.apply_config) telemetry clear.
                snapshot = RegistrySnapshot(published_at=time.time(),
                                            servers=(),
                                            routes={})
                self._publish(snapshot, config, generation)
                return snapshot
        results = await asyncio.gather(
            *(self._probe_shared(server, generation) for server in servers),
            return_exceptions=True,
        )
        infos = []
        for server, result in zip(servers, results):
            if isinstance(result, BaseException):
                log.warning("probe of %s raised %r", server.name, result)
                infos.append(ServerInfo(name=server.name, origin=server.origin,
                                        state=ServerState.UNREACHABLE,
                                        last_error=repr(result),
                                        last_probe=time.monotonic()))
            else:
                infos.append(result)
        snapshot = self._merge(infos, config)
        async with self._lock:
            if generation != self._generation:
                # A newer configuration replaced this one while probing; the
                # stale results yield instead of overwriting the new state.
                log.debug("discarding probe results of generation %d (now %d)",
                          generation, self._generation)
                return self._snapshot
            self._publish(snapshot, config, generation)
        return snapshot

    def _merge(self, probed: list[ServerInfo],
               config: GatewayConfig) -> RegistrySnapshot:
        """Combine probe results with previous knowledge.

        A server whose probe failed keeps its previous routes and last success
        time (visible, excluded from routing). A valid probe replaces routes —
        and a probe whose DISCOVERY succeeded publishes its fresh routes even
        when the optional monitoring channel failed (a 401/403 auth anomaly on
        /status must never discard the catalog this probe just proved).

        Owner decision (21 December 2026): readable public model IDs are
        computed HERE, once per publication — never per client request. The
        computed suffix is the unchanged secret-derived token
        (:func:`ids.readable_model_id`); the readable components come from
        the route's own sanitized labels and the approved server display
        names of ``config`` — the same revision the snapshot belongs to.
        """
        previous = {info.name: info for info in self._snapshot.servers}
        merged: list[ServerInfo] = []
        for info in probed:
            old = previous.get(info.name)
            if info.state in (ServerState.UNREACHABLE, ServerState.UNAUTHORIZED,
                              ServerState.INCOMPATIBLE):
                if old is not None and old.last_success is not None:
                    # Previous knowledge exists: keep the old routes and last
                    # success so a transient failure stays visible.
                    state = info.state
                    # A discovery timeout is not proof that inference is down.
                    # When the endpoint is unchanged and the previous
                    # revision was routable, retain that visible state and let
                    # the inference request determine whether Strata itself
                    # is unavailable. This prevents a slow /v1/models probe
                    # from flashing a healthy, actively serving worker as
                    # OFFLINE.
                    if (info.state == ServerState.UNREACHABLE
                            and info.origin == old.origin
                            and old.state in ROUTABLE_STATES):
                        state = old.state
                    # P1.8 follow-up (28 December 2026): discovery is the
                    # authority for routes. When THIS probe's discovery
                    # succeeded — a monitoring-only auth anomaly (401/403 on
                    # /status while /v1/models proved the catalog) — the
                    # fresh routes replace the retained ones and the last
                    # success advances; otherwise the retained catalog would
                    # pin a stale model after a worker swap, re-discarded at
                    # every cycle (the stale-catalog reproduction). A failed
                    # discovery (no routes) keeps the previous catalog
                    # exactly as before.
                    fresh = bool(info.routes)
                    info = ServerInfo(
                        name=info.name,
                        origin=info.origin,
                        state=state,
                        routes=info.routes if fresh else old.routes,
                        last_probe=info.last_probe,
                        last_success=(info.last_success if fresh
                                      else old.last_success),
                        consecutive_failures=old.consecutive_failures + 1,
                        last_error=info.last_error,
                        busy_detail=old.busy_detail,
                        monitoring=info.monitoring,
                    )
                else:
                    # No prior knowledge (first probe, or a bare STARTING
                    # placeholder): keep whatever THIS probe proved. P1.8 —
                    # a monitoring-only failure (401/403 on /status while
                    # discovery succeeded) must not discard the
                    # discovery-proven catalog.
                    info = ServerInfo(**{**info.__dict__, "consecutive_failures": 1})
            elif info.state == ServerState.UNLOADED and old is not None and old.routes:
                # Keep the last-known model identities published while a worker
                # is temporarily unloaded.  The worker remains visibly
                # ``unloaded`` and its routes stay pinned to this server, so a
                # request reaches Strata and receives Strata's own response
                # instead of becoming a gateway-side ``unknown_model``.
                info = replace(
                    info,
                    routes=old.routes,
                    last_success=old.last_success,
                    consecutive_failures=old.consecutive_failures,
                )
            merged.append(info)
        # Compute the readable IDs and resolved display names for every
        # merged route before publication (owner decision, 21 December
        # 2026). Deterministic: the same (server, model, labels, display
        # names) always yield the same IDs, so routes retained after a failed
        # probe are unchanged and a rename republishes cleanly.
        display = self._display_map(config)
        for i, info in enumerate(merged):
            if not info.routes:
                continue
            updated: list[Route] = []
            for route in info.routes:
                shown = (display.get(route.server)
                         or server_label(self._id_secret, route.server))
                updated.append(replace(route,
                                       readable_id=readable_model_id(
                                           self._id_secret, route.server,
                                           route.model_id, _id_label(route),
                                           shown),
                                       server_display=shown))
            merged[i] = replace(info, routes=tuple(updated))
        # Defend publication independently of the file validator, including
        # retained routes and any future changes to the ID format.
        aliases = {m.alias: (server.name, m.id) for server in config.servers
                   for m in server.models or () if m.alias}
        if aliases:
            for info in merged:
                for route in info.routes:
                    for key in (route.public_id, route.readable_id):
                        pin = aliases.get(key)
                        if pin and pin != (route.server, route.model_id):
                            raise AmbiguousIdError(
                                f"alias {key!r} on {pin[0]!r} collides with the "
                                f"computed public ID on {route.server!r}; rename the alias")

        routes: dict[str, Route] = {}
        readable: dict[str, Route] = {}
        for i, info in enumerate(merged):
            if info.state not in ROUTABLE_STATES:
                continue
            for route in info.routes:
                keys = (route.public_id, route.readable_id)
                if any(key in routes or key in readable for key in keys):
                    log.error("route id collision for %r on %r", keys, route.server)
                    continue
                routes[route.public_id] = route
                readable[route.readable_id] = route
            # The catalog and the lookup indexes must expose the same routes.
            merged[i] = replace(info, routes=tuple(
                r for r in info.routes if routes.get(r.public_id) is r))
        return RegistrySnapshot(published_at=time.time(), servers=tuple(merged),
                                routes=routes, readable=readable)

    async def _fetch_json(self, session: aiohttp.ClientSession, url: str,
                          headers: dict, timeout) -> dict | None:
        """Fetch one optional discovery endpoint: a JSON object or None.

        P2.7: ``/props`` and ``/settings`` refine the catalog but never gate
        it — discovery already proved reachability, authorization and the
        model list via ``/v1/models``. Any non-200, non-JSON, non-object or
        transport failure yields None, and the evidence stays unknown.
        """
        try:
            async with session.get(url, headers=headers, timeout=timeout,
                                   allow_redirects=False) as resp:
                if resp.status != 200:
                    return None
                try:
                    payload = await resp.json(content_type=None)
                except ValueError:
                    return None
                return payload if isinstance(payload, dict) else None
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.debug("optional probe %s failed: %r", url, exc)
            return None

    async def _probe_server(self, server: ServerConfig) -> ServerInfo:
        session = await self._session_or_new()
        timeout = aiohttp.ClientTimeout(total=self._config.probe_timeout_seconds)
        headers = {"Authorization": f"Bearer {server.api_key}"} if server.api_key else {}
        now = time.monotonic()

        try:
            async with session.get(server.origin + "/v1/models",
                                   headers=headers, timeout=timeout,
                                   allow_redirects=False) as resp:
                if resp.status in (401, 403):
                    return ServerInfo(name=server.name, origin=server.origin,
                                      state=ServerState.UNAUTHORIZED,
                                      last_probe=now, last_error=f"HTTP {resp.status}")
                if resp.status != 200:
                    return ServerInfo(name=server.name, origin=server.origin,
                                      state=ServerState.INCOMPATIBLE,
                                      last_probe=now, last_error=f"HTTP {resp.status}")
                raw = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return ServerInfo(name=server.name, origin=server.origin,
                              state=ServerState.UNREACHABLE, last_probe=now,
                              last_error=repr(exc))

        try:
            payload = json.loads(raw)
        except ValueError:
            return ServerInfo(name=server.name, origin=server.origin,
                              state=ServerState.INCOMPATIBLE, last_probe=now,
                              last_error="response is not JSON")

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return ServerInfo(name=server.name, origin=server.origin,
                              state=ServerState.INCOMPATIBLE, last_probe=now,
                              last_error="response has no data list")

        # P2.7 follow-up: optional per-worker evidence, fetched concurrently
        # with the same credentials and deadline. /props carries the loaded
        # model's own chat-template capability probes and template definition;
        # /settings carries the worker's shared client defaults (the selected
        # reasoning-effort level). Failures leave the evidence unknown — the
        # discovery-proven catalog stands on its own.
        props_payload, settings_payload = await asyncio.gather(
            self._fetch_json(session, server.origin + "/props", headers, timeout),
            self._fetch_json(session, server.origin + "/settings", headers, timeout),
        )

        routes: list[Route] = []
        seen_ids: set[str] = set()
        # P1.13 revision: native Strata is the source of truth for model
        # metadata. Each entry is stored on its route as a sanitized copy —
        # credentials, addresses, filesystem paths and other infrastructure
        # references are replaced server-side — and the catalog publishes it
        # with only the gateway-required overrides (the opaque id and the
        # display name; see registry.public_label).
        sanitizer = self.error_sanitizer()
        origin = normalize_origin(server.origin)
        origin_hosts = frozenset([origin[1]]) if origin else frozenset()
        for entry in data:
            if not isinstance(entry, dict):
                continue
            model_id = entry.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                continue
            model_id = model_id.strip()
            try:
                pid = public_id(self._id_secret, server.name, model_id)
            except IdError:
                log.warning("skipping unencodable model id %r on %s", model_id, server.name)
                continue
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            context, output = _limits_from_model(entry)
            native = sanitizer.obj(entry, server.name)
            # A safe human-readable native id becomes the client display
            # label (requirement: retain its safe value in ``name`` before
            # ``id`` is overridden). An infrastructure-bearing id never
            # becomes a public label — the opaque ID stands in and the owner
            # is warned locally, once per id. The raw id stays server-side on
            # the route for upstream routing.
            native_label = (model_id
                            if not is_infrastructure_like_name(model_id, origin_hosts)
                            else None)
            if native_label is None and model_id not in self._warned_labels:
                self._warned_labels.add(model_id)
                log.warning("model id %r on server %r carries an upstream "
                            "address; clients see the opaque public ID as its "
                            "name — the native id is not published as a label",
                            model_id, server.name)
            routes.append(Route(public_id=pid, server=server.name, model_id=model_id,
                                context=context, output_limit=output,
                                published_at=time.time(),
                                capabilities=_capabilities_from_entry(entry),
                                native=native, native_label=native_label))

        # Config-level policy: an entry with enabled=false persists an exclusion
        # across rediscovery (the model stays off the published world until it
        # is re-enabled). Entries with enabled=true carry alias/monitor policy
        # and the P1.13 approved public label; a declared model the backend does
        # not serve simply has no route yet.
        if server.models is not None:
            disabled = {m.id for m in server.models if not m.enabled}
            if disabled:
                routes = [r for r in routes if r.model_id not in disabled]

            # P1.13: attach the explicitly approved human-readable labels. A
            # label that carries infrastructure itself never becomes a public
            # label — it falls back to the opaque ID and the owner is warned
            # locally, once per label (server-side only). Labels are display
            # values, not routing keys: duplicates across servers are allowed,
            # and the alias and the raw backend id are never label sources.
            labels = {m.id: m.display_name for m in server.models
                      if m.enabled and m.display_name}
            if labels:
                origin = normalize_origin(server.origin)
                origin_hosts = frozenset([origin[1]]) if origin else frozenset()
                labelled: list[Route] = []
                for r in routes:
                    label = labels.get(r.model_id)
                    if label is not None:
                        if is_infrastructure_like_name(label, origin_hosts):
                            if label not in self._warned_labels:
                                self._warned_labels.add(label)
                                log.warning(
                                    "display_name %r on server %r carries an "
                                    "upstream address; clients see the opaque "
                                    "public ID — choose a logical label to show "
                                    "a readable name", label, server.name)
                        else:
                            r = replace(r, display_name=label)
                    labelled.append(r)
                routes = labelled

        # P2.7 follow-up: native /props evidence, applied ONLY to the route
        # whose model matches the worker's loaded ``model_alias`` — the worker
        # reports on the model it actually loaded, never on the others. The
        # chat-template capability probes prove tool-call rendering and
        # reasoning-content handling; the template definition (parsed, never
        # executed, never published) yields the model family's reasoning-effort
        # vocabulary; the selected level comes from the worker's shared
        # settings. Any missing, malformed or mismatched evidence stays
        # unknown (None) — never guessed from names or context size, and the
        # template source itself never leaves the gateway.
        props = props_payload or {}
        native_caps = _native_caps_from_props(props)
        alias = props.get("model_alias")
        alias = alias.strip() if isinstance(alias, str) and alias.strip() else None
        levels = _effort_levels_from_template(props.get("chat_template"))
        selected = _selected_effort(settings_payload)
        if alias is not None or any(v is not None for v in native_caps.values()) \
                or levels is not None or selected is not None:
            evidenced: list[Route] = []
            for r in routes:
                if alias is None or r.model_id != alias:
                    evidenced.append(r)
                    continue
                caps = dict(r.capabilities)
                for key, value in native_caps.items():
                    if value is not None:
                        caps[key] = value
                effort = ({"supported": levels, "selected": selected}
                          if levels is not None or selected is not None else None)
                evidenced.append(replace(r, capabilities=caps, effort=effort))
            routes = evidenced

        # P2.7: the server's explicit capability declarations fill ONLY what
        # the worker's native evidence left unknown (None). Verified native
        # evidence — including an explicit False from the worker's own probe —
        # takes precedence and is never overwritten. An absent declaration
        # keeps unknowns unknown — never guessed from names or context size.
        declared = server.capabilities or {}
        if declared:
            fills = {}
            if "tools" in declared:
                fills["tool_calling"] = declared["tools"]
            if "reasoning" in declared:
                fills["reasoning"] = declared["reasoning"]
            if fills:
                routes = [
                    replace(r, capabilities={
                        **r.capabilities,
                        **{k: v for k, v in fills.items()
                           if r.capabilities.get(k) is None},
                    })
                    for r in routes
                ]

        if not routes:
            return ServerInfo(name=server.name, origin=server.origin,
                              state=ServerState.UNLOADED, last_probe=now,
                              last_success=now, routes=())

        # P1.8: the monitoring channel is probed independently of inference
        # availability. Discovery above already proved reachability,
        # authorization and the model catalog; the /status answer refines the
        # generation phase WITHOUT being able to mask a failure as READY.
        busy = False
        busy_detail: dict = {}
        monitoring: str = "unavailable"
        monitoring_error: str | None = None
        try:
            async with session.get(server.origin + "/status",
                                   headers=headers, timeout=timeout,
                                   allow_redirects=False) as resp:
                if resp.status == 200:
                    try:
                        status_payload = await resp.json(content_type=None)
                    except ValueError:
                        status_payload = None
                    if isinstance(status_payload, dict):
                        busy_detail = {k: status_payload.get(k) for k in
                                       ("phase", "prompt_tokens", "generated", "queued")
                                       if k in status_payload}
                        if "busy" in status_payload:
                            monitoring = "ok"
                            busy = bool(status_payload["busy"])
                        else:
                            # A 200 without the busy flag carries no phase
                            # evidence: honest "unknown", never a false READY.
                            monitoring = "unknown"
                elif resp.status == 401:
                    monitoring = "unauthorized"
                    monitoring_error = "status HTTP 401"
                elif resp.status == 403:
                    monitoring = "forbidden"
                    monitoring_error = "status HTTP 403"
                elif resp.status in (404, 405):
                    # Optional monitoring endpoint: the discovery-proven routes
                    # stay valid — never dropped for a missing /status.
                    monitoring = "unsupported"
                else:
                    monitoring_error = f"status HTTP {resp.status}"
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            monitoring_error = repr(exc)
            log.debug("status probe of %s failed: %r", server.name, exc)

        if monitoring in ("unauthorized", "forbidden"):
            # The worker rejected the configured credentials on its own
            # monitoring channel while discovery accepted them: an auth
            # anomaly. Surface it and keep the worker out of routing until a
            # probe confirms it (previous routes stay visible via _merge).
            state = ServerState.UNAUTHORIZED
        else:
            # Inference availability is proven by discovery; the monitoring
            # channel only refines busy/ready. unsupported/unknown/unavailable
            # keep the worker routable — a failed OPTIONAL monitoring endpoint
            # does not establish that inference is unavailable (P1.8).
            state = ServerState.BUSY if busy else ServerState.READY

        return ServerInfo(name=server.name, origin=server.origin,
                          state=state, monitoring=monitoring,
                          last_error=monitoring_error,
                          routes=tuple(routes), last_probe=now, last_success=now,
                          consecutive_failures=0, busy_detail=busy_detail)

    # -- access ------------------------------------------------------------

    def snapshot(self) -> RegistrySnapshot:
        return self._snapshot

    async def admit(self, public: str, *,
                    model_guard: bool = True) -> tuple[Route, ServerConfig | None]:
        """Resolve a public ID (or a config alias) to a routable route AND the
        live server entry it was admitted with, under one lock hold.

        Routes, origins, credentials and telemetry stay bound to one config
        revision: the caller dispatches with exactly the returned server, so a
        concurrent reload cannot mix an old route with new credentials (or a
        replaced same-name backend with the old key). In-flight requests keep
        the pinned server even if a later reload replaces or removes it, so
        removals drain gracefully.

        ``model_guard=False`` exempts the cached ``expected_model`` pre-filter
        (P1.18 images): an image request legitimately targets the worker's
        IMAGE model, which differs from the guarded chat model. The
        authoritative ``verify_worker_model`` check at dispatch still proves
        the worker's loaded model for guarded servers.

        Raises UnknownModel, ServerUnavailable or StaleIdentity.
        """
        async with self._lock:
            route = self._snapshot.routes.get(public)
            if route is None:
                # Owner decision (21 December 2026): the readable public ID
                # ``{model}-{server}-{token}`` resolves identically to the
                # opaque one — the SAME route object, one catalog entry.
                route = self._snapshot.readable.get(public)
            info = None
            if route is None:
                # Known but not routable (failed probe): still report 503, not 404.
                for candidate in self._snapshot.servers:
                    match = next((r for r in candidate.routes
                                  if r.public_id == public
                                  or r.readable_id == public), None)
                    if match is not None:
                        route, info = match, candidate
                        break
            if route is None:
                pinned = self._alias_targets().get(public)
                if pinned is None:
                    raise UnknownModel(public)
                server_name, model_id = pinned
                pid = public_id(self._id_secret, server_name, model_id)
                route = self._snapshot.routes.get(pid)
                if route is None:
                    # The alias is pinned to this (server, model): retain a
                    # previously discovered route during an outage/unload so
                    # the request can report the worker's real failure rather
                    # than becoming an unrelated unknown-model error.
                    known = next(
                        (candidate for info in self._snapshot.servers
                         for candidate in info.routes
                         if candidate.public_id == pid),
                        None,
                    )
                    if known is None:
                        raise StaleIdentity(
                            Route(public_id=pid, server=server_name,
                                  model_id=model_id),
                            None,
                            message=f"alias {public!r} is pinned to {pid}, "
                                    f"which is not currently served")
                    route = known
            server = self._by_name.get(route.server)
            if (model_guard and server is not None and server.expected_model
                    and route.model_id != server.expected_model):
                # Stale route: refresh discovery outside the lock.
                self._refresh_soon(route.server)
                raise StaleIdentity(route, server.expected_model)
            if info is None:
                info = self._snapshot.server(route.server)
            if info is not None and info.state not in ROUTABLE_STATES:
                raise ServerUnavailable(route, info.state)
            return route, server

    async def verify_worker_model(self, server: ServerConfig,
                                  expected: str) -> tuple[str, str | None]:
        """P0.5: the opt-in worker identity check, run at dispatch time.

        The registry lock cannot serialize a worker load: the worker can swap
        models between discovery and dispatch, and Strata may ignore the
        requested model name — so a cached route match alone cannot prove
        identity at dispatch time. This asks the worker which model it
        CURRENTLY has loaded (``GET /health``; the worker answers under its
        model-change lock) and compares against ``expected``.

        The network wait happens OUTSIDE the registry lock (P0.2 keeps network
        waits out of publication locks). Any mismatch or probe failure
        triggers an immediate discovery refresh, so the published world
        converges on what the worker actually serves.

        Returns ``(outcome, loaded_model_id)`` where ``outcome`` is
        :data:`WORKER_IDENTITY_OK` / :data:`WORKER_IDENTITY_STALE` /
        :data:`WORKER_IDENTITY_UNKNOWN` and ``loaded_model_id`` is the id the
        worker reported (None when unloaded or unproven).
        """
        session = await self._session_or_new()
        timeout = aiohttp.ClientTimeout(total=self._config.probe_timeout_seconds)
        headers = {"Authorization": f"Bearer {server.api_key}"} if server.api_key else {}
        try:
            async with session.get(server.origin + "/health", headers=headers,
                                   timeout=timeout, allow_redirects=False) as resp:
                if resp.status != 200:
                    self._refresh_soon(server.name)
                    return WORKER_IDENTITY_UNKNOWN, None
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("identity probe of %s failed: %r", server.name, exc)
            self._refresh_soon(server.name)
            return WORKER_IDENTITY_UNKNOWN, None
        if not isinstance(payload, dict):
            self._refresh_soon(server.name)
            return WORKER_IDENTITY_UNKNOWN, None
        loaded = payload.get("model")
        if (payload.get("loaded") is False or not isinstance(loaded, str)
                or not loaded.strip()):
            # Nothing loaded where a model is expected: stale, never a guess.
            self._refresh_soon(server.name)
            return WORKER_IDENTITY_STALE, None
        loaded = loaded.strip()
        if loaded != expected:
            self._refresh_soon(server.name)
            return WORKER_IDENTITY_STALE, loaded
        return WORKER_IDENTITY_OK, loaded

    def route_server(self, snapshot: RegistrySnapshot, public: str) -> str | None:
        for info in snapshot.servers:
            if any(r.public_id == public or r.readable_id == public
                   for r in info.routes):
                return info.name
        return None

    def _refresh_soon(self, name: str) -> None:
        """An observed contradiction schedules ONE immediate coalesced
        refresh (DESIGN section 3): the stale flag makes the server due at
        once, and repeated triggers share ONE refresh coroutine per server
        (:meth:`_start_refresh`) whose probe is the already-coalesced
        single-flight probe — a burst of identity failures costs one
        coroutine, one probe and one publication."""
        self._mark_stale(name)
        self._start_refresh(name)

    def _start_refresh(self, name: str) -> asyncio.Task | None:
        """The single-flight refresh task of one server (review finding,
        28 December 2026): create it when none is running, otherwise hand
        back the live one — repeated triggers never stack refresh
        coroutines for the same worker. Returns None for a server that is
        not configured or when the registry has stopped (a refresh task
        started after ``stop()`` would outlive it). The completion callback
        clears the guard on success, failure, cancellation and generation
        change, so the next trigger always starts clean."""
        if self._stop.is_set():
            return None
        task = self._refresh_tasks.get(name)
        if task is not None and not task.done():
            return task
        if self._by_name.get(name) is None:
            return None
        task = asyncio.ensure_future(self._refresh(name))
        self._refresh_tasks[name] = task
        task.add_done_callback(
            lambda done, n=name: self._refresh_forgotten(n, done))
        return task

    def _refresh_forgotten(self, name: str, task: asyncio.Task) -> None:
        """Drop a finished refresh from the single-flight map — only when
        it is still the registered one (a newer trigger may have replaced
        the entry while this one ran)."""
        entry = self._refresh_tasks.get(name)
        if entry is task:
            del self._refresh_tasks[name]
        if task.done() and not task.cancelled():
            # Retrieve defensively so a cancelled creator can never surface
            # "exception never retrieved" for a refresh whose failures are
            # already handled inside _refresh.
            task.exception()

    async def refresh(self, server_name: str) -> None:
        """Public entry point for an immediate one-server re-probe (P0.2/P0.5
        stale recovery): components call this when observed state contradicts
        the published world, outside any lock hold. Repeated calls share ONE
        refresh task per server (single-flight): one probe, one publication,
        every caller awaiting the same outcome; the join is shielded, so one
        caller's cancellation never stops the refresh others wait on."""
        task = self._start_refresh(server_name)
        if task is None:
            return
        await asyncio.shield(task)

    async def _refresh(self, server_name: str) -> None:
        """Immediate re-probe of one server (stale-identity recovery).

        Coalesced per server (DESIGN section 3): concurrent triggers — an
        identity mismatch, a failed worker check, a stale admission — join
        ONE in-flight probe instead of stacking overlapping probes of the
        same worker, and :meth:`_start_refresh` guarantees only ONE of
        these coroutines runs per server at a time. The caller always
        falls back to the published snapshot; a catalog read never enters
        here."""
        server = self._by_name.get(server_name)
        if server is None:
            return
        generation = self._generation
        try:
            info = await self._probe_shared(server, generation)
        except Exception as exc:  # noqa: BLE001
            log.warning("refresh of %s failed: %r", server_name, exc)
            return
        async with self._lock:
            if generation != self._generation:
                return                      # replaced while refreshing
            try:
                snapshot = self._merge([info] + [i for i in self._snapshot.servers
                                                 if i.name != server_name],
                                       self._config)
            except AmbiguousIdError as exc:
                # R1: the refreshed world is ambiguous — keep the previous
                # published snapshot; the next discovery cycle retries.
                log.debug("refresh of %s rejected (ambiguous id namespace): %r",
                          server_name, exc)
                return
            self._snapshot = snapshot

    # -- helpers ----------------------------------------------------------

    def _alias_targets(self) -> dict[str, tuple[str, str]]:
        """alias -> (server name, model id), keyed to the revision of the
        server entries it resolves through (P0.2): rebuilt when ``_by_name``
        is restaged at publication, never against a generation whose entries
        have not been published yet. Validation guarantees alias uniqueness."""
        if self._alias_generation == self._by_name_gen:
            return self._alias_index
        index: dict[str, tuple[str, str]] = {}
        for name, server in self._by_name.items():
            for model in server.models or ():
                if model.alias:
                    index[model.alias] = (name, model.id)
        self._alias_index = index
        self._alias_generation = self._by_name_gen
        return index

    def server_config(self, name: str) -> ServerConfig | None:
        return self._by_name.get(name)

    def catalog_route(self, public_or_alias: str) -> Route | None:
        """Resolve a public ID (opaque or readable), or a config alias, to its
        published route (P1.17 catalog lookups: GET /v1/models/{id}). The
        snapshot is immutable, so no lock hold is needed; an alias resolves
        through the same pinning admit() uses — a pinned model that is not
        currently served has no route and stays absent.

        Owner decision (21 December 2026): the readable public ID resolves to
        the SAME published route as the opaque one — detail lookups are
        identical whichever identifier the client presents."""
        route = self._snapshot.routes.get(public_or_alias)
        if route is not None:
            return route
        route = self._snapshot.readable.get(public_or_alias)
        if route is not None:
            return route
        # The private model catalog is last-known and stable: a worker outage
        # or unload must not make an already discovered model disappear.  The
        # admission path still checks the server state before dispatch.
        route = next(
            (candidate for info in self._snapshot.servers
             for candidate in info.routes
             if candidate.public_id == public_or_alias
             or candidate.readable_id == public_or_alias),
            None,
        )
        if route is not None:
            return route
        pinned = self._alias_targets().get(public_or_alias)
        if pinned is None:
            return None
        pid = public_id(self._id_secret, pinned[0], pinned[1])
        return self.catalog_route(pid)

    def public_server_label(self, name: str) -> str:
        """The opaque public label for a server (P0.6): public monitoring rows
        never carry the raw internal server name."""
        return server_label(self._id_secret, name)

    def public_server_revision(self, name: str) -> str | None:
        """The opaque worker-revision token for a server (P1.5 privacy).

        The dashboard persists this token instead of the raw origin, so
        browser storage never carries internal URLs, IPs, ports or
        credentials. Derived from the config-level identity (name, origin,
        inline key, env-variable name) — stable across refreshes and restarts
        while the config is unchanged; a replacement worker (same name,
        different origin or credentials) yields a different token.
        ``_by_name`` is staged with the snapshot at publication (P0.2), so
        the token is always consistent with the published world."""
        server = self._by_name.get(name)
        if server is None:
            return None
        return worker_revision(self._id_secret, server.name, server.origin,
                               server.api_key, server.api_key_env)

    def origin_of(self, name: str) -> str | None:
        server = self._by_name.get(name)
        return server.origin if server else None

    def api_key_of(self, name: str) -> str | None:
        server = self._by_name.get(name)
        return server.api_key if server else None
