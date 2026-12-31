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
  handled; idle/reading/cached/warming/stale states are labelled explicitly.
- Telemetry redaction: no prompts, generated content, tool arguments, secrets,
  addresses, request ids or versions in public payloads (see ``public_view``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field

import aiohttp

from .config import GatewayConfig
from .registry import Registry, ServerState, public_label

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
    state: str = "unknown"        # idle|reading|generating|cached|warming|stale|unloaded|unknown
    engine_version: str | None = None
    live: dict = field(default_factory=dict)
    live_decode_tok_s: float | None = None    # rolling-window aggregate
    live_prefill_tok_s: float | None = None
    last_request: RequestTiming | None = None
    last_updated: float = 0.0
    metrics_missing: bool = False             # busy backend without timing hooks
    restarts: int = 0
    history: deque = field(default_factory=deque, repr=False)
    # P1.5: normalized native telemetry groups (allowlisted fields only; the
    # raw worker payload never reaches the browser). Absent/wrong-typed values
    # stay None; zero is preserved as a valid reading.
    engine: dict = field(default_factory=dict)
    hardware: dict = field(default_factory=dict)
    hardware_static: dict = field(default_factory=dict)
    totals: dict = field(default_factory=dict)
    conversation_cache: dict = field(default_factory=dict)
    requests: list = field(default_factory=list)      # normalized, newest first
    requests_kept: int = 0                            # rows the worker retains
    series: dict = field(default_factory=dict)        # worker trend series for sparklines
    revision: int | None = None                       # registry generation at sample time
    _applied_seq: int | None = None                   # newest sample sequence applied (M09)
    _window: deque = field(default_factory=deque, repr=False)   # (start_wall, delta)
    _last_generated: int | None = None
    _live_id: str | int | None = None
    _baseline: int | None = None
    #: Wall time at which ``_baseline`` was captured — the start of the next
    #: delta's interval (P1.9: every delta is matched to its ACTUAL elapsed
    #: interval, never an off-by-one span).
    _baseline_wall: float | None = None
    _last_engine_version: str | None = None
    _prev_prompt_read: int | None = None
    _request_ids: set = field(default_factory=set, repr=False)


def _rate(numerator, denominator_s):
    if numerator is None or denominator_s is None or denominator_s <= 0:
        return None
    rate = numerator / denominator_s
    # R2: a non-finite result is unavailable, never published.
    return rate if math.isfinite(rate) else None


# --- P1.5 native telemetry allowlists (STRATA-MONITOR-API.md) ---------------
# Only approved fields are normalized from the worker's ``GET /metrics``; raw
# worker payloads never reach the browser. Fixtures fixtures/ally and
# fixtures/mf carry the same groups under ``json``. Values that are absent or
# of the wrong type stay None (an explicit unavailable reading), and zero is a
# valid reading that is never collapsed to None.
ENGINE_KEYS = ("model", "version", "max_context", "kv", "kv_resident",
               "expert_slots", "expert_cache_mib", "spec", "drafting",
               "mtp_max", "lookup", "images", "gen", "cvec")
HARDWARE_KEYS = ("gpu_util", "gpu_temp", "gpu_power", "gpu_power_limit",
                 "gpu_mem_used", "gpu_mem_total", "gpu_pcie_bottleneck",
                 "gpu_pcie_rx_mb", "gpu_pcie_gen", "gpu_pcie_gen_max",
                 "gpu_pcie_width", "gpu_pcie_width_max",
                 "cpu", "ram_used", "ram_total", "disk_read_mb", "disk_write_mb")
HARDWARE_INT_KEYS = ("gpu_mem_used", "gpu_mem_total", "gpu_pcie_gen",
                     "gpu_pcie_gen_max", "gpu_pcie_width", "gpu_pcie_width_max",
                     "ram_used", "ram_total")
HARDWARE_STATIC_KEYS = ("gpu_name", "gpu_count", "gpu_note", "gpu_vram_total_mib",
                        "cpu_name", "cores", "threads", "sockets", "numa_nodes",
                        "psutil")
TOTALS_KEYS = ("since", "requests", "prompt_tokens", "reused",
               "output_tokens", "prompt_ms", "decode_ms")
CACHE_KEYS = ("enabled", "budget_mib", "slots", "parked", "bytes", "evictions",
              "parks", "restores", "last_event", "last_tokens", "last_at",
              "requests", "requests_reused", "reused_tokens", "prompt_tokens",
              "last_reused", "last_prompt")
# Recent-request rows (native ``requests[]``). Prefill is derived, never read:
# prefill_tok_s = 1000 * (prompt_tokens - reused) / prompt_ms for positive fresh
# tokens and time (API map). decode_tok_s is reported by the worker.
REQUEST_KEYS = ("id", "time", "finish", "prompt_tokens", "reused",
                "prompt_read", "output_tokens", "prompt_ms", "decode_ms",
                "decode_tok_s", "duration_s", "gen", "hit_rate",
                "drafts_offered", "drafts_accepted")
# Trend series the worker keeps for itself (``history``); used for sparklines.
SERIES_KEYS = ("gpu_util", "gpu_mem_used", "gpu_temp", "gpu_power", "cpu",
               "ram_used", "disk_read_mb", "gpu_pcie_rx_mb", "tok_s",
               "prefill_tok_s_mean")

# --- Memory/performance bounds (security review, 24 December 2026) ----------
# Every worker-controlled quantity is hard-capped at ingest so a hostile or
# broken worker can never grow the retained buffers, the views or the
# responses beyond these bounds. The defaults (900 s history at a 1 s
# interval) are unchanged; the caps only bite past them.

#: Hard cap on any single trend series handed to the browser, independent of
#: the configured history window (bounded shared history, M09).
SERIES_CAP = 900

#: Cap on retained request rows served from an expanded (``?requests=all``)
#: sample. The native keeps up to 500; the gateway never serves more.
REQUESTS_CAP = 500

#: The native default ``GET /metrics`` sample carries the last 12 request rows;
#: the gateway bounds its shared copy to the same window unless the owner
#: requests the expanded retained sample (M09, bounded shared history).
DEFAULT_REQUEST_ROWS = 12

#: Hard cap on the history ring, independent of the configured window: even
#: an absurd ``history_seconds`` cannot retain more than this many samples.
HISTORY_SAMPLES_CAP = 3600

#: Cap on any worker-controlled string (engine model/version, hardware names,
#: cache events, finish reasons, live values): truncated at ingest so a huge
#: string never reaches a view or the dashboard.
TEXT_MAX = 256

#: Cap on a request id kept for duplicate detection and published per row.
REQUEST_ID_MAX = 128

#: Cap on the number of distinct request ids tracked per worker (the set is
#: cleared wholesale past the cap — bounded, never growing).
REQUEST_IDS_CAP = 64

#: Cap on the request rows read from ONE worker sample before normalization.
#: The native sends newest first and retains at most 500, so the cap never
#: drops a newer row in practice; an absurd list is cut at ingest instead of
#: normalized row by row.
MAX_INBOUND_REQUEST_ROWS = 1000

#: Hard bound on the ``/metrics`` response read BEFORE JSON parsing: a worker
#: that answers with something absurd is skipped, never buffered whole, and
#: the raw bytes are never retained (only allowlisted fields are normalized).
MAX_METRICS_RESPONSE_BYTES = 2 * 1024 * 1024

#: The live fields copied from the worker's ``live`` block (normalized views
#: type them again on publish; strings are capped at ingest).
_LIVE_FIELDS = ("phase", "prompt_tokens", "prompt_read",
                "prompt_total", "generated", "max_tokens",
                "elapsed_s", "tok_s", "tok_s_mean",
                "prefill_tok_s_mean", "reused",
                "tok_s_window_s", "queued", "state")


def _num(value):
    """Keep a real number; bools, strings, NaN and infinities become None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not -1e100 <= value <= 1e100:
        return None
    return value


def _int(value):
    return value if type(value) is int and abs(value) < 2**64 else None


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value, max_len: int = TEXT_MAX):
    """A worker-controlled string, bounded: None unless it is a str, and
    truncated to ``max_len`` so a huge string never reaches a view (memory
    hardening, security review 24 December 2026)."""
    if not isinstance(value, str):
        return None
    return value[:max_len]


_SAFE_CALLER_CLIENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _+\-/]{0,63}$")
_SAFE_CALLER_THREAD = re.compile(r"^#[A-Za-z0-9_-]{1,64}$")
_SAFE_CALLER_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def _safe_caller(record) -> dict | None:
    """Return only the logical caller fields safe for the private dashboard.

    The native caller object also contains ``ip``, ``ua`` and other transport
    data. Those are deliberately never published by the gateway. The short
    thread token is accepted only in its opaque ``#token`` form.
    """
    caller = record.get("caller")
    if not isinstance(caller, dict):
        return None
    client = caller.get("client")
    thread = caller.get("thread")
    dialect = caller.get("dialect")
    shape = caller.get("shape")
    out = {}
    if isinstance(client, str) and _SAFE_CALLER_CLIENT.fullmatch(client):
        out["client"] = client
    if isinstance(thread, str) and _SAFE_CALLER_THREAD.fullmatch(thread):
        out["thread"] = thread
    if isinstance(dialect, str) and _SAFE_CALLER_TOKEN.fullmatch(dialect):
        out["dialect"] = dialect
    if isinstance(shape, str) and _SAFE_CALLER_TOKEN.fullmatch(shape):
        out["shape"] = shape
    return out or None


def _bool(value):
    return value if isinstance(value, bool) else None


#: R2 (P0): the native ``hardware.gpu_pcie_bottleneck`` is an object naming
#: the card with the slowest PCIe link (``terminal/serve/telemetry.py``
#: ``pcie_bottleneck``): five optional integer fields from ONE card. The
#: gateway validates exactly those approved keys and types — an arbitrary
#: dict from the worker never reaches any view unvalidated (the reviewer
#: reproduction: an extra harmless field reached anonymous
#: ``/public/overview`` in both listener modes).
_PCIE_BOTTLENECK_KEYS = ("card", "gen", "gen_max", "width", "width_max")


def _pcie_bottleneck(value):
    """Strictly validated ``gpu_pcie_bottleneck``: a dict, or None; only the
    five approved integer fields pass, unknown keys and wrong-typed values
    are dropped; an empty result stays None (unavailable, never synthetic)."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in _PCIE_BOTTLENECK_KEYS:
        found = value.get(key)
        if _int(found) is not None and 0 <= found <= 65535:
            out[key] = found
    return out or None


def _pick(source: dict, keys, coerce) -> dict:
    """Copy an allowlisted subset of ``source``, coercing each value."""
    return {key: coerce(source.get(key)) for key in keys}


#: R2 (P0): the public ``live`` block — the explicit approved fields and
#: types the anonymous snapshot may carry. A wrong-typed, non-finite or
#: unexpected value is OMITTED (the renderer's existing missing-state marker
#: covers it); a valid zero or false is preserved. Nothing passes through
#: raw: no arbitrary dicts, prompts, outputs, tool content, credentials,
#: addresses, versions, request ids or raw errors.
_PUBLIC_LIVE_TYPES = {
    "phase": str,
    "state": str,
    "prompt_tokens": int,
    "prompt_read": int,
    "prompt_total": int,
    "generated": int,
    "max_tokens": int,
    "reused": int,
    "queued": int,
    "elapsed_s": float,
    "tok_s": float,
    "tok_s_mean": float,
    "prefill_tok_s_mean": float,
    "tok_s_window_s": float,
}


def _public_value(value, kind):
    """One approved public value: None unless it matches the declared type
    (ints reject bools; numbers must be finite; strings stay strings)."""
    if kind is str:
        return value if value in ("idle", "reading", "reading the prompt",
                                  "generating", "generating tokens", "decode",
                                  "prefill", "unloaded", "cached", "loading",
                                  "warming up", "stale") else None
    if kind is int:
        return _int(value)
    return _num(value)


def public_live(live: dict) -> dict:
    """The public ``live`` block over one shared sample: allowlisted fields,
    declared types, finite numbers only (R2). Keys with invalid or unexpected
    values are omitted, never passed through raw."""
    out = {}
    for key, kind in _PUBLIC_LIVE_TYPES.items():
        value = _public_value(live.get(key), kind)
        if value is not None:
            out[key] = value
    return out


# --- Public-snapshot sanitisation (moved from gateway.app, 25 December 2026) --
# These helpers build the per-server public entries consumed by
# ``MetricsCollector.public_overview``; they live beside the other public
# allowlists so every public payload is sanitised in one place.

#: P1.7 follow-up: the trend-series cap for the public snapshot — smaller than
#: the private ``SERIES_CAP`` so the public payload stays light while the
#: charts still draw (bounded shared history).
PUBLIC_SERIES_CAP = 120

#: Engine fields withheld from the public snapshot — the raw backend model id
#: (the approved display label is published via the catalog instead) and the
#: internal engine version.
_PUBLIC_ENGINE_FIELDS = ("max_context", "kv_resident", "expert_slots",
                        "expert_cache_mib", "mtp_max", "lookup", "images", "gen")
_PUBLIC_ENGINE_LABELS = {
    "kv": ("int4", "int8", "fp16", "f16", "bf16", "q8_0", "q4_0", "auto"),
    "spec": ("on", "off", "auto", "mtp", "lookup", "none"),
    "drafting": ("on", "off", "auto", "mtp", "lookup", "none", "draft", "ngram"),
    "cvec": ("on", "off", "none"),
}


def _public_engine(engine: dict) -> dict:
    """The public ``engine`` group: approved fields only, label values matched
    against the approved vocabulary; anything else becomes ``None``."""
    result = {key: engine.get(key) for key in _PUBLIC_ENGINE_FIELDS}
    for key, allowed in _PUBLIC_ENGINE_LABELS.items():
        value = engine.get(key)
        numeric = key in ("spec", "cvec") and type(value) is int
        result[key] = value if numeric or value in allowed else None
    return result


def _public_request_row(timing) -> dict | None:
    """The last-request timing row without its identifier: request ids and
    client identifiers stay private; counts, times and rates are anonymized
    aggregates."""
    if timing is None:
        return None
    row = _asdict(timing)
    row.pop("id", None)
    if row["finish"] not in ("stop", "length", "max_tokens", "cancel",
                             "cancelled", "disconnect", "error", "timeout",
                             "tool_calls", "done", "eos", "aborted"):
        row["finish"] = None
    return row


def _normalize_request(record) -> dict | None:
    """One recent-request row with typed, allowlisted fields and a derived
    prefill rate. Returns None for a non-dict record."""
    if not isinstance(record, dict):
        return None
    out = {
        "id": str(record["id"])[:REQUEST_ID_MAX]
        if record.get("id") is not None else None,
        "time": _num(record.get("time")),
        "finish": _text(record.get("finish")),
        "prompt_tokens": _int(record.get("prompt_tokens")),
        "reused": _int(record.get("reused")),
        "prompt_read": _int(record.get("prompt_read")),
        "output_tokens": _int(record.get("output_tokens")),
        "prompt_ms": _num(record.get("prompt_ms")),
        "decode_ms": _num(record.get("decode_ms")),
        "decode_tok_s": _num(record.get("decode_tok_s")),
        "duration_s": _num(record.get("duration_s")),
        "gen": _int(record.get("gen")),
        "hit_rate": _num(record.get("hit_rate")),
        "drafts_offered": _int(record.get("drafts_offered")),
        "drafts_accepted": _int(record.get("drafts_accepted")),
        "caller": _safe_caller(record),
    }
    prompt = out["prompt_tokens"]
    reused = out["reused"] or 0
    prompt_ms = out["prompt_ms"]
    fresh = (prompt - reused) if prompt is not None else None
    out["prefill_tok_s"] = (_rate(fresh, prompt_ms / 1000)
                            if fresh is not None and fresh > 0 and prompt_ms else None)
    return out


def _normalize_series(history) -> dict:
    """The worker's own bounded trend series, each capped and typed. A missing
    or non-list series becomes an empty list (no chart, never a synthetic one)."""
    out = {}
    if not isinstance(history, dict):
        return out
    for key in SERIES_KEYS:
        values = history.get(key)
        if not isinstance(values, list):
            out[key] = []
            continue
        out[key] = [_num(v) for v in values[-SERIES_CAP:]]
    return out


async def _read_capped(stream, limit: int):
    """Read a response body up to ``limit`` bytes; None when it exceeds.

    The bound is enforced BEFORE parsing (memory hardening, security review
    24 December 2026): the reader stops at the bound instead of buffering the
    whole body, so a worker that answers with an absurd payload is skipped
    and the raw bytes are never retained.
    """
    chunks: list = []
    total = 0
    while total <= limit:
        chunk = await stream.read(limit + 1 - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > limit:
        return None
    return b"".join(chunks)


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
        #: M09: one self-pacing sampler task per monitored worker, so a slow or
        #: failed endpoint never stalls the healthy panels. Converged each cycle.
        self._samplers: dict[str, asyncio.Task] = {}
        self._next_seq = 0
        #: P1.5: when True the next regular poll fetches ``/metrics?requests=all``
        #: (the retained window) instead of the default last-12 sample. One shared
        #: upstream poll per worker per cycle regardless of viewer count (M09);
        #: the dashboard's retained-request checkbox sets this, never a per-viewer
        #: full-history fetch.
        self._requests_all = False
        # Memory/performance (security review, 24 December 2026): version-cached
        # views. The dashboard polls the admin and public surfaces every cycle;
        # rebuilding the rows per call duplicated the copy work on every poll.
        # ``_views_seq`` bumps on every applied sample, config reload, worker
        # removal and the requests-all toggle — the caches invalidate exactly
        # when the data or the serving configuration changes, never per request.
        # The cached rows are shared READ-ONLY between callers; a caller that
        # relabels or extends a row copies it first (the admin metrics handler
        # does), so the cache never exposes a mutable object it must keep
        # consistent.
        self._views_seq = 0
        self._admin_cache: tuple[int, list[dict]] | None = None
        #: (views_seq, registry generation, rows) — the public rows carry the
        #: registry-supplied opaque label and safe display name, so the
        #: registry generation is part of their identity.
        self._public_cache: tuple[int, int, list[dict]] | None = None
        #: (views_seq, registry generation, snapshot published_at, rows) — the
        #: FULL public snapshot entries served by ``/public/overview``. The
        #: registry ``published_at`` is part of the identity because the
        #: admission state (health), monitoring flag and routes come from the
        #: published registry snapshot, which is republished (new timestamp,
        #: SAME generation) on every discovery cycle — a state transition
        #: without a config change must invalidate the cache.
        self._public_overview_cache: tuple | None = None

    def set_requests_all(self, on: bool) -> None:
        """Toggle the shared sample between the default last-12 rows and the
        worker's retained window (bounded, M09)."""
        self._requests_all = bool(on)
        self._views_seq += 1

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
        samplers = list(self._samplers.values())
        self._samplers = {}
        for task in samplers:
            task.cancel()
        if samplers:
            await asyncio.gather(*samplers, return_exceptions=True)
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
        self._views_seq += 1

    async def _run(self) -> None:
        """Converge one self-pacing sampler task per monitored worker (M09).

        Each worker's sampler paces itself (sample, then wait one interval), so
        a slow or failed endpoint never stalls the healthy panels and one shared
        upstream poll per worker per second is kept regardless of viewer count.
        This loop wakes once per interval to start samplers for new workers and
        drop tasks for removed ones; it never blocks on a slow sample."""
        try:
            while not self._stop.is_set():
                try:
                    snapshot = self._registry.snapshot()
                    wanted = [info.name for info in snapshot.servers
                              if info.state in (ServerState.READY,
                                                ServerState.BUSY,
                                                ServerState.UNLOADED)
                              and self._monitored(info.name)]
                except Exception as exc:  # noqa: BLE001 - the loop never dies
                    log.warning("metrics sampler set failed: %r", exc)
                    wanted = []
                for name in wanted:
                    task = self._samplers.get(name)
                    if task is None or task.done():
                        self._samplers[name] = asyncio.create_task(
                            self._sample_loop(name),
                            name=f"gateway-metrics-{name}")
                for name in [n for n in self._samplers if n not in wanted]:
                    self._samplers.pop(name).cancel()
                try:
                    await asyncio.wait_for(self._stop.wait(),
                                      timeout=self._config.metrics_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            for task in self._samplers.values():
                task.cancel()

    async def _sample_loop(self, name: str) -> None:
        """Sample one worker on its own pace; a failed or slow sample only
        delays that worker's next sample, never the others (M09)."""
        while not self._stop.is_set():
            try:
                snapshot = self._registry.snapshot()
                info = next((i for i in snapshot.servers
                             if i.name == name), None)
                if info is None:
                    return               # removed: _run drops the task next cycle
                await self._sample(info)
            except Exception as exc:  # noqa: BLE001 - monitoring never kills the loop
                log.debug("metrics sampler for %s failed: %r", name, exc)
            try:
                await asyncio.wait_for(self._stop.wait(),
                                      timeout=self._config.metrics_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def poll_once(self) -> None:
        snapshot = self._registry.snapshot()
        servers = [info for info in snapshot.servers
                   if info.state in (ServerState.READY, ServerState.BUSY,
                                     ServerState.UNLOADED)
                   and self._monitored(info.name)]
        if not servers:
            return
        await asyncio.gather(*(self._sample(info) for info in servers),
                             return_exceptions=True)

    def _monitored(self, name: str) -> bool:
        """False when the server was removed since the snapshot, or every
        enabled model entry opts out of monitoring."""
        server = self._registry.server_config(name)
        if server is None:
            return False
        return server.monitored

    async def _sample(self, info) -> None:
        # Bind telemetry to the live config revision: the origin and key come
        # from the same ServerConfig as the admission decision, so a replaced
        # same-name backend never inherits the old endpoint's credentials, and
        # a removed server drops out immediately (P0.2).
        server = self._registry.server_config(info.name)
        if server is None:
            return
        generation = self._registry.generation()
        # M09: stamp this sample so a late response never replaces a newer one.
        seq = self._next_seq
        self._next_seq += 1
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        headers = {}
        if server.api_key:
            headers["Authorization"] = f"Bearer {server.api_key}"
        timeout = aiohttp.ClientTimeout(
            total=self._config.probe_timeout_seconds * METRICS_TIMEOUT_FACTOR)
        url = server.origin + ("/metrics?requests=all" if self._requests_all
                               else "/metrics")
        try:
            async with self._session.get(url, headers=headers, timeout=timeout,
                                         allow_redirects=False) as resp:
                if resp.status != 200:
                    return
                # Bounded read BEFORE JSON parsing (memory hardening,
                # security review 24 December 2026): a worker that answers
                # with something absurd is skipped, never buffered whole.
                # The raw bytes are never retained — only the allowlisted
                # fields normalized below reach a view.
                data = await _read_capped(resp.content,
                                          MAX_METRICS_RESPONSE_BYTES)
                if data is None:
                    log.debug("metrics of %s: response over %d bytes, skipped",
                              info.name, MAX_METRICS_RESPONSE_BYTES)
                    return
                payload = json.loads(data)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("metrics of %s failed: %r", info.name, exc)
            return
        if self._registry.generation() != generation:
            return                      # replaced mid-poll: yield to the next cycle
        if isinstance(payload, dict):
            self.apply(info.name, payload, time.time(), revision=generation,
                       seq=seq)

    # -- parsing ----------------------------------------------------------

    def apply(self, name: str, payload: dict, now: float,
              revision: int | None = None, seq: int | None = None) -> None:
        m = self._metrics.get(name)
        if m is None:
            m = ServerMetrics(name=name)
            self._metrics[name] = m
        if seq is not None and m._applied_seq is not None and seq < m._applied_seq:
            return          # M09: a late response from an older sample never
                            # replaces data a newer sample already delivered.

        engine = _object(payload.get("engine"))
        live = _object(payload.get("live"))
        requests = payload.get("requests")
        requests = requests if isinstance(requests, list) else []
        # Bounded ingest (memory hardening, security review 24 December 2026):
        # an absurd request list is cut at the cap before normalization, so
        # ingest work is bounded regardless of what the worker answers. The
        # native sends newest first and retains at most 500 rows, so in
        # practice the cap never drops a newer row.
        requests = requests[:MAX_INBOUND_REQUEST_ROWS]

        version = _text(engine.get("version"))
        restarted = version and m._last_engine_version and version != m._last_engine_version
        if restarted:
            m.restarts += 1
        identity = live.get("request_id")
        if type(identity) not in (str, int) or len(str(identity)) > 128:
            identity = None
        if restarted or any(old is not None and new is not None and old != new
                            for old, new in (
                                (m.engine.get("model"), _text(engine.get("model"))),
                                (m._live_id, identity),
                                (m.totals.get("since"), _num(_object(payload.get("totals")).get("since"))))):
            m._prev_prompt_read = None
            m._last_generated = None
            m._baseline = None
            m._baseline_wall = None
            m._window.clear()
        m._live_id = identity
        if version:
            m._last_engine_version = version
            m.engine_version = version

        state_raw = str(live.get("state") or "")
        generated = _int(live.get("generated"))

        # Explicit state labels (plan: idle, cached, warming up, stale). The
        # native engine reports live.state as reading | generating | unloaded |
        # idle (fixtures/ally/metrics_after.json; terminal/serve/web/app.js
        # renderMonitor). "reading" is a distinct prompt-prefill phase and must
        # NOT collapse to idle, or the dashboard's state indicator reads "idle"
        # while Strata's own Monitor shows "Reading" (owner report, 19 Dec).
        if state_raw == "unloaded":
            state = "unloaded"
        elif state_raw == "generating":
            state = "generating"
        elif state_raw in ("reading", "prefill"):
            state = "reading"
        else:
            state = "idle"

        # Fully cached prompt detection on the newest completed request.
        newest = None
        for record in requests:
            if isinstance(record, dict) and _num(record.get("time")) is not None:
                if newest is None or record["time"] > newest.get("time", 0):
                    newest = record
        if newest is not None and state == "idle":
            if _int(newest.get("prompt_read")) == 0 and (_int(newest.get("reused")) or 0) > 0:
                state = "cached"

        if m.last_updated and now - m.last_updated > STALE_FACTOR * self._config.metrics_interval_seconds:
            state = "stale" if state in ("idle", "reading", "generating") else state

        if (state not in ("reading", "generating")
                or (state == "reading" and m.state != "reading")
                or (generated is not None and m._last_generated is not None
                    and generated < m._last_generated)):
            m._prev_prompt_read = None
        m.state = state

        def _bounded(value):
            # Worker-controlled strings are capped at ingest (security review,
            # 24 December 2026); numbers and booleans pass through typed.
            return value[:TEXT_MAX] if isinstance(value, str) else value

        m.live = {k: _bounded(live[k]) for k in _LIVE_FIELDS if k in live}
        previous_updated = m.last_updated
        m.last_updated = now

        # Rolling five-second decode rate from counter deltas (P1.9): each
        # delta is matched to its ACTUAL elapsed interval. An entry carries
        # the wall time at which its baseline was captured (the start of the
        # interval that delta covers), so the rate is sum(deltas) / (now -
        # first_start) — never an off-by-one-interval span. Constant 10 t/s
        # reports 10.0 t/s from the first complete interval onward.
        if generated is not None and state == "generating":
            if m._baseline is None or (m._last_generated is not None
                                       and generated < m._last_generated):
                # First sample of a request, or a counter reset — the
                # generation boundary (R4, P1, 23 December 2026): baseline at
                # the current value so no delta is invented across the
                # boundary, AND the previous window is DISCARDED. Its deltas
                # belong to the finished generation; keeping them let the old
                # tokens bleed into the new generation's rate (the reviewer
                # reproduction: 0,100,200,0,10,20 reported stale 66.67, 52.5,
                # 44 after the reset instead of None, 10, 10).
                m._baseline = generated
                m._baseline_wall = now
                m._window.clear()
            if m._baseline is not None and m._baseline_wall is not None:
                delta = generated - m._baseline
                if delta > 0 and now > m._baseline_wall:
                    m._window.append((m._baseline_wall, delta))
                    m._baseline = generated
                    m._baseline_wall = now
            while m._window and now - m._window[0][0] > WINDOW_SECONDS:
                m._window.popleft()
            if m._window and now > m._window[0][0]:
                m.live_decode_tok_s = sum(d for _, d in m._window) / (now - m._window[0][0])
            else:
                m.live_decode_tok_s = None
        else:
            m._window.clear()
            m._baseline = None
            m._baseline_wall = None
            m.live_decode_tok_s = None
        m._last_generated = generated

        # Live prefill rate from prompt_read deltas when the server reports it.
        # Both working states count: while reading, prompt_read climbs and the
        # delta is the true instantaneous prefill rate; while generating the
        # counter is frozen and the delta is noise the dashboard filters out.
        prompt_read = _int(live.get("prompt_read"))
        if isinstance(prompt_read, int) and state in ("reading", "generating"):
            prev = m._prev_prompt_read
            span = now - previous_updated if previous_updated else 0.0
            if prev is None or prompt_read < prev or span <= 0:
                m.live_prefill_tok_s = None
            else:
                m.live_prefill_tok_s = float(prompt_read - prev) / span
        else:
            m.live_prefill_tok_s = None
        m._prev_prompt_read = prompt_read if state in ("reading", "generating") else None

        # Final per-request phase averages. The id set is bounded (a capped
        # id, cleared wholesale past REQUEST_IDS_CAP) so a worker cycling ids
        # can never grow it (memory hardening, 24 December 2026).
        if newest is not None:
            rid = str(newest.get("id"))[:REQUEST_ID_MAX]
            if rid not in m._request_ids:
                m._request_ids.add(rid)
                if len(m._request_ids) > REQUEST_IDS_CAP:
                    m._request_ids.clear()
                timing = _request_timing(newest)
                m.last_request = timing
                m.metrics_missing = (state == "generating"
                                     and timing.prompt_ms is None
                                     and timing.decode_ms is None)

        # Bounded history ring: the configured window, hard-capped so an
        # absurd history_seconds cannot grow the retained samples.
        maxlen = min(HISTORY_SAMPLES_CAP,
                     max(1, int(self._config.history_seconds
                                 / max(self._config.metrics_interval_seconds, 1e-6))))
        m.history.append(Sample(wall=now, state=state, generated=generated,
                                prompt_tokens=_int(live.get("prompt_tokens"))))
        while len(m.history) > maxlen:
            m.history.popleft()

        # --- P1.5: normalized native telemetry groups (allowlisted only) ----
        # Absent or wrong-typed fields stay None (an explicit unavailable
        # reading); zero is preserved. The raw worker payload never reaches the
        # browser, and request text, tool arguments and secrets stay out.
        m.engine = {
            "model": _text(engine.get("model")),
            "version": _text(engine.get("version")),
            "max_context": _int(engine.get("max_context")),
            "kv": _text(engine.get("kv")),
            "kv_resident": _int(engine.get("kv_resident")),
            "expert_slots": _int(engine.get("expert_slots")),
            "expert_cache_mib": _num(engine.get("expert_cache_mib")),
            "spec": _text(engine.get("spec")) if isinstance(engine.get("spec"), str) else _int(engine.get("spec")),
            "drafting": _text(engine.get("drafting")),
            "mtp_max": _num(engine.get("mtp_max")),
            "lookup": engine.get("lookup") if isinstance(engine.get("lookup"), bool) else None,
            "images": _bool(engine.get("images")),
            "gen": _int(engine.get("gen")),
            "cvec": _text(engine.get("cvec")) if isinstance(engine.get("cvec"), str) else _int(engine.get("cvec")),
        }
        hw = _object(payload.get("hardware"))
        m.hardware = {
            "gpu_util": _num(hw.get("gpu_util")),
            "gpu_temp": _num(hw.get("gpu_temp")),
            "gpu_power": _num(hw.get("gpu_power")),
            "gpu_power_limit": _num(hw.get("gpu_power_limit")),
            "gpu_mem_used": _int(hw.get("gpu_mem_used")),
            "gpu_mem_total": _int(hw.get("gpu_mem_total")),
            # R2: strictly validated — only the five approved integer fields
            # of the native bottleneck object pass; an arbitrary dict never
            # reaches a view unvalidated.
            "gpu_pcie_bottleneck": _pcie_bottleneck(hw.get("gpu_pcie_bottleneck")),
            "gpu_pcie_rx_mb": _num(hw.get("gpu_pcie_rx_mb")),
            "gpu_pcie_gen": _int(hw.get("gpu_pcie_gen")),
            "gpu_pcie_gen_max": _int(hw.get("gpu_pcie_gen_max")),
            "gpu_pcie_width": _int(hw.get("gpu_pcie_width")),
            "gpu_pcie_width_max": _int(hw.get("gpu_pcie_width_max")),
            "cpu": _num(hw.get("cpu")),
            "ram_used": _int(hw.get("ram_used")),
            "ram_total": _int(hw.get("ram_total")),
            "disk_read_mb": _num(hw.get("disk_read_mb")),
            "disk_write_mb": _num(hw.get("disk_write_mb")),
        }
        st = _object(payload.get("hardware_static"))
        m.hardware_static = {
            "gpu_name": _text(st.get("gpu_name")),
            "gpu_count": _int(st.get("gpu_count")),
            "gpu_note": _text(st.get("gpu_note")),
            "gpu_vram_total_mib": _int(st.get("gpu_vram_total_mib")),
            "cpu_name": _text(st.get("cpu_name")),
            "cores": _int(st.get("cores")),
            "threads": _int(st.get("threads")),
            "sockets": _int(st.get("sockets")),
            "numa_nodes": _int(st.get("numa_nodes")),
            "psutil": _bool(st.get("psutil")),
        }
        totals = _object(payload.get("totals"))
        m.totals = {
            "since": _num(totals.get("since")),
            "requests": _int(totals.get("requests")),
            "prompt_tokens": _int(totals.get("prompt_tokens")),
            "reused": _int(totals.get("reused")),
            "output_tokens": _int(totals.get("output_tokens")),
            "prompt_ms": _num(totals.get("prompt_ms")),
            "decode_ms": _num(totals.get("decode_ms")),
        }
        cache = _object(payload.get("conversation_cache"))
        m.conversation_cache = {
            "enabled": _bool(cache.get("enabled")),
            "budget_mib": _num(cache.get("budget_mib")),
            "slots": _int(cache.get("slots")),
            "parked": _int(cache.get("parked")),
            "bytes": _int(cache.get("bytes")),
            "evictions": _int(cache.get("evictions")),
            "parks": _int(cache.get("parks")),
            "restores": _int(cache.get("restores")),
            "last_event": _text(cache.get("last_event")),
            "last_tokens": _int(cache.get("last_tokens")),
            "last_at": _num(cache.get("last_at")),
            "requests": _int(cache.get("requests")),
            "requests_reused": _int(cache.get("requests_reused")),
            "reused_tokens": _int(cache.get("reused_tokens")),
            "prompt_tokens": _int(cache.get("prompt_tokens")),
            "last_reused": _num(cache.get("last_reused")),
            "last_prompt": _num(cache.get("last_prompt")),
        }
        # Recent requests: normalized, newest first, bounded. The default sample
        # carries the worker's last rows; with the shared requests-all flag the
        # expanded window is capped at REQUESTS_CAP. requests_kept reports what
        # the worker retains so the dashboard can offer "Show all (N)".
        normalized = [r for r in (_normalize_request(rec) for rec in requests)
                      if r is not None]
        normalized.sort(key=lambda r: (r["time"] is not None, r["time"] or 0),
                        reverse=True)
        cap = REQUESTS_CAP if self._requests_all else DEFAULT_REQUEST_ROWS
        m.requests = normalized[:cap]
        kept = _int(payload.get("requests_kept"))
        m.requests_kept = kept if kept is not None else len(normalized)
        # The worker's own bounded trend series feed the sparklines; an empty or
        # missing history yields empty series (no chart, never a synthetic one).
        m.series = _normalize_series(payload.get("history"))
        if revision is not None:
            m.revision = revision
        if seq is not None:
            m._applied_seq = seq
        # A new sample invalidates the cached views (version bump).
        self._views_seq += 1

    def metrics_of(self, name: str) -> ServerMetrics | None:
        return self._metrics.get(name)

    def all_metrics(self) -> dict[str, ServerMetrics]:
        return dict(self._metrics)

    # -- views --------------------------------------------------------------

    def admin_view(self) -> list[dict]:
        """Detailed rows for the private dashboard (versions, ids allowed).

        Version-cached (memory/performance, security review 24 December 2026):
        one build per sample / config / toggle change, shared read-only
        between every admin caller (``/admin/metrics``, ``/gateway/status``
        and the dashboard poll). The rows are NOT mutated by the view: a
        caller that relabels or extends one copies it first, so the cached
        structure stays consistent for every concurrent reader.
        """
        cached = self._admin_cache
        if cached is not None and cached[0] == self._views_seq:
            return cached[1]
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
                "revision": m.revision,
                "history": [{"wall": s.wall, "state": s.state, "generated": s.generated,
                             "prompt_tokens": s.prompt_tokens} for s in m.history],
                "engine": dict(m.engine),
                "hardware": dict(m.hardware),
                "hardware_static": dict(m.hardware_static),
                "totals": dict(m.totals),
                "conversation_cache": dict(m.conversation_cache),
                "requests": [dict(r) for r in m.requests],
                "requests_kept": m.requests_kept,
                "series": {k: list(v) for k, v in m.series.items()},
            })
        self._admin_cache = (self._views_seq, out)
        return out

    def public_view(self) -> list[dict]:
        """Sanitized rows for anonymous viewers: no ids, versions, prompts or
        addresses; coarse health and rates only. The opaque public label is
        the routing identity; the configured display name is published for
        presentation (owner directive, 19 December 2026), so the raw name is
        no longer strictly internal (plan Phase 5, P0.6 amended).

        Version-cached like :meth:`admin_view`; the registry generation is
        part of the cache identity because the rows carry the registry-
        supplied label and display name. Shared read-only (see above).
        """
        generation = (self._registry.generation()
                      if self._registry is not None else 0)
        cached = self._public_cache
        if (cached is not None and cached[0] == self._views_seq
                and cached[1] == generation):
            return cached[2]
        out = []
        for m in self._metrics.values():
            last = m.last_request
            # The registry supplies the opaque public label and the safe
            # display name; unit tests may build a collector without one,
            # and the raw name stays internal.
            label = (self._registry.public_server_label(m.name)
                     if self._registry is not None else m.name)
            display = (self._registry.safe_display_name(m.name)
                       if self._registry is not None else m.name)
            out.append({
                "name": display,
                "server": label,
                "health": m.state,
                "decode_tok_s": round(m.live_decode_tok_s, 1) if m.live_decode_tok_s is not None else None,
                "prefill_tok_s": round(m.live_prefill_tok_s, 1) if m.live_prefill_tok_s is not None else None,
                "first_token_latency_s": last.first_token_s if last else None,
                "updated": m.last_updated,
            })
        self._public_cache = (self._views_seq, generation, out)
        return out

    def public_overview(self) -> list[dict]:
        """The FULL sanitized per-server entries for the anonymous
        ``/public/overview`` snapshot (P1.7), version-cached.

        This is the payload the public dashboard polls every cycle; caching it
        here means one build per change instead of one rebuild per HTTP request.
        The allowlist is exactly the server-side public surface: registry
        labels/revision/admission state/monitoring/routes plus the sanitized
        monitoring groups — no keys, addresses, raw backend ids, internal
        versions, prompts, outputs, reasoning, tool content, client ids or raw
        request rows (see :func:`_public_engine`, :func:`public_live`,
        :func:`_public_request_row`).

        Cache identity is ``(views_seq, registry generation, snapshot
        published_at)`` so it invalidates on every metrics sample, config
        reload / server add-remove (generation + views_seq), AND every registry
        republished admission-state change (published_at — the generation alone
        does not move on a state transition without a config change). The rows
        are shared READ-ONLY between callers; the handler only serializes them.
        ``uptime_s`` and ``active_streams`` stay per-request in the caller.
        """
        snapshot = self._registry.snapshot() if self._registry is not None else None
        generation = self._registry.generation() if self._registry is not None else 0
        published_at = snapshot.published_at if snapshot is not None else 0.0
        cached = self._public_overview_cache
        if (cached is not None and cached[0] == self._views_seq
                and cached[1] == generation and cached[2] == published_at):
            return cached[3]
        out = []
        for info in (snapshot.servers if snapshot is not None else ()):
            m = self._metrics.get(info.name)
            entry = {
                # Safe display name: a configured name that carries
                # infrastructure itself is replaced with the opaque worker
                # label (owner directive, 20 December 2026).
                "name": (self._registry.safe_display_name(info.name)
                         if self._registry is not None else info.name),
                "server": (self._registry.public_server_label(info.name)
                           if self._registry is not None else info.name),
                # P1.5: the opaque worker-revision token — the public page
                # persists worker identity without the raw origin.
                "rev": (self._registry.public_server_revision(info.name)
                        if self._registry is not None else None),
                "health": info.state.value,
                "monitoring": info.monitoring,
                "models": [{"id": r.readable_id or r.public_id,
                            # Owner decision (21 December 2026): advertise the
                            # readable public ID by default; the opaque m_ token
                            # stays a valid routing key. P1.13 revision: the
                            # client display label with the worker appended.
                            "name": public_label(r),
                            "context": r.context,
                            "output": r.output_limit} for r in info.routes],
                "decode_tok_s": (round(m.live_decode_tok_s, 1)
                                 if m and m.live_decode_tok_s is not None else None),
                "prefill_tok_s": (round(m.live_prefill_tok_s, 1)
                                  if m and m.live_prefill_tok_s is not None else None),
            }
            if m is None:
                entry["metrics_missing"] = True
            else:
                # R2 (P0): every public group is an explicit allowlist with
                # declared types over the shared sample.
                entry.update({
                    "state": m.state,
                    "metrics_missing": m.metrics_missing,
                    "last_updated": m.last_updated,
                    "live_decode_tok_s": m.live_decode_tok_s,
                    "live_prefill_tok_s": m.live_prefill_tok_s,
                    "live": public_live(m.live),
                    "last_request": _public_request_row(m.last_request),
                    "engine": _public_engine(m.engine),
                    "hardware": dict(m.hardware),
                    "totals": dict(m.totals),
                    "conversation_cache": {
                        **m.conversation_cache,
                        "last_event": (m.conversation_cache.get("last_event")
                                       if m.conversation_cache.get("last_event") in
                                       ("park", "restore", "evict", "hit", "miss",
                                        "restored from disk", "parked", "restored",
                                        "evicted") else None)},
                    "restarts": m.restarts,
                    "series": {k: list(v)[-PUBLIC_SERIES_CAP:]
                               for k, v in m.series.items()},
                })
            out.append(entry)
        self._public_overview_cache = (self._views_seq, generation,
                                       published_at, out)
        return out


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
    # R2: finite numbers only — a NaN or infinity from the worker never
    # reaches a view (it becomes an explicit unavailable reading).
    prompt_ms = _num(record.get("prompt_ms"))
    decode_ms = _num(record.get("decode_ms"))
    first = _num(record.get("first_engine_token_s"))
    # Ingest caps (security review follow-up, 25 December 2026): the retained
    # last-request timing carries the SAME bounded id/finish strings as every
    # other ingest path — ``REQUEST_ID_MAX`` on the id and ``TEXT_MAX`` on the
    # finish reason — so a worker cannot retain or serve an oversized pair here
    # while ``_normalize_request`` caps the request rows.
    return RequestTiming(
        id=str(record.get("id") or "")[:REQUEST_ID_MAX],
        time=float(record.get("time") or 0.0),
        finish=_text(record.get("finish")),
        prompt_read=prompt_read,
        reused=reused,
        output_tokens=output,
        prompt_ms=prompt_ms,
        decode_ms=decode_ms,
        first_token_s=first,
        prefill_tok_s=_rate(prompt_read, (prompt_ms or 0) / 1000 if prompt_ms else None),
        decode_tok_s=_rate(output, (decode_ms or 0) / 1000 if decode_ms else None),
        drafts_offered=_int(record.get("drafts_offered")),
        drafts_accepted=_int(record.get("drafts_accepted")),
    )
