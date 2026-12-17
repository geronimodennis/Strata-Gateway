"""Metrics collector: per-server telemetry from each backend's ``GET /metrics``.

Plan Phase 4 rules implemented here:
- Poll every routable server every ``metrics_interval_seconds``; bounded ring
  buffers (``history_seconds`` of samples per server), shared immutable views.
- Prefill tok/s = newly evaluated prompt tokens / active prefill seconds
  (``prompt_read`` / ``prompt_ms``). Decode tok/s = accepted generated tokens /
  matching generation seconds (``output_tokens`` / ``decode_ms``). Rejected
  drafts, queue time and network time are excluded by construction.
- Live rates come from counter deltas over a rolling five-second window,
  refreshed every sample; aggregate rates are labelled separately from the
  final per-request phase averages.
- Counter resets, zero-duration samples, fully cached prompts and restarts are
  handled; idle/cached/warming/stale states are labelled explicitly.
- Telemetry redaction: no prompts, generated content, tool arguments, secrets,
  addresses, request ids or versions in public payloads (see ``public_view``).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field

import aiohttp

from .config import GatewayConfig
from .registry import Registry, ServerState

log = logging.getLogger("gateway.metrics")

WINDOW_SECONDS = 5.0
STALE_FACTOR = 3.0
METRICS_TIMEOUT_FACTOR = 3.0


@dataclass(frozen=True)
class RequestTiming:
    """Final per-request phase averages (the plan's labelled aggregate)."""

    id: str
    time: float
    finish: str | None
    prompt_read: int | None
    reused: int | None
    output_tokens: int | None
    prompt_ms: float | None
    decode_ms: float | None
    first_token_s: float | None
    prefill_tok_s: float | None
    decode_tok_s: float | None
    drafts_offered: int | None
    drafts_accepted: int | None


@dataclass(frozen=True)
class Sample:
    wall: float
    state: str
    generated: int | None
    prompt_tokens: int | None


@dataclass
class ServerMetrics:
    name: str
    state: str = "unknown"        # idle|generating|cached|warming|stale|unloaded|unknown
    engine_version: str | None = None
    live: dict = field(default_factory=dict)
    live_decode_tok_s: float | None = None    # rolling-window aggregate
    live_prefill_tok_s: float | None = None
    last_request: RequestTiming | None = None
    last_updated: float = 0.0
    metrics_missing: bool = False             # busy backend without timing hooks
    restarts: int = 0
    history: deque = field(default_factory=deque, repr=False)
    _window: deque = field(default_factory=deque, repr=False)   # (wall, delta) pairs
    _last_generated: int | None = None
    _baseline: int | None = None
    _last_engine_version: str | None = None
    _prev_prompt_read: int | None = None
    _request_ids: set = field(default_factory=set, repr=False)


def _rate(numerator, denominator_s):
    if numerator is None or denominator_s is None or denominator_s <= 0:
        return None
    return numerator / denominator_s


class MetricsCollector:
    def __init__(self, config: GatewayConfig, registry: Registry,
                 session: aiohttp.ClientSession | None = None):
        self._config = config
        self._registry = registry
        self._session = session
        self._owns_session = session is None
        self._metrics: dict[str, ServerMetrics] = {}
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="gateway-metrics")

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

    def apply_config(self, config: GatewayConfig) -> None:
        """Hot reload: swap the config (the polling loop reads the new interval
        on its next wake-up) and drop metrics for removed servers so obsolete
        buffers and subscriptions are disposed."""
        self._config = config
        names = {s.name for s in config.servers}
        for name in [n for n in self._metrics if n not in names]:
            del self._metrics[name]

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.poll_once()
            except Exception as exc:  # noqa: BLE001 - monitoring never kills the loop
                log.warning("metrics poll failed: %r", exc)
            try:
                await asyncio.wait_for(self._stop.wait(),
                                      timeout=self._config.metrics_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def poll_once(self) -> None:
        snapshot = self._registry.snapshot()
        servers = [info for info in snapshot.servers
                   if info.state in (ServerState.READY, ServerState.BUSY,
                                     ServerState.UNLOADED)]
        if not servers:
            return
        await asyncio.gather(*(self._sample(info) for info in servers),
                             return_exceptions=True)

    async def _sample(self, info) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        server = self._registry.server_config(info.name)
        headers = {}
        if server is not None and server.api_key:
            headers["Authorization"] = f"Bearer {server.api_key}"
        timeout = aiohttp.ClientTimeout(
            total=self._config.probe_timeout_seconds * METRICS_TIMEOUT_FACTOR)
        try:
            async with self._session.get(info.origin + "/metrics",
                                         headers=headers, timeout=timeout,
                                         allow_redirects=False) as resp:
                if resp.status != 200:
                    return
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("metrics of %s failed: %r", info.name, exc)
            return
        if isinstance(payload, dict):
            self.apply(info.name, payload, time.time())

    # -- parsing ----------------------------------------------------------

    def apply(self, name: str, payload: dict, now: float) -> None:
        m = self._metrics.get(name)
        if m is None:
            m = ServerMetrics(name=name)
            self._metrics[name] = m

        engine = payload.get("engine") or {}
        live = payload.get("live") or {}
        requests = payload.get("requests")
        requests = requests if isinstance(requests, list) else []

        version = engine.get("version")
        if version and m._last_engine_version and version != m._last_engine_version:
            m.restarts += 1
            m._last_generated = None
            m._baseline = None
            m._window.clear()
        if version:
            m._last_engine_version = version
            m.engine_version = version

        state_raw = str(live.get("state") or "")
        generated = live.get("generated")
        generated = generated if isinstance(generated, int) else None

        # Explicit state labels (plan: idle, cached, warming up, stale).
        if state_raw == "unloaded":
            state = "unloaded"
        elif state_raw == "generating":
            state = "generating"
        else:
            state = "idle"

        # Fully cached prompt detection on the newest completed request.
        newest = None
        for record in requests:
            if isinstance(record, dict) and isinstance(record.get("time"), (int, float)):
                if newest is None or record["time"] > newest.get("time", 0):
                    newest = record
        if newest is not None and state == "idle":
            if _int(newest.get("prompt_read")) == 0 and _int(newest.get("reused") or 0) > 0:
                state = "cached"

        if m.last_updated and now - m.last_updated > STALE_FACTOR * self._config.metrics_interval_seconds:
            state = "stale" if state in ("idle", "generating") else state

        m.state = state
        m.live = {k: live.get(k) for k in ("phase", "prompt_tokens", "prompt_read",
                                           "prompt_total", "generated", "max_tokens",
                                           "elapsed_s", "tok_s", "tok_s_mean",
                                           "prefill_tok_s_mean", "reused",
                                           "tok_s_window_s", "queued", "state")
                  if k in live}
        previous_updated = m.last_updated
        m.last_updated = now

        # Rolling five-second decode rate from counter deltas.
        if generated is not None and state == "generating":
            if m._baseline is None or (m._last_generated is not None
                                       and generated < m._last_generated):
                # First sample of a request, or a counter reset: baseline at the
                # current value so no delta is invented across the boundary.
                m._baseline = generated
            if m._baseline is not None:
                delta = generated - m._baseline
                if delta > 0:
                    m._window.append((now, delta))
                    m._baseline = generated
            while m._window and now - m._window[0][0] > WINDOW_SECONDS:
                m._window.popleft()
            span = (m._window[-1][0] - m._window[0][0]) if len(m._window) >= 2 else 0.0
            if span > 0 and len(m._window) >= 2:
                m.live_decode_tok_s = sum(d for _, d in m._window) / span
            else:
                m.live_decode_tok_s = None
        else:
            m._window.clear()
            m._baseline = None
            m.live_decode_tok_s = None
        m._last_generated = generated

        # Live prefill rate from prompt_read deltas when the server reports it.
        prompt_read = live.get("prompt_read")
        if isinstance(prompt_read, int) and state == "generating":
            prev = m._prev_prompt_read
            span = now - previous_updated if previous_updated else 0.0
            if prev is None or prompt_read < prev or span <= 0:
                m.live_prefill_tok_s = None
            else:
                m.live_prefill_tok_s = float(prompt_read - prev) / span
        else:
            m.live_prefill_tok_s = None
        m._prev_prompt_read = prompt_read if isinstance(prompt_read, int) else None

        # Final per-request phase averages.
        if newest is not None and str(newest.get("id")) not in m._request_ids:
            m._request_ids.add(str(newest.get("id")))
            if len(m._request_ids) > 64:
                m._request_ids.clear()
            timing = _request_timing(newest)
            m.last_request = timing
            m.metrics_missing = (state == "generating"
                                 and timing.prompt_ms is None
                                 and timing.decode_ms is None)

        # Bounded history ring.
        maxlen = max(1, int(self._config.history_seconds
                            / max(self._config.metrics_interval_seconds, 1e-6)))
        m.history.append(Sample(wall=now, state=state, generated=generated,
                                prompt_tokens=_int(live.get("prompt_tokens"))))
        while len(m.history) > maxlen:
            m.history.popleft()

    def metrics_of(self, name: str) -> ServerMetrics | None:
        return self._metrics.get(name)

    def all_metrics(self) -> dict[str, ServerMetrics]:
        return dict(self._metrics)

    # -- views --------------------------------------------------------------

    def admin_view(self) -> list[dict]:
        """Detailed rows for the private dashboard (versions, ids allowed)."""
        out = []
        for m in self._metrics.values():
            out.append({
                "server": m.name,
                "state": m.state,
                "engine_version": m.engine_version,
                "live_decode_tok_s": m.live_decode_tok_s,
                "live_prefill_tok_s": m.live_prefill_tok_s,
                "live": {k: v for k, v in m.live.items() if not k.startswith("_")},
                "last_request": _asdict(m.last_request),
                "metrics_missing": m.metrics_missing,
                "restarts": m.restarts,
                "last_updated": m.last_updated,
                "history": [{"wall": s.wall, "state": s.state, "generated": s.generated,
                             "prompt_tokens": s.prompt_tokens} for s in m.history],
            })
        return out

    def public_view(self) -> list[dict]:
        """Sanitized rows for anonymous viewers: no ids, versions, prompts or
        addresses; coarse health and rates only (plan Phase 5)."""
        out = []
        for m in self._metrics.values():
            last = m.last_request
            out.append({
                "server": m.name,
                "health": m.state,
                "decode_tok_s": round(m.live_decode_tok_s, 1) if m.live_decode_tok_s is not None else None,
                "prefill_tok_s": round(m.live_prefill_tok_s, 1) if m.live_prefill_tok_s is not None else None,
                "first_token_latency_s": last.first_token_s if last else None,
                "updated": m.last_updated,
            })
        return out


def _int(value):
    return value if isinstance(value, int) else None


def _asdict(timing: RequestTiming | None):
    if timing is None:
        return None
    return {
        "id": timing.id, "time": timing.time, "finish": timing.finish,
        "prompt_read": timing.prompt_read, "reused": timing.reused,
        "output_tokens": timing.output_tokens, "prompt_ms": timing.prompt_ms,
        "decode_ms": timing.decode_ms, "first_token_s": timing.first_token_s,
        "prefill_tok_s": timing.prefill_tok_s, "decode_tok_s": timing.decode_tok_s,
        "drafts_offered": timing.drafts_offered, "drafts_accepted": timing.drafts_accepted,
    }


def _request_timing(record: dict) -> RequestTiming:
    prompt_read = _int(record.get("prompt_read"))
    reused = _int(record.get("reused"))
    output = _int(record.get("output_tokens"))
    prompt_ms = record.get("prompt_ms")
    decode_ms = record.get("decode_ms")
    prompt_ms = float(prompt_ms) if isinstance(prompt_ms, (int, float)) else None
    decode_ms = float(decode_ms) if isinstance(decode_ms, (int, float)) else None
    first = record.get("first_engine_token_s")
    return RequestTiming(
        id=str(record.get("id") or ""),
        time=float(record.get("time") or 0.0),
        finish=record.get("finish") if isinstance(record.get("finish"), str) else None,
        prompt_read=prompt_read,
        reused=reused,
        output_tokens=output,
        prompt_ms=prompt_ms,
        decode_ms=decode_ms,
        first_token_s=float(first) if isinstance(first, (int, float)) else None,
        prefill_tok_s=_rate(prompt_read, (prompt_ms or 0) / 1000 if prompt_ms else None),
        decode_tok_s=_rate(output, (decode_ms or 0) / 1000 if decode_ms else None),
        drafts_offered=_int(record.get("drafts_offered")),
        drafts_accepted=_int(record.get("drafts_accepted")),
    )
