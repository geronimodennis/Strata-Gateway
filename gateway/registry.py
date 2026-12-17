"""Server registry: discovery, health states and the immutable route snapshot.

Plan Phase 2 behaviour:
- Poll every origin's ``GET /v1/models`` concurrently on startup and every
  ``discovery_interval_seconds``; a short ``GET /status`` distinguishes ready
  from busy. Probes never trigger generation.
- Publish stable public IDs (``gateway.ids``) and verified limits; accept only
  valid model IDs; reject collisions defensively.
- Track ``starting``/``ready``/``busy``/``unloaded``/``unauthorized``/
  ``unreachable``/``incompatible`` per server. Failed routes stay visible with
  their last success time but are excluded from new traffic; a valid probe
  recovers them.
- The snapshot is swapped atomically under one lock; backend admission
  (including the opt-in ``expected_model`` check) takes the same lock, so a
  mid-request model swap can never race a stale route.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum

import aiohttp

from .config import GatewayConfig, ServerConfig
from .ids import IdError, public_id, split_public_id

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


@dataclass(frozen=True)
class Route:
    public_id: str
    server: str
    model_id: str
    context: int | None = None
    output_limit: int | None = None
    published_at: float = 0.0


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

    def __init__(self, route: Route, expected: str | None):
        super().__init__(f"{route.public_id}: backend identity is stale (expected {expected!r})")
        self.route = route
        self.expected = expected


def _first_present(*values):
    for value in values:
        if value is not None:
            return value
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
    return (context if isinstance(context, int) else None,
            output if isinstance(output, int) else None)


class Registry:
    def __init__(self, config: GatewayConfig, session: aiohttp.ClientSession | None = None):
        self._config = config
        self._session = session
        self._owns_session = session is None
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._snapshot = RegistrySnapshot(
            published_at=time.time(),
            servers=tuple(
                ServerInfo(name=s.name, origin=s.origin, state=ServerState.STARTING)
                for s in config.servers
            ),
            routes={},
        )
        self._by_name = {s.name: s for s in config.servers}

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="gateway-discovery")

    async def apply_config(self, config: GatewayConfig) -> None:
        """Hot reload: swap the config, rebind server entries and re-probe.

        Only affected components change: the outbound session is kept, the
        discovery loop picks up the new interval on its next wake-up, and a
        removed server drops out of routing immediately (new requests for it
        get 404/503) while in-flight requests keep the server object they were
        admitted with, so they drain gracefully.
        """
        self._config = config
        self._by_name = {s.name: s for s in config.servers}
        await self.probe_all()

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
        servers = self._config.servers
        if not servers:
            async with self._lock:
                snapshot = RegistrySnapshot(published_at=time.time(),
                                            servers=self._snapshot.servers,
                                            routes={})
                self._snapshot = snapshot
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
            self._snapshot = snapshot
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
                if old is not None:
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
                    )
                else:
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
                pid = public_id(server.name, model_id)
            except IdError:
                log.warning("skipping unencodable model id %r on %s", model_id, server.name)
                continue
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            context, output = _limits_from_model(entry)
            routes.append(Route(public_id=pid, server=server.name, model_id=model_id,
                                context=context, output_limit=output,
                                published_at=time.time()))

        if not routes:
            return ServerInfo(name=server.name, origin=server.origin,
                              state=ServerState.UNLOADED, last_probe=now,
                              last_success=now, routes=())

        # Verified readiness: distinguish busy from ready without generating.
        busy_detail: dict = {}
        busy = False
        try:
            async with session.get(server.origin + "/status",
                                   headers=headers, timeout=timeout,
                                   allow_redirects=False) as resp:
                if resp.status == 200:
                    status_payload = await resp.json(content_type=None)
                    if isinstance(status_payload, dict):
                        busy = bool(status_payload.get("busy"))
                        busy_detail = {k: status_payload.get(k) for k in
                                       ("phase", "prompt_tokens", "generated", "queued")
                                       if k in status_payload}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("status probe of %s failed: %r", server.name, exc)

        return ServerInfo(name=server.name, origin=server.origin,
                          state=ServerState.BUSY if busy else ServerState.READY,
                          routes=tuple(routes), last_probe=now, last_success=now,
                          consecutive_failures=0, busy_detail=busy_detail)

    # -- access ------------------------------------------------------------

    def snapshot(self) -> RegistrySnapshot:
        return self._snapshot

    async def admit(self, public: str) -> Route:
        """Resolve a public ID to a routable route under the registry lock.

        Raises UnknownModel, ServerUnavailable or StaleIdentity. The lock is
        held across the expected-model check and the caller's dispatch keeps
        the returned origin, pinning in-flight requests to it.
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
                raise UnknownModel(public)
            server = self._by_name.get(route.server)
            if server is not None and server.expected_model and route.model_id != server.expected_model:
                # Stale route: refresh discovery outside the lock.
                asyncio.ensure_future(self._refresh(route.server))
                raise StaleIdentity(route, server.expected_model)
            if info is None:
                info = self._snapshot.server(route.server)
            if info is not None and info.state not in ROUTABLE_STATES:
                raise ServerUnavailable(route, info.state)
            return route

    def route_server(self, snapshot: RegistrySnapshot, public: str) -> str | None:
        for info in snapshot.servers:
            if any(r.public_id == public for r in info.routes):
                return info.name
        return None

    async def _refresh(self, server_name: str) -> None:
        """Immediate re-probe of one server (stale-identity recovery)."""
        server = self._by_name.get(server_name)
        if server is None:
            return
        try:
            info = await self._probe_server(server)
        except Exception as exc:  # noqa: BLE001
            log.warning("refresh of %s failed: %r", server_name, exc)
            return
        async with self._lock:
            snapshot = self._merge([info] + [i for i in self._snapshot.servers if i.name != server_name])
            self._snapshot = snapshot

    # -- helpers ----------------------------------------------------------

    def server_config(self, name: str) -> ServerConfig | None:
        return self._by_name.get(name)

    def origin_of(self, name: str) -> str | None:
        server = self._by_name.get(name)
        return server.origin if server else None

    def api_key_of(self, name: str) -> str | None:
        server = self._by_name.get(name)
        return server.api_key if server else None
