"""Server registry: discovery, health states and the immutable route snapshot.

Plan Phase 2 behaviour:
- Poll every origin's ``GET /v1/models`` concurrently on startup and every
  ``discovery_interval_seconds``; a short ``GET /status`` distinguishes ready
  from busy. Probes never trigger generation.
- Publish opaque secret-derived public IDs (``gateway.ids``, P0.6) and verified
  limits; accept only valid model IDs; reject collisions defensively.
- P1.17/P2.7: every route carries sanitized per-model capabilities — the
  worker's verified ``architecture`` modalities (vision, image generation)
  from ``/v1/models``, plus explicit config declarations for tool calling and
  reasoning (no HTTP signal exists). Unknown stays unknown; the catalog is
  refreshed with every discovery cycle, so reloads, model switches and worker
  restarts republish it automatically.
- Track ``starting``/``ready``/``busy``/``unloaded``/``unauthorized``/
  ``unreachable``/``incompatible`` per server. Failed routes stay visible with
  their last success time but are excluded from new traffic; a valid probe
  recovers them.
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
import time
from dataclasses import dataclass, field, replace
from enum import Enum

import aiohttp

from .config import GatewayConfig, ServerConfig
from .ids import (FALLBACK_SECRET, IdError, load_or_create_secret, public_id,
                  server_label, worker_revision)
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
    context: int | None = None
    output_limit: int | None = None
    published_at: float = 0.0
    #: P1.17/P2.7: sanitized per-model capabilities from the worker's own
    #: ``/v1/models`` entry (verified) plus explicit config declarations
    #: (P2.7). Keys: ``input_modalities``, ``output_modalities`` (lists or
    #: None), ``vision``, ``image_generation`` (bool or None — verified),
    #: ``tool_calling``, ``reasoning`` (bool or None — declared only; the
    #: worker reports no HTTP signal for them). Unknown stays None; support
    #: is never inferred from a model name or context size.
    capabilities: dict = field(default_factory=dict)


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

    def server(self, name: str) -> ServerInfo | None:
        for info in self.servers:
            if info.name == name:
                return info
        return None


class UnknownModel(KeyError):
    """No route with this public ID exists."""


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
    generation derive from them. Tool calling and reasoning have no HTTP
    signal and stay None here — the config declaration fills them (P2.7).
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


def _limits_from_model(entry: dict) -> tuple[int | None, int | None]:
    meta = entry.get("meta") or {}
    llamaswap = meta.get("llamaswap") or {}
    limit = entry.get("limit") or {}
    context = _first_present(
        entry.get("max_model_len"), entry.get("context_length"),
        entry.get("max_context_length"), meta.get("n_ctx"), limit.get("context"),
    )
    output = _first_present(limit.get("output"), llamaswap.get("max_output_tokens"))
    return (context if isinstance(context, int) else None,
            output if isinstance(output, int) else None)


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
            self._generation += 1
            self._config = config
        await self.probe_all()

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
        display: dict[str, str] = {}
        unsafe: list[str] = []
        for server in config.servers:
            if is_infrastructure_like_name(server.name, origin_hosts):
                display[server.name] = server_label(self._id_secret, server.name)
                unsafe.append(server.name)
            else:
                display[server.name] = server.name
        self._display_names = display
        self._redact_dir = ServerDirectory(
            (server.name, server.origin, display[server.name])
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
                            name, display[name])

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
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def _run(self) -> None:
        await self.probe_all()
        interval = self._config.discovery_interval_seconds
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            await self.probe_all()

    # -- probing ----------------------------------------------------------

    async def _session_or_new(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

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
            *(self._probe_server(server) for server in servers),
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
        snapshot = self._merge(infos)
        async with self._lock:
            if generation != self._generation:
                # A newer configuration replaced this one while probing; the
                # stale results yield instead of overwriting the new state.
                log.debug("discarding probe results of generation %d (now %d)",
                          generation, self._generation)
                return self._snapshot
            self._publish(snapshot, config, generation)
        return snapshot

    def _merge(self, probed: list[ServerInfo]) -> RegistrySnapshot:
        """Combine probe results with previous knowledge.

        A server whose probe failed keeps its previous routes and last success
        time (visible, excluded from routing). A valid probe replaces routes.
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
                    info = ServerInfo(
                        name=info.name,
                        origin=info.origin,
                        state=info.state,
                        routes=old.routes,
                        last_probe=info.last_probe,
                        last_success=old.last_success,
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
            merged.append(info)
        routes: dict[str, Route] = {}
        for info in merged:
            if info.state not in ROUTABLE_STATES:
                continue
            for route in info.routes:
                existing = routes.get(route.public_id)
                if existing is not None and (existing.server, existing.model_id) != (route.server, route.model_id):
                    # Defensive: public IDs are injective, so a collision means
                    # something upstream changed shape. Reject the duplicate.
                    log.error("route id collision %r: %s vs %s", route.public_id,
                              (existing.server, existing.model_id), (route.server, route.model_id))
                    continue
                routes[route.public_id] = route
        return RegistrySnapshot(published_at=time.time(), servers=tuple(merged), routes=routes)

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

        routes: list[Route] = []
        seen_ids: set[str] = set()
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
            routes.append(Route(public_id=pid, server=server.name, model_id=model_id,
                                context=context, output_limit=output,
                                published_at=time.time(),
                                capabilities=_capabilities_from_entry(entry)))

        # Config-level policy: an entry with enabled=false persists an exclusion
        # across rediscovery (the model stays off the published world until it
        # is re-enabled). Entries with enabled=true carry alias/monitor policy;
        # a declared model the backend does not serve simply has no route yet.
        if server.models is not None:
            disabled = {m.id for m in server.models if not m.enabled}
            if disabled:
                routes = [r for r in routes if r.model_id not in disabled]

        # P2.7: apply the server's explicit capability declarations. These fill
        # only what the worker does not report (tool calling, reasoning);
        # verified fields are never overwritten. An absent declaration keeps
        # them unknown — never guessed from names or context size.
        declared = server.capabilities or {}
        if declared:
            routes = [
                replace(r, capabilities={
                    **r.capabilities,
                    **({"tool_calling": declared["tools"]} if "tools" in declared else {}),
                    **({"reasoning": declared["reasoning"]} if "reasoning" in declared else {}),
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
            info = None
            if route is None:
                # Known but not routable (failed probe): still report 503, not 404.
                for candidate in self._snapshot.servers:
                    match = next((r for r in candidate.routes if r.public_id == public), None)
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
                    # The alias is pinned to this (server, model): a model that
                    # is not currently served stays stale — never silently
                    # rebound to a different one.
                    raise StaleIdentity(
                        Route(public_id=pid, server=server_name, model_id=model_id),
                        None,
                        message=f"alias {public!r} is pinned to {pid}, "
                                f"which is not currently served")
            server = self._by_name.get(route.server)
            if (model_guard and server is not None and server.expected_model
                    and route.model_id != server.expected_model):
                # Stale route: refresh discovery outside the lock.
                asyncio.ensure_future(self._refresh(route.server))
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
                    asyncio.ensure_future(self._refresh(server.name))
                    return WORKER_IDENTITY_UNKNOWN, None
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("identity probe of %s failed: %r", server.name, exc)
            asyncio.ensure_future(self._refresh(server.name))
            return WORKER_IDENTITY_UNKNOWN, None
        if not isinstance(payload, dict):
            asyncio.ensure_future(self._refresh(server.name))
            return WORKER_IDENTITY_UNKNOWN, None
        loaded = payload.get("model")
        if (payload.get("loaded") is False or not isinstance(loaded, str)
                or not loaded.strip()):
            # Nothing loaded where a model is expected: stale, never a guess.
            asyncio.ensure_future(self._refresh(server.name))
            return WORKER_IDENTITY_STALE, None
        loaded = loaded.strip()
        if loaded != expected:
            asyncio.ensure_future(self._refresh(server.name))
            return WORKER_IDENTITY_STALE, loaded
        return WORKER_IDENTITY_OK, loaded

    def route_server(self, snapshot: RegistrySnapshot, public: str) -> str | None:
        for info in snapshot.servers:
            if any(r.public_id == public for r in info.routes):
                return info.name
        return None

    async def refresh(self, server_name: str) -> None:
        """Public entry point for an immediate one-server re-probe (P0.2/P0.5
        stale recovery): components call this when observed state contradicts
        the published world, outside any lock hold."""
        await self._refresh(server_name)

    async def _refresh(self, server_name: str) -> None:
        """Immediate re-probe of one server (stale-identity recovery)."""
        server = self._by_name.get(server_name)
        if server is None:
            return
        generation = self._generation
        try:
            info = await self._probe_server(server)
        except Exception as exc:  # noqa: BLE001
            log.warning("refresh of %s failed: %r", server_name, exc)
            return
        async with self._lock:
            if generation != self._generation:
                return                      # replaced while refreshing
            snapshot = self._merge([info] + [i for i in self._snapshot.servers
                                             if i.name != server_name])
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
        """Resolve a public ID or a config alias to its published route
        (P1.17 catalog lookups: GET /v1/models/{id}). The snapshot is
        immutable, so no lock hold is needed; an alias resolves through the
        same pinning admit() uses — a pinned model that is not currently
        served has no route and stays absent."""
        route = self._snapshot.routes.get(public_or_alias)
        if route is not None:
            return route
        pinned = self._alias_targets().get(public_or_alias)
        if pinned is None:
            return None
        pid = public_id(self._id_secret, pinned[0], pinned[1])
        return self._snapshot.routes.get(pid)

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
