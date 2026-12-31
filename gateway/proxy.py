"""Request handler: authenticate, select one destination, forward, cancel.

Plan Phase 3 rules implemented here:
- Resolve the exact public ID, forward to ONE backend using its original model
  ID, translate only the model identity field. Messages, multimodal content,
  sampling settings, reasoning options, tools, tool choice, usage and unknown
  extensions pass through untouched. Client tools are never executed here.
- Transparent request forwarding (owner directive, 20 December): the client's
  applicable end-to-end headers (accept headers, X-Request-ID, Anthropic
  version/beta, OpenAI organization/project) and the raw query string pass
  through to the worker; the gateway substitutes its own hop — the worker's
  configured credential — and never forwards the client's Authorization,
  cookies, Host, forwarding or hop-by-hop headers (allowlist in
  ``_FORWARDED_REQUEST_HEADERS``).
- Transparent response forwarding (P1.12): upstream status codes, bodies,
  content types and Retry-After pass through unchanged on success AND failure;
  a stream request answered with JSON keeps JSON (never forced to SSE);
  non-JSON bodies are streamed raw. Strict native-schema validation lives in
  the acceptance/parity layer, not in the runtime path.
- Byte-level streaming passthrough: UTF-8 split across reads, multiline
  events, partial tool arguments, interleaved tool calls, usage-only events,
  finish reasons and the single terminal marker all survive; events are
  written as they arrive. Comment keep-alives pass through.
- Separate connect, first-token and idle timeouts. Cancellation propagates:
  a client disconnect closes the upstream connection (the backend stops the
  generation) and the request is never replayed after dispatch. After
  streaming has begun, an upstream failure ends the stream with an SSE
  comment instead of a false success marker.
- Structured errors: 400 missing model, 401 auth failure, 404 unknown model,
  409 stale identity, 429 saturation, 502 malformed backend response,
  503 unavailable server or unverified worker identity, 504 timeout before headers. Backend errors keep
  their status and safe details.

P1.17/P1.18 native serving parity — the gateway serves every confirmed
model operation with an explicit handler, preserving each dialect's own
payloads, errors, streaming and cancellation (verified against
``terminal/serve/server.py``):

- ``POST /v1/chat/completions``  OpenAI Chat Completions (existing).
- ``POST /v1/responses``         OpenAI Responses API (stateless on the
  worker; events ``response.created`` ... ``response.completed``).
- ``POST /v1/messages``          Anthropic Messages (events ``message_start``
  ... ``message_stop``); the native ``/v1/v1/messages`` alias routes here.
- ``POST /v1/messages/count_tokens``  Anthropic token counting; the native
  never checks the model name and never streams — the count reflects
  whatever model is loaded, so the P0.5 identity guard does not apply.
- ``GET  /v1/models/{id}``       the catalog entry (public ID or alias): the
  worker's own native model object with the gateway's opaque ``id`` override,
  display ``name`` and verified capabilities; unknown capabilities are null.
- ``POST /v1/images/generations`` conditional image generation: the worker
  ignores the requested model and runs its own image model, so the gateway
  requires the model field only to pick the worker (never an arbitrary one)
  and serves only when the named worker reports image output. File URLs come
  back rewritten to the gateway's external origin.
- ``GET  /v1/images/files/{name}`` file retrieval; the 32-hex name is the
  access (native parity: no credential). Each generation the gateway proxies
  is given a unique opaque handle bound to the producing worker's opaque
  revision and file name (P1.18), so two workers answering the same file name
  never collide; a handle expires with the worker's own pruning window.

Never proxied (DESIGN): worker lifecycle controls, filesystems and settings
(``/props``, ``/slots``, ``/settings``, ``/config``, ``/load``, ``/unload``,
``/completion``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from .config import GatewayConfig
from .ingress import client_identity, request_is_secure
from .redact import mask_infrastructure, mask_infrastructure_obj
from .registry import (Registry, Route, ServerUnavailable, StaleIdentity,
                       UnknownModel, WORKER_IDENTITY_OK, WORKER_IDENTITY_STALE,
                       public_label)

log = logging.getLogger("gateway.proxy")

#: Hard bound on client request bodies (multimodal payloads can be large).
MAX_REQUEST_BYTES = 64 * 1024 * 1024

#: Bound on one buffered SSE event during incremental error sanitization.
#: The full inference stream is never buffered — only the single event being
#: framed; an event larger than this bound is streamed as-is rather than held
#: indefinitely (pathological payloads only; real error events are small).
MAX_SSE_EVENT_BYTES = 1024 * 1024

# Separate timeouts (plan): connection, first token, idle between chunks.
CONNECT_TIMEOUT_S = 10.0
FIRST_TOKEN_TIMEOUT_S = 1800.0   # long prompts can prefill for minutes
IDLE_TIMEOUT_S = 300.0

#: Shared connection pool bounds.
POOL_LIMIT = 128
POOL_LIMIT_PER_HOST = 32

INTERRUPT_COMMENT = b": gateway: stream interrupted before the terminal marker\n\n"

#: How often the streaming loop checks for a client disconnect while blocked
#: on the upstream read. Cheap: one timer wake-up per stream per second.
DISCONNECT_POLL_S = 0.5

# ------------------------------------------------------------------------------------------------
# P1.18 dialects: the native model-serving routes the gateway serves. Each
# dialect keeps the worker's own wire behavior (verified against
# terminal/serve/server.py and the fixtures):
#
# - Identity guard (P0.5): chat, messages and responses prove the worker's
#   loaded model before any token — the native check_model covers exactly
#   these three. Token counting never checks the model (the native counts
#   with whatever is loaded), and images run the worker's own image model —
#   neither gets the guard.
# - Terminal markers: chat ends with ``data: [DONE]``; messages end with
#   ``event: message_stop`` (or a mid-stream ``event: error``); responses
#   end with ``event: response.completed``, ``.incomplete`` or ``.failed``.
#   A healthy stream of any dialect ends without the interrupt comment.
# - Reported identity per stream: chat chunks carry ``model`` at the top
#   level; the messages ``message_start`` event nests it under ``message``;
#   the responses ``response.created`` event nests it under ``response``.
# - Plain (non-streaming) answers: chat ``choices``, responses ``output``,
#   messages ``content``, token counting ``input_tokens``.
# ------------------------------------------------------------------------------------------------

#: Backend path per dialect (the native route dispatch).
_BACKEND_PATH = {
    "chat": "/v1/chat/completions",
    "responses": "/v1/responses",
    "messages": "/v1/messages",
    "count_tokens": "/v1/messages/count_tokens",
}

#: Terminal SSE event prefixes per dialect (P1.18). Chat uses the single
#: ``data: [DONE]`` marker (:func:`_is_done_event`); these prefixes end the
#: stream exactly as the native does — messages after ``message_stop`` or a
#: mid-stream ``error`` event, responses after their final event.
_TERMINAL_EVENTS = {
    "messages": (b"event: message_stop", b"event: error"),
    "responses": (b"event: response.completed", b"event: response.incomplete",
                  b"event: response.failed"),
}

#: What a plain backend answer carries in this dialect's native schema. The
#: RUNTIME path no longer enforces it (owner directive, 20 December: strict
#: protocol validation belongs to the acceptance and regression layers — a
#: valid JSON object the gateway does not recognise is still an answer);
#: the acceptance harness and the regression tests use it to prove the
#: gateway transforms nothing and that real native answers keep their shape.
_PLAIN_VALID = {
    "chat": lambda parsed: "choices" in parsed,
    "responses": lambda parsed: "output" in parsed,
    "messages": lambda parsed: "content" in parsed,
    "count_tokens": lambda parsed: "input_tokens" in parsed,
}
#: The 502 message for a body that is not even a JSON object — the one shape
#: check the runtime keeps, because a non-object answer cannot carry the
#: dialect's identity field (P0.5) and means the backend is not answering
#: its native route at all.
_PLAIN_INVALID_MSG = {
    "chat": "backend response is not a chat completion",
    "responses": "backend response is not a response object",
    "messages": "backend response is not a message",
    "count_tokens": "backend response is not a token count",
}

#: The native image-file name (serve/images.py FILE_NAME): 32 hex digits and
#: ``.png``. The name is the access — the native file route needs no
#: credential, and the gateway serves it the same way. The gateway's own
#: retrieval handles share this shape (``secrets.token_hex(16) + ".png"``).
IMAGE_FILE_NAME = re.compile(r"^[0-9a-f]{32}\.png$")

#: Bounded handle -> artifact map behind ``GET /v1/images/files/{name}``
#: (P1.18). The gateway knows only the images it proxied; a restart forgets
#: them, like the worker's own pruning forgets. Oldest entries evict first.
IMAGE_FILE_MAP_CAP = 256

#: How long a retrieval handle stays valid (P1.18). Mirrors the worker's own
#: image-retention window (the ``Cache-Control: max-age=86400`` the file route
#: carries); past it the handle is gone even if the worker still has the bytes.
IMAGE_FILE_TTL_S = 24 * 3600.0


@dataclass(frozen=True)
class _ImageArtifact:
    """One proxied image file, as recorded for retrieval (P1.18).

    The opaque handle keys this record, never the worker's file name, so two
    workers answering the same name never collide. ``rev`` binds the handle to
    the producing worker's opaque revision token (owner directive 20 December:
    the gateway is a transparent proxy carrying only lightweight routing
    metadata — no image content): a same-name replacement under a different
    origin or credentials yields a different revision, so the old handle does
    not silently serve through the replacement. ``name`` is the worker's own
    file path, used to re-fetch the CURRENT upstream bytes — if the worker
    replaced or deleted the file at that path, the gateway reflects the
    current upstream behavior (404 or the replacement content), exactly like
    a direct client. The gateway never stores image content.
    """

    server: str            # producing server name
    name: str              # the worker's own file path (32-hex .png)
    rev: str | None        # opaque worker revision at record time
    recorded_at: float     # time.monotonic() at record, for the TTL window


def _is_terminal_line(line: bytes, dialect: str) -> bool:
    """True at the dialect's terminal event (P1.18). Chat: the single
    ``data: [DONE]`` marker. Messages: ``message_stop`` or a mid-stream
    ``error`` event. Responses: ``response.completed``/``.incomplete``/
    ``.failed``. Line framing survives arbitrary chunk boundaries."""
    stripped = line.rstrip(b"\r")
    prefixes = _TERMINAL_EVENTS.get(dialect)
    if prefixes is None:
        return _is_done_event(stripped)
    return any(stripped.startswith(prefix) for prefix in prefixes)


def _identity_from_event(parsed: dict, dialect: str):
    """P0.5: the model identity the stream's first event reports. Chat chunks
    carry ``model`` at the top level; the messages ``message_start`` event
    nests it under ``message``; the responses ``response.created`` event
    nests it under ``response``. None when absent or unparseable."""
    if dialect == "messages":
        msg = parsed.get("message")
        return msg.get("model") if isinstance(msg, dict) else None
    if dialect == "responses":
        resp = parsed.get("response")
        return resp.get("model") if isinstance(resp, dict) else None
    return parsed.get("model")


def catalog_entry(route: Route) -> dict:
    """One ``/v1/models`` entry (P1.13 revision): the worker's OWN native
    Strata model object — sanitized server-side at discovery — with only the
    overrides the gateway requires.

    Native Strata is the source of truth for model metadata: every property,
    nested object, array, value and data type passes through untouched. The
    gateway overrides exactly what it must and adds the existing extensions:

    - ``id`` — the stable public ID. Owner decision (21 December 2026):
      the readable ID ``{model}-{server}-{computed-id}``
      (:attr:`Route.readable_id`) is advertised by default; the opaque
      ``m_`` token remains a valid routing key (both resolve to this same
      route) and the native model id stays server-side for upstream routing.
    - ``name`` / ``display_name`` — the client display label
      (:func:`registry.public_label`): the explicitly approved config label,
      then the native ``name``, then the safe native id, then the opaque ID,
      with the approved worker display name appended — ``"label (worker)"``
      — so every model-worker combination is distinct. When the native
      reports no ``name`` and its id is its only model name, the safe
      human-readable id value is retained in ``name`` before ``id`` is
      overridden; an infrastructure-bearing id is never published as a
      name.
    - ``capabilities`` — the verified capability block (P1.17/P2.7), unchanged
      shape; unknown stays null, never guessed. ``reasoning_effort`` carries
      the model family's effort evidence from the worker's own ``/props`` and
      shared settings (P2.7 follow-up): ``{"supported": [levels] | null,
      "selected": level | null}`` or null when the worker reports no template
      evidence for this model. Support (``reasoning``) stays true even when
      the selected level is ``off`` — support and active effort are distinct.
    - OpenRouter vocabulary aliases (P2.7 follow-up) so clients that read
      OpenRouter-style listings — e.g. OpenCode's gateway discovery with
      ``"format": "openrouter"`` — pick up the same verified evidence
      instead of their own defaults: ``supported_parameters`` (``tools`` /
      ``reasoning`` when verified true), ``reasoning.supported_efforts`` (the
      template's own effort vocabulary), and the native output limit under
      both ``max_output_tokens`` and OpenRouter's ``top_provider`` shape
      (``top_provider.max_completion_tokens``), when the native entry does
      not already carry it. Only evidenced values appear: unknown stays
      absent, never guessed.

    A route without a native object (defensive fallback — a synthetic route
    is never published as a catalog entry) keeps the reconstructed limits
    shape."""
    entry = dict(route.native) if route.native is not None else {}
    # Owner decision (21 December 2026): advertise the readable public ID by
    # default; the opaque m_ token stays a valid routing key for existing
    # clients (registry.admit resolves both to this same route).
    entry["id"] = route.readable_id or route.public_id
    label = public_label(route)
    entry["name"] = label
    entry["display_name"] = label
    if route.native is None:
        if route.context is not None:
            entry["max_model_len"] = route.context
            entry["context_length"] = route.context
            entry["max_context_length"] = route.context
            entry["limit"] = {"context": route.context}
            entry["meta"] = {"n_ctx": route.context}
        if route.output_limit is not None:
            entry.setdefault("limit", {})["output"] = route.output_limit
    caps = route.capabilities or {}
    entry["capabilities"] = {
        "input_modalities": caps.get("input_modalities"),
        "output_modalities": caps.get("output_modalities"),
        "vision": caps.get("vision"),
        "image_generation": caps.get("image_generation"),
        "tool_calling": caps.get("tool_calling"),
        "reasoning": caps.get("reasoning"),
        "reasoning_effort": route.effort,
    }
    # OpenRouter vocabulary aliases: only evidenced values appear, so an
    # unknown capability stays absent here exactly as it stays null above.
    parameters = []
    if caps.get("tool_calling") is True:
        parameters.append("tools")
    if caps.get("reasoning") is True:
        parameters.append("reasoning")
    if parameters:
        entry["supported_parameters"] = parameters
    supported = (route.effort or {}).get("supported")
    if supported:
        entry["reasoning"] = {"supported_efforts": list(supported)}
    if route.output_limit is not None:
        entry.setdefault("max_output_tokens", route.output_limit)
        # OpenRouter's own listing shape carries the completion limit under
        # ``top_provider`` — the field OpenCode's openrouter-format discovery
        # reads; without it the client's default output limit wins instead.
        top = entry.get("top_provider")
        if not isinstance(top, dict):
            top = {}
            entry["top_provider"] = top
        top.setdefault("max_completion_tokens", route.output_limit)
    return entry


#: A conservative authority token for the image-file URL echo (security
#: review, 24 December 2026): host labels of letters, digits, hyphens,
#: underscores and dots, optional bracketed IPv6, optional port. A malformed
#: or hostile Host is refused rather than echoed verbatim into the generated
#: URL; legitimate LAN, tailnet, machine-name and reverse-proxy hosts pass.
_HOST_TOKEN_RE = re.compile(
    r"^(?:[a-z0-9_-](?:[a-z0-9_.-]*[a-z0-9_.-])?"
    r"|\[[0-9a-f:.]+])"
    r"(?::[0-9]{1,5})?$", re.IGNORECASE)


def _safe_host(value: str) -> str:
    """Validate a Host header (or netloc) for URL echo.

    Returns the normalized ``host[:port]`` (case-folded) when it is a
    legitimate authority, and an empty string when it is malformed: no
    value, stray characters, userinfo, an out-of-range or empty port. The
    port bound (1-65535) is checked separately because a five-digit port can
    still be invalid."""
    text = (value or "").strip()
    if not text or not _HOST_TOKEN_RE.match(text):
        return ""
    if ":" in text:
        # A bracketed IPv6 literal carries its port after the closing
        # bracket; everything after that is the port.
        probe = text[text.index("]") + 1:] if "]" in text else text
        port = probe.rpartition(":")[2]
        if not port.isdigit() or int(port) > 65535:
            return ""
    return text.casefold()


def _external_origin(request: web.Request) -> str:
    """The origin clients should use to reach the gateway back (P1.18 image
    file URLs). The scheme is HTTPS only when the request is secure through a
    trusted ingress (P0.4/P1.7: a direct peer's self-asserted
    ``X-Forwarded-Proto`` does not count — gateway.ingress); the host is the
    one the client addressed the gateway with — the same echo the native
    worker makes from the request Host.

    Security review (24 December 2026): the host is VALIDATED before it is
    echoed (:func:`_safe_host`) — a malformed Host cannot inject structure
    into the generated URL. When the Host header fails validation the echo
    falls back to the netloc aiohttp itself derived; when both fail the
    authority stays empty rather than carrying the malformed value."""
    scheme = "https" if request_is_secure(request) else "http"
    host = _safe_host(request.headers.get("Host") or "")
    if not host:
        host = _safe_host(request.url.netloc or "")
    return f"{scheme}://{host}"


#: Client request headers forwarded to the worker (transparent request
#: forwarding). An allowlist of end-to-end headers relevant to native API
#: compatibility and client correlation; everything else — the gateway's own
#: Authorization, session cookies, admin credentials, the client Host,
#: forwarding headers from untrusted clients, proxy credentials and every
#: hop-by-hop header — is replaced by the gateway's own hop. An allowlist
#: cannot leak a header nobody thought to exclude.
_FORWARDED_REQUEST_HEADERS = (
    "Accept",
    "Accept-Charset",
    "Accept-Language",
    "X-Request-ID",
    "Anthropic-Version",
    "Anthropic-Beta",
    "OpenAI-Organization",
    "OpenAI-Project",
)


def _upstream_headers(request: web.Request, server) -> dict:
    """Build the headers for the upstream hop from the client's request.

    The client's applicable end-to-end headers pass through (correlation IDs,
    content negotiation, native API compatibility headers); the gateway
    substitutes its OWN authentication — the worker's configured credential —
    and never forwards the client's Authorization, x-api-key, cookies, Host,
    forwarding or hop-by-hop headers. The body is always the gateway's
    re-serialized JSON, so Content-Type is fixed."""
    headers = {}
    for name in _FORWARDED_REQUEST_HEADERS:
        value = request.headers.get(name)
        if value is not None:
            headers[name] = value
    headers["Content-Type"] = "application/json"
    if server.api_key:
        headers["Authorization"] = f"Bearer {server.api_key}"
    return headers


class GatewayError(web.HTTPException):
    """Structured gateway error with an OpenAI-style body.

    aiohttp 3.14's HTTPException takes no ``status`` argument: the status is
    read from ``status_code``, so set it before the super call. The JSON
    payload lives in :meth:`error_body` — a method named ``body`` collides
    with ``Response.body``, an instance attribute (bytes) set from ``text``.
    """

    def __init__(self, status: int, code: str, message: str, *, retry_after: float | None = None):
        self.status_code = status
        super().__init__(reason=code, text=message)
        self.code = code
        self.message = message
        self.retry_after = retry_after

    def error_body(self) -> dict:
        return {"error": {"message": self.message, "type": "gateway_error",
                          "code": self.code}}


def error_response(exc: GatewayError) -> web.Response:
    headers = {}
    if exc.retry_after is not None:
        headers["Retry-After"] = str(int(exc.retry_after))
    return web.json_response(exc.error_body(), status=exc.status, headers=headers)


def new_session() -> aiohttp.ClientSession:
    connector = aiohttp.TCPConnector(limit=POOL_LIMIT, limit_per_host=POOL_LIMIT_PER_HOST)
    return aiohttp.ClientSession(connector=connector)


def _client_gone(request: web.Request) -> bool:
    """True once the client's connection is gone.

    aiohttp drops ``Request.transport`` to ``None`` on ``connection_lost``
    (verified on Windows proactor transports), so ``None`` means disconnected;
    a live transport that is closing means the disconnect is in progress.
    """
    transport = getattr(request, "transport", None)
    if transport is None:
        return True
    return transport.is_closing()


class Proxy:
    def __init__(self, config: GatewayConfig, registry: Registry,
                 session: aiohttp.ClientSession):
        self._config = config
        self._registry = registry
        self._session = session
        # Stream counts keyed by (client identity, PINNED server name): the
        # cap applies per client PER resolved backend server (owner decision,
        # 25 December 2026). All models on one server share that server's
        # bucket; the same model on a different server has an independent
        # bucket. In-flight streams release with the name they were admitted
        # with — never re-resolved after a reload or removal.
        self._streams: dict[tuple[str, str], int] = {}
        #: owner key each in-flight stream was admitted with, so a rotation can
        #: revoke exactly the privileged streams that used the old key (P1.3).
        self._stream_keys: dict[asyncio.Task, str] = {}
        self._revoking: set = set()
        #: P1.18: opaque retrieval handle -> artifact, recorded when the
        #: gateway proxies a generation (bounded, oldest evicted first). The
        #: gateway serves GET /v1/images/files/{handle} only for images it
        #: served; the handle never collides because it is unique per record.
        self._image_files: dict[str, _ImageArtifact] = {}
        self.started_at = time.time()

    # -- helpers ----------------------------------------------------------

    def client_ip(self, request: web.Request) -> str:
        # ONE identity rule shared with the public rate limiter
        # (gateway.ingress.client_identity, security review 24 December
        # 2026): a trusted local ingress (loopback peer — a TLS-terminating
        # proxy or a same-machine reverse proxy) distinguishes visitors by
        # its first X-Forwarded-For entry, so stream slots are per real
        # visitor behind an ingress, counted PER resolved backend server. A
        # direct remote client keeps its socket peer: a self-asserted
        # forwarding chain never moves its bucket.
        return client_identity(request.remote or "",
                               request.headers.get("X-Forwarded-For"))

    def _acquire_stream_slot(self, ip: str, server_name: str) -> None:
        """Admit one stream against the client's PER-SERVER bucket.

        ``server_name`` is the pinned server's config name (``ServerConfig.name``
        — identical to ``route.server``), resolved at admission under the
        registry lock. The cap is ONE global scalar
        (``max_streams_per_client_per_server``, legacy alias
        ``max_streams_per_ip``) read per admission, so a hot reload applies to
        the next request while in-flight streams keep their admitted slot.
        Inference concurrency is owned by Strata Serve; a zero limit disables
        only this duplicate per-client/per-server rejection — counts are still
        tracked for the dashboard and active-stream telemetry.
        """
        key = (ip, server_name)
        count = self._streams.get(key, 0)
        limit = self._config.max_streams_per_client_per_server
        if limit > 0 and count >= limit:
            raise GatewayError(429, "saturation",
                              f"too many streams from this client (limit {limit})",
                              retry_after=1)
        self._streams[key] = count + 1

    def _release_stream_slot(self, ip: str, server_name: str) -> None:
        """Release one stream. ``server_name`` MUST be the name the stream was
        admitted with (the pinned server), never a re-resolved one: a reload
        that renames or removes the server mid-stream must not move the release
        into another bucket."""
        key = (ip, server_name)
        count = self._streams.get(key, 0)
        if count <= 1:
            self._streams.pop(key, None)
        else:
            self._streams[key] = count - 1

    def active_streams(self) -> int:
        return sum(self._streams.values())

    def apply_config(self, config: GatewayConfig) -> None:
        """Hot reload: swap the config reference (stream limits apply to the
        next request; in-flight streams keep the config they were admitted
        with, so removals drain gracefully instead of interrupting).

        Key rotation (P1.3): when the owner key changes, every privileged
        stream admitted with the old key is revoked immediately; unrelated
        reloads leave streams untouched. Sessions bound to the old key are
        rejected by the auth middleware on their next request.
        """
        old_key = self._config.api_key
        self._config = config
        if config.api_key != old_key:
            for task, key in list(self._stream_keys.items()):
                if key != config.api_key:
                    self._revoking.add(task)
                    task.cancel()

    async def _dispatch(self, request: web.Request, server, payload: dict,
                        headers: dict, timeout: aiohttp.ClientTimeout,
                        path: str = "/v1/chat/completions", query: str = ""):
        """Send the upstream request ONCE, racing a client disconnect.

        Before backend headers arrive the handler is not streaming yet, so
        the read loop below cannot see the client leave. We watch the server
        transport on the DISCONNECT_POLL_S cadence (one timer wake-up per
        second per in-flight request) and cancel the upstream request when
        the client disconnects: that closes the backend connection and stops
        the generation. With ``handler_cancellation`` enabled on the runner,
        aiohttp cancels the handler task directly and this race is a
        no-op fallback; either way the request is never replayed.

        ``path`` is the backend route (P1.18: every dialect dispatches to its
        native route on the ONE selected worker). ``query`` is the client's
        raw query string — forwarded verbatim so repeated parameters and
        unknown extensions survive (transparent request forwarding). The
        client's Host header is not forwarded: the native worker validates
        Host against its allowed names unless it holds an API key, and the
        gateway dials by the configured origin — which is always a name the
        worker answers to.
        """
        url = server.origin + path
        if query:
            url += "?" + query
        post_task = asyncio.ensure_future(
            self._session.post(url, json=payload, headers=headers, timeout=timeout,
                               allow_redirects=False))
        try:
            while not post_task.done():
                if _client_gone(request):
                    post_task.cancel()
                    try:
                        await post_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    raise GatewayError(499, "client_disconnect",
                                       "client disconnected before the backend answered")
                await asyncio.wait({post_task}, timeout=DISCONNECT_POLL_S)
            return post_task.result()
        except BaseException:
            if not post_task.done():
                post_task.cancel()
                try:
                    await post_task
                except (asyncio.CancelledError, Exception):
                    pass
            raise

    # -- routes -----------------------------------------------------------

    async def health(self, request: web.Request) -> web.Response:
        """Gateway process liveness without server details (plan Phase 3).

        The pid lets the CLI report the running instance (duplicate-startup
        notice and ``--status``) from verified runtime data only.
        """
        return web.json_response({
            "status": "ok",
            "service": "strata-gateway",
            "pid": os.getpid(),
            "uptime_s": round(time.time() - self.started_at, 1),
        })

    async def models(self, request: web.Request) -> web.Response:
        """OpenAI-style list from the current registry, no network wait.

        P1.13 revision: each entry is the worker's OWN native Strata model
        object (sanitized at discovery) with only the gateway-required
        overrides — the stable opaque ``id`` and the display ``name`` — plus
        the verified capabilities block (P1.17/P2.7). Native Strata is the
        source of truth for model metadata; nothing is reconstructed or
        fabricated. Refreshed with every discovery cycle, so reloads, model
        switches and worker restarts republish it automatically.
        """
        snapshot = self._registry.snapshot()
        # Keep the last-known catalog stable while a worker is unloaded or
        # temporarily unreachable. Admission still rejects an unavailable
        # worker with 503, but clients do not lose their selected model and
        # turn a real backend failure into a gateway-side 404.
        routes = {
            route.public_id: route
            for info in snapshot.servers
            for route in info.routes
        }
        data = [catalog_entry(route) for route in routes.values()]
        return web.json_response({"object": "list", "data": data})

    async def model_detail(self, request: web.Request) -> web.Response:
        """GET /v1/models/{id} — one catalog entry (P1.17/P1.18).

        The same native-object entry ``/v1/models`` serves, resolved by public
        ID or config alias; anything else is a 404 in the native's shape. No
        network wait: the catalog is the registry snapshot.
        """
        wanted = request.match_info["model_id"]
        route = self._registry.catalog_route(wanted)
        if route is None:
            return web.json_response(
                {"error": {"message": f"The model '{wanted}' does not exist",
                           "type": "invalid_request_error", "param": "model",
                           "code": "model_not_found"}},
                status=404)
        return web.json_response(catalog_entry(route))

    async def chat_completions(self, request: web.Request) -> web.Response:
        """POST /v1/chat/completions — the OpenAI Chat Completions dialect."""
        return await self._serve(request, "chat")

    async def responses(self, request: web.Request) -> web.Response:
        """POST /v1/responses — the OpenAI Responses API dialect. Stateless on
        the worker (the native keeps no responses): the whole conversation is
        sent every time, and the worker's own event order and terminal events
        pass through byte for byte."""
        return await self._serve(request, "responses")

    async def messages(self, request: web.Request) -> web.Response:
        """POST /v1/messages — the Anthropic Messages dialect. The native
        ``/v1/v1/messages`` alias (an Anthropic client given ``.../v1`` as its
        base) routes here too."""
        return await self._serve(request, "messages")

    async def count_tokens(self, request: web.Request) -> web.Response:
        """POST /v1/messages/count_tokens — Anthropic token counting. The
        native never checks the model name here and never streams: the count
        reflects whatever model is loaded, so the P0.5 identity guard does
        not apply (the model field still picks the worker). The native
        ``/v1/v1/messages/count_tokens`` alias routes here too."""
        return await self._serve(request, "count_tokens")

    async def _serve(self, request: web.Request, dialect: str) -> web.Response:
        """The shared serving flow for every generation dialect (P1.18):
        read a bounded JSON body, resolve ONE worker from the public ID (or
        alias), prove identity for guarded workers (P0.5), translate only the
        model identity field, then forward with the dialect's own behavior.

        The model guard applies to chat, messages and responses — the three
        routes the native ``check_model`` covers. Token counting never checks
        the model (the native counts with whatever is loaded), so it
        dispatches without the guard.
        """
        ip = self.client_ip(request)
        try:
            body = await self._read_bounded_body(request)
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise GatewayError(400, "malformed_request", "request body is not valid JSON")
            if not isinstance(payload, dict):
                raise GatewayError(400, "malformed_request", "request body must be a JSON object")

            model = payload.get("model")
            if not isinstance(model, str) or not model.strip():
                raise GatewayError(400, "missing_model",
                                   "the request must name a model (the public ID from /v1/models)")
            model = model.strip()

            guard = dialect != "count_tokens"
            try:
                route, server = await self._registry.admit(model, model_guard=guard)
            except UnknownModel:
                raise GatewayError(404, "unknown_model", f"unknown model {model!r}")
            except ServerUnavailable as exc:
                raise GatewayError(503, "server_unavailable",
                                   f"{exc.route.public_id} is {exc.state.value}")
            except StaleIdentity as exc:
                raise GatewayError(409, "stale_identity", f"{exc}; discovery refreshed")

            # The route and its server entry were resolved under one registry
            # lock hold: dispatching with exactly these credentials keeps
            # routes, origins and credentials bound to one config revision.
            if server is None:
                raise GatewayError(503, "server_unavailable",
                                   f"server "
                                   f"{self._registry.safe_display_name(route.server)!r} "
                                   f"vanished")

            # P0.5: for an expected_model server, prove the worker's CURRENTLY
            # loaded model before any token is generated. The registry lock
            # cannot serialize a worker load (and Strata may ignore the
            # requested model name), so the cached route match alone is not
            # enough: ask the worker under its model-change lock and refuse on
            # mismatch (409) or an unproven identity (503). The check runs
            # outside the registry lock; a failure triggers a discovery
            # refresh inside the registry.
            if guard and server.expected_model:
                outcome, loaded = await self._registry.verify_worker_model(
                    server, server.expected_model)
                if outcome == WORKER_IDENTITY_STALE:
                    raise GatewayError(
                        409, "stale_identity",
                        f"{route.public_id}: worker is serving {loaded!r}, "
                        f"expected {server.expected_model!r}; discovery refreshed")
                if outcome != WORKER_IDENTITY_OK:
                    raise GatewayError(
                        503, "identity_unverified",
                        f"{route.public_id}: worker identity could not be verified")

            # Translate only the model identity field. Everything else passes
            # through untouched: applicable client headers and query
            # parameters ride along (transparent request forwarding), and the
            # worker's OWN configured credential authenticates the hop — the
            # client's Authorization, cookies and Host never do.
            payload["model"] = route.model_id
            headers = _upstream_headers(request, server)
            query = request.query_string

            self._acquire_stream_slot(ip, server.name)
            task = asyncio.current_task()
            self._stream_keys[task] = self._config.api_key
            try:
                if payload.get("stream") and dialect != "count_tokens":
                    return await self._forward_stream(request, server, payload,
                                                      headers, dialect, query)
                return await self._forward_plain(request, server, payload,
                                                 headers, dialect, query)
            finally:
                self._stream_keys.pop(task, None)
                self._release_stream_slot(ip, server.name)
        except GatewayError as exc:
            return error_response(exc)
        except (ConnectionResetError, OSError) as exc:
            log.warning("connection error for %s: %r", request.remote, exc)
            return error_response(GatewayError(503, "server_unavailable",
                                               "connection to the client or backend broke"))

    async def _read_bounded_body(self, request: web.Request) -> bytes:
        chunks = []
        total = 0
        async for chunk in request.content.iter_chunked(64 * 1024):
            total += len(chunk)
            if total > MAX_REQUEST_BYTES:
                raise GatewayError(413, "body_too_large",
                                   f"request body exceeds {MAX_REQUEST_BYTES} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _verify_reported_identity(self, server, reported) -> None:
        """P0.5: fail closed on the identity the generation itself reports.

        Strata may ignore the requested model name, so the pre-dispatch probe
        can be stale by the time generation starts: the worker can swap under
        its model-change lock between the probe and the completion. The
        completion's own ``model`` field is the worker's authoritative answer
        at generation time, so a guarded server is admitted only when it
        matches ``expected_model``; anything else fails closed (409 stale on
        a mismatch, 503 unverified when no identity is reported) and triggers
        a discovery refresh. The worker gate stays open — an engine change
        would be needed to bind identity to generation atomically.
        """
        if not isinstance(reported, str) or not reported.strip():
            await self._registry.refresh(server.name)
            raise GatewayError(
                503, "identity_unverified",
                f"{self._registry.safe_display_name(server.name)}: the generation "
                f"reported no model identity")
        if reported.strip() != server.expected_model:
            await self._registry.refresh(server.name)
            raise GatewayError(
                409, "stale_identity",
                f"{self._registry.safe_display_name(server.name)}: the generation "
                f"ran on {reported.strip()!r}, "
                f"expected {server.expected_model!r}; discovery refreshed")

    async def _read_first_identity(self, resp, dialect: str = "chat"):
        """P0.5: read upstream until the first complete SSE data line carries a
        JSON object; return the model identity it reports (None when absent,
        terminal or unparseable) plus every byte buffered so far. Comment
        keep-alives and partial lines are skipped; the client's sock_read
        timeout bounds the wait. Byte-for-byte passthrough is preserved: the
        buffer is forwarded before the streaming loop continues with fresh
        reads.

        The identity location is dialect-specific (P1.18): chat chunks carry
        ``model`` at the top level; the messages ``message_start`` event nests
        it under ``message``; the responses ``response.created`` event nests
        it under ``response``."""
        pre = b""
        while True:
            chunk = await resp.content.read(64 * 1024)
            if not chunk:
                return None, pre
            pre += chunk
            scan = pre
            while b"\n" in scan:
                line, _, scan = scan.partition(b"\n")
                stripped = line.strip()
                if not stripped.startswith(b"data:"):
                    continue
                body = stripped[len(b"data:"):].strip()
                if body == b"[DONE]":
                    return None, pre
                try:
                    parsed = json.loads(body)
                except ValueError:
                    continue          # partial or malformed line: keep reading
                if isinstance(parsed, dict):
                    return _identity_from_event(parsed, dialect), pre

    async def _forward_plain(self, request, server, payload: dict,
                             headers: dict, dialect: str = "chat",
                             query: str = "") -> web.Response:
        """Forward one non-streaming generation, preserving the upstream
        answer's semantics (P1.12 transparent proxy):

        - non-200: the upstream status, body, content type and Retry-After
          pass through unchanged — no reconstruction, no re-typing.
        - 200 JSON: buffered under the size bound, the model identity is
          verified when configured (P0.5), and the body passes through with
          the upstream content type. The dialect's schema is NOT re-validated
          here (strict shape checks live in the acceptance/parity layer); a
          valid JSON object the gateway does not recognise is still an answer.
        - 200 non-JSON: streamed raw, chunk by chunk, bounded memory.
        """
        timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S,
                                        sock_read=FIRST_TOKEN_TIMEOUT_S)
        try:
            resp = await self._dispatch(request, server, payload, headers, timeout,
                                        path=_BACKEND_PATH[dialect], query=query)
        except GatewayError:
            raise
        except asyncio.TimeoutError:
            raise GatewayError(504, "timeout", "backend did not answer in time")
        except (aiohttp.ClientError, OSError) as exc:
            # Server-side isolation: the raw exception carries the upstream
            # address; the client gets the sanitized message and the raw form
            # stays in the server-side log.
            log.debug("backend connection error for %s: %r", server.origin, exc)
            raise GatewayError(503, "server_unavailable",
                               "upstream connection failed")

        async with resp:
            status = resp.status
            ctype = resp.content_type or ""
            retry_after = resp.headers.get("Retry-After")
            if status != 200:
                # Read to EOF under a cumulative bound (P1.1) and forward the
                # upstream failure unchanged.
                data = await _read_full(resp, MAX_REQUEST_BYTES)
                return _passthrough_error(status, data, content_type=ctype or None,
                                          retry_after=retry_after,
                                          sanitizer=self._registry.error_sanitizer(),
                                          context=server.name)
            if "json" not in ctype:
                # Non-JSON answer: stream the bytes through untouched.
                return await self._stream_upstream_body(request, resp)
            # Read to EOF under a cumulative bound (P1.1): the connection
            # stays clean for the pool and an oversized backend response
            # is reported, not silently truncated.
            data = await _read_full(resp, MAX_REQUEST_BYTES)
        return await self._json_answer(data, ctype, retry_after, server, dialect)

    async def _json_answer(self, data: bytes, ctype: str, retry_after,
                           server, dialect: str) -> web.Response:
        """Process a buffered 200 JSON backend answer (plain or a JSON body
        answering a stream request — P1.12). The body passes through as-is;
        only the configured model identity is verified (P0.5)."""
        try:
            parsed = json.loads(data)
        except ValueError:
            raise GatewayError(502, "malformed_backend", _PLAIN_INVALID_MSG[dialect])
        if not isinstance(parsed, dict):
            # A non-object answer cannot carry the dialect's identity field;
            # the backend is not answering its native route.
            raise GatewayError(502, "malformed_backend", _PLAIN_INVALID_MSG[dialect])
        if server.expected_model and dialect != "count_tokens":
            # P0.5: the generation's own answer is the authoritative identity;
            # fail closed instead of passing a wrong-model success downstream.
            await self._verify_reported_identity(server, parsed.get("model"))
        # Isolation is independent of HTTP status: a 200 answer can still
        # carry a structured error whose metadata names the worker. Only the
        # recognized error subtrees are sanitized; the rest of the answer —
        # model text, tool arguments, usage — passes through as-is.
        sanitized = _sanitize_embedded_error(parsed,
                                             self._registry.error_sanitizer(),
                                             server.name)
        body = (json.dumps(sanitized, ensure_ascii=False).encode("utf-8")
                if sanitized is not None else data)
        headers = {"Retry-After": retry_after} if retry_after else {}
        return web.Response(body=body, status=200,
                            content_type=ctype or "application/json",
                            headers=headers)

    async def _forward_stream(self, request, server, payload: dict,
                              headers: dict, dialect: str = "chat",
                              query: str = "") -> web.Response:
        """Stream one backend response through to the client, byte for byte.

        The upstream request is dispatched ONCE (never replayed). The client
        response is only prepared after backend headers arrive, so a slow or
        dead backend still yields a proper 504/503 before headers. After that,
        failures end the stream with an SSE comment, never a false success
        marker. Client disconnects are detected while blocked on the upstream
        read (poll cadence) and propagate by closing the upstream connection;
        the backend stops the generation and the request is never replayed.

        P1.18: the terminal marker is dialect-specific — chat ``data: [DONE]``,
        messages ``event: message_stop``/``event: error``, responses
        ``event: response.completed``/``.incomplete``/``.failed``. A healthy
        stream ends without the gateway's interrupt comment; the identity
        check (P0.5) reads the dialect's own first-event location.

        P1.12: the stream is only forced to SSE when the backend itself
        answers ``text/event-stream``. A stream request answered with JSON
        (or any other type) is forwarded with its real content type — never
        re-typed, never given an SSE tail. Non-200 answers keep the upstream
        status, body, content type and Retry-After.
        """
        loop = asyncio.get_running_loop()
        # sock_read covers the wait for backend headers AND the first byte, so
        # "dispatch -> first token" is bounded by FIRST_TOKEN_TIMEOUT_S. Later
        # chunks are bounded by the idle deadline below.
        timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S,
                                        sock_read=FIRST_TOKEN_TIMEOUT_S)
        try:
            resp = await self._dispatch(request, server, payload, headers, timeout,
                                        path=_BACKEND_PATH[dialect], query=query)
        except GatewayError:
            raise
        except asyncio.TimeoutError:
            raise GatewayError(504, "timeout", "backend did not answer in time")
        except (aiohttp.ClientError, OSError) as exc:
            # Server-side isolation: the raw exception carries the upstream
            # address; the client gets the sanitized message and the raw form
            # stays in the server-side log.
            log.debug("backend connection error for %s: %r", server.origin, exc)
            raise GatewayError(503, "server_unavailable",
                               "upstream connection failed")

        response = None
        try:
            if resp.status != 200:
                data = await _read_full(resp, MAX_REQUEST_BYTES)
                return _passthrough_error(resp.status, data,
                                          content_type=resp.content_type or None,
                                          retry_after=resp.headers.get("Retry-After"),
                                          sanitizer=self._registry.error_sanitizer(),
                                          context=server.name)

            ctype = resp.content_type or ""
            if "text/event-stream" not in ctype:
                # P1.12: the client asked to stream, but the backend answered
                # with a different content type — forward it as-is instead of
                # forcing SSE. JSON keeps its identity check (P0.5); anything
                # else is streamed raw with bounded memory.
                async with resp:
                    if "json" in ctype:
                        data = await _read_full(resp, MAX_REQUEST_BYTES)
                        retry_after = resp.headers.get("Retry-After")
                        return await self._json_answer(data, ctype, retry_after,
                                                       server, dialect)
                    return await self._stream_upstream_body(request, resp)

            pre = b""
            if server.expected_model:
                # P0.5: prove the identity from the generation's own first
                # event BEFORE committing the stream to the client, so a swap
                # that happened after the pre-dispatch probe fails closed.
                try:
                    reported, pre = await self._read_first_identity(resp, dialect)
                except asyncio.TimeoutError:
                    raise GatewayError(504, "timeout",
                                       "backend did not answer in time")
                await self._verify_reported_identity(server, reported)

            response = web.StreamResponse(headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            })
            await response.prepare(request)

            started = False
            saw_done = False
            timed_out = False
            pending = b""          # incomplete line carried across chunks
            # Incremental error sanitization (owner directive): complete SSE
            # events pass through in order; error events are sanitized BEFORE
            # the client sees them. Only the event being framed is buffered —
            # the full inference stream is never buffered.
            san = _SSEErrorSanitizer(self._registry.error_sanitizer(),
                                     context=server.name)
            idle_deadline = loop.time() + FIRST_TOKEN_TIMEOUT_S
            if pre:
                started = True
                for event in san.feed(pre):
                    try:
                        await response.write(event)
                    except (ConnectionResetError, OSError):
                        pass            # client gone; the loop below detects it
                scan = pre
                while b"\n" in scan:
                    line, _, scan = scan.partition(b"\n")
                    if _is_terminal_line(line, dialect):
                        saw_done = True
            try:
                while True:
                    if _client_gone(request):
                        break  # client disconnected
                    remaining = idle_deadline - loop.time()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        chunk = await asyncio.wait_for(
                            resp.content.read(64 * 1024),
                            min(remaining, DISCONNECT_POLL_S))
                    except asyncio.TimeoutError:
                        continue  # re-check disconnect state and deadline
                    if not chunk:
                        break  # backend closed the stream
                    if not started:
                        started = True
                    idle_deadline = loop.time() + IDLE_TIMEOUT_S
                    gone = False
                    for event in san.feed(chunk):
                        try:
                            await response.write(event)
                        except (ConnectionResetError, OSError):
                            gone = True
                            break  # client disconnected mid-stream
                    if not saw_done:
                        # Terminal-marker detection with real SSE line framing
                        # (P1.2, P1.18): a marker split across chunk boundaries
                        # is still recognized, and a literal "[DONE]" inside
                        # JSON text is not terminal. Bytes are forwarded
                        # unchanged either way — framing affects detection,
                        # not passthrough.
                        pending += chunk
                        while b"\n" in pending:
                            line, _, pending = pending.partition(b"\n")
                            if _is_terminal_line(line, dialect):
                                saw_done = True
                                break
                    if gone:
                        break
            finally:
                # Closing the upstream connection propagates cancellation:
                # the backend stops the generation. Never replayed.
                resp.close()

            # Emit the buffered tail (an event the backend never terminated)
            # so no content is lost when the stream ends mid-event.
            tail = san.flush()
            if tail:
                try:
                    await response.write(tail)
                except (ConnectionResetError, OSError):
                    pass

            if pending and not saw_done and _is_terminal_line(pending, dialect):
                saw_done = True    # final line arrived without a newline

            if started and not saw_done:
                await _safe_write(response, INTERRUPT_COMMENT)
            elif timed_out and not started:
                # Headers went out but the backend never sent a byte.
                await _safe_write(response, sse_error(
                    504, json.dumps({"error": {"message": "backend sent no data "
                                               "in time", "type": "gateway_error",
                                               "code": "timeout"}})))
            try:
                await response.write_eof()
            except (ConnectionResetError, OSError):
                pass
            return response
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if response is not None and task in self._revoking:
                self._revoking.discard(task)
                # Owner-key rotation revoked this privileged stream (P1.3):
                # end it honestly instead of letting the client guess.
                await _safe_write(response,
                                  b": gateway: stream revoked (owner key rotated)\n\n")
                try:
                    await response.write_eof()
                except (ConnectionResetError, OSError):
                    pass
                return response
            raise
        except (aiohttp.ClientError, OSError) as exc:
            log.warning("stream to %s broke: %r", server.origin, exc)
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
            if response is None:
                # Headers not sent yet: a plain error response is honest.
                return error_response(GatewayError(
                    503, "server_unavailable", "backend stream broke"))
            # Headers already sent: end the open stream, no false success marker.
            await _safe_write(response, INTERRUPT_COMMENT)
            try:
                await response.write_eof()
            except (ConnectionResetError, OSError):
                pass
            return response

    # -- images (P1.18) ------------------------------------------------------

    async def images(self, request: web.Request) -> web.Response:
        """POST /v1/images/generations — conditional image generation.

        The native worker ignores the requested model here and always runs
        its own image model (serve/images.py: parse_request never reads
        ``model``). The gateway still requires the model field to pick the
        worker — never an arbitrary one — and translates the identity field
        as everywhere else. Generation runs only when the named worker
        reports image output in its ``/v1/models`` entry (verified data,
        refreshed every discovery cycle); otherwise 404 images_not_set_up,
        as the native does when no image model is set up. No P0.5 identity
        guard: the image job is the worker's own model, independent of the
        loaded chat model (the native never check_models here either).

        File URLs come back rewritten to the gateway's external origin, so a
        client that can only reach the gateway can fetch them through it; the
        name-to-server map behind ``GET /v1/images/files/{name}`` is recorded
        here (lightweight routing metadata only — no image content).
        """
        ip = self.client_ip(request)
        try:
            body = await self._read_bounded_body(request)
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise GatewayError(400, "malformed_request", "request body is not valid JSON")
            if not isinstance(payload, dict):
                raise GatewayError(400, "malformed_request", "request body must be a JSON object")

            model = payload.get("model")
            if not isinstance(model, str) or not model.strip():
                raise GatewayError(
                    400, "missing_model",
                    "the request must name a model (the public ID from "
                    "/v1/models); the worker ignores the name but the "
                    "gateway needs it to pick a server")
            model = model.strip()

            try:
                route, server = await self._registry.admit(model, model_guard=False)
            except UnknownModel:
                raise GatewayError(404, "unknown_model", f"unknown model {model!r}")
            except ServerUnavailable as exc:
                raise GatewayError(503, "server_unavailable",
                                   f"{exc.route.public_id} is {exc.state.value}")
            except StaleIdentity as exc:
                raise GatewayError(409, "stale_identity", f"{exc}; discovery refreshed")

            if server is None:
                raise GatewayError(503, "server_unavailable",
                                   f"server "
                                   f"{self._registry.safe_display_name(route.server)!r} "
                                   f"vanished")

            # P1.18: conditional on verified worker data — only a worker whose
            # /v1/models entry reports image output serves generations. Never
            # fall back to another worker: the named model picks the worker.
            snapshot = self._registry.snapshot()
            if not any(r.server == route.server and r.capabilities.get("image_generation")
                       for r in snapshot.routes.values()):
                raise GatewayError(
                    404, "images_not_set_up",
                    "image generation is not set up on this worker")

            payload["model"] = route.model_id
            headers = _upstream_headers(request, server)
            query = request.query_string

            self._acquire_stream_slot(ip, server.name)
            task = asyncio.current_task()
            self._stream_keys[task] = self._config.api_key
            try:
                return await self._forward_images(request, server, payload,
                                                  headers, query)
            finally:
                self._stream_keys.pop(task, None)
                self._release_stream_slot(ip, server.name)
        except GatewayError as exc:
            return error_response(exc)
        except (ConnectionResetError, OSError) as exc:
            log.warning("connection error for %s: %r", request.remote, exc)
            return error_response(GatewayError(503, "server_unavailable",
                                               "connection to the client or backend broke"))

    async def _forward_images(self, request, server, payload: dict,
                              headers: dict, query: str = "") -> web.Response:
        """One image job read to completion (the native has no streaming
        images route), then every file URL rewritten to the gateway origin
        and recorded for retrieval."""
        timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S,
                                        sock_read=FIRST_TOKEN_TIMEOUT_S)
        try:
            resp = await self._dispatch(request, server, payload, headers, timeout,
                                        path="/v1/images/generations", query=query)
            async with resp:
                status = resp.status
                ctype = resp.content_type or ""
                retry_after = resp.headers.get("Retry-After")
                data = await _read_full(resp, MAX_REQUEST_BYTES)
        except GatewayError:
            raise
        except asyncio.TimeoutError:
            raise GatewayError(504, "timeout", "backend did not answer in time")
        except (aiohttp.ClientError, OSError) as exc:
            # Server-side isolation: the raw exception carries the upstream
            # address; the client gets the sanitized message and the raw form
            # stays in the server-side log.
            log.debug("backend connection error for %s: %r", server.origin, exc)
            raise GatewayError(503, "server_unavailable",
                               "upstream connection failed")

        if status != 200:
            return _passthrough_error(status, data, content_type=ctype or None,
                                      retry_after=retry_after,
                                      sanitizer=self._registry.error_sanitizer(),
                                      context=server.name)
        try:
            parsed = json.loads(data)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), list):
                raise ValueError("no data list")
        except ValueError:
            raise GatewayError(502, "malformed_backend",
                               "backend response is not an image result")

        # Isolation is independent of HTTP status: sanitize any recognized
        # error object inside the 200 answer before the file URLs are rewritten.
        sanitized = _sanitize_embedded_error(parsed,
                                             self._registry.error_sanitizer(),
                                             server.name)
        if sanitized is not None:
            parsed = sanitized

        # P1.18: point every file URL at the gateway instead of the worker —
        # the same echo the native makes from the request Host, but through
        # the gateway's own external origin (gateway.ingress trust rule). Each
        # file gets a unique opaque handle bound to this worker's opaque
        # revision and its own file name, so two workers answering the same
        # file name never collide.
        base = _external_origin(request)
        for item in parsed["data"]:
            url = item.get("url") if isinstance(item, dict) else None
            if not isinstance(url, str) or "/v1/images/files/" not in url:
                continue
            name = urlparse(url).path.rsplit("/", 1)[-1]
            handle = self._record_image_file(name, server.name)
            item["url"] = base + "/v1/images/files/" + handle
        return web.Response(body=json.dumps(parsed, ensure_ascii=False).encode("utf-8"),
                            status=200, content_type="application/json")

    async def image_file(self, request: web.Request) -> web.Response:
        """GET /v1/images/files/{handle} — image file retrieval (P1.18).

        The native route is unauthenticated: the 32-hex name is the access.
        The gateway issues its own unique opaque handles when it proxies a
        generation and serves them from an artifact map recording the
        producing worker's opaque revision and file path (bounded, and a
        restart forgets — like the worker's own pruning forgets). A handle the
        gateway never issued, one whose worker was since removed or replaced
        (the current revision no longer matches the recorded one — same name,
        different origin or credentials), or one past its retention window is
        a 404 in the native's shape.

        Owner directive 20 December (transparent proxy): retrieval re-fetches
        the CURRENT bytes from the producing worker and streams them to the
        client chunk by chunk — no full-response buffering, no image content
        stored in the gateway. If the worker replaced or deleted the file at
        the same path, the gateway reflects the current upstream behavior
        (replacement content or 404), exactly like a direct client.
        """
        try:
            name = request.match_info["name"]
            if not IMAGE_FILE_NAME.match(name):
                return _image_not_found(name)
            artifact = self._image_files.get(name)
            if artifact is None:
                return _image_not_found(name)
            if time.monotonic() - artifact.recorded_at > IMAGE_FILE_TTL_S:
                # Past the worker's retention window; forget it and 404.
                self._image_files.pop(name, None)
                return _image_not_found(name)
            server = self._registry.server_config(artifact.server)
            current_rev = (self._registry.public_server_revision(artifact.server)
                           if server is not None else None)
            if server is None or current_rev != artifact.rev:
                # Worker removed, or a same-name backend replaced it under a
                # different origin or credentials: the handle is bound to the
                # producing revision and stays closed.
                return _image_not_found(name)
            headers = {"Authorization": f"Bearer {server.api_key}"} if server.api_key else {}
            timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S,
                                            sock_read=FIRST_TOKEN_TIMEOUT_S)
            try:
                resp = await self._session.get(
                    server.origin + "/v1/images/files/" + artifact.name,
                    headers=headers, timeout=timeout, allow_redirects=False)
            except GatewayError:
                raise
            except asyncio.TimeoutError:
                raise GatewayError(504, "timeout", "backend did not answer in time")
            except (aiohttp.ClientError, OSError) as exc:
                # Server-side isolation: raw exception to the log, sanitized
                # message to the client.
                log.debug("image file fetch error for %s: %r", server.origin, exc)
                raise GatewayError(503, "server_unavailable",
                                   "upstream connection failed")
            async with resp:
                if resp.status != 200:
                    # Non-200: keep the upstream status, body and content type
                    # (transparent error proxying — no reconstruction); the
                    # body's infrastructure references are sanitized against
                    # the producing worker.
                    data = await _read_full(resp, MAX_REQUEST_BYTES)
                    return _passthrough_error(resp.status, data,
                                              content_type=resp.content_type,
                                              sanitizer=self._registry.error_sanitizer(),
                                              context=artifact.server)
                # Stream the upstream bytes with bounded memory; a client
                # disconnect ends the read loop and releases the upstream
                # connection (never replayed).
                return await self._stream_upstream_body(request, resp)
        except GatewayError as exc:
            return error_response(exc)
        except (ConnectionResetError, OSError) as exc:
            log.warning("image file error for %s: %r", request.remote, exc)
            return error_response(GatewayError(503, "server_unavailable",
                                               "connection to the client or backend broke"))

    async def _stream_upstream_body(self, request, resp) -> web.StreamResponse:
        """Stream one upstream response body to the client, chunk by chunk
        (transparent proxy: bounded memory, no content buffering).

        Used for raw binary answers and image-file retrieval alike: the
        gateway stores no content bytes — each chunk is read from the upstream
        response and written straight to the client. The upstream content type
        and cache policy pass through unchanged. A client disconnect is
        detected while blocked on the upstream read (poll cadence) and ends
        the loop, releasing the upstream connection so the worker sees the
        termination. An idle deadline bounds a stalled backend."""
        loop = asyncio.get_running_loop()
        headers = {}
        if resp.content_type:
            headers["Content-Type"] = resp.content_type
        if resp.headers.get("Cache-Control"):
            headers["Cache-Control"] = resp.headers["Cache-Control"]
        response = web.StreamResponse(headers=headers)
        await response.prepare(request)
        idle_deadline = loop.time() + IDLE_TIMEOUT_S
        while True:
            if _client_gone(request):
                break                    # client disconnected
            remaining = idle_deadline - loop.time()
            if remaining <= 0:
                break                    # backend stalled
            try:
                chunk = await asyncio.wait_for(
                    resp.content.read(64 * 1024),
                    min(remaining, DISCONNECT_POLL_S))
            except asyncio.TimeoutError:
                continue                 # re-check disconnect state and deadline
            except (aiohttp.ClientError, OSError):
                break
            if not chunk:
                break                    # upstream closed the body
            idle_deadline = loop.time() + IDLE_TIMEOUT_S
            try:
                await response.write(chunk)
            except (ConnectionResetError, OSError):
                break                    # client disconnected mid-transfer
        resp.close()                     # release the upstream connection
        try:
            await response.write_eof()
        except (ConnectionResetError, OSError):
            pass
        return response

    def _record_image_file(self, name: str, server_name: str) -> str:
        """Record a proxied image file and return its unique opaque handle
        (P1.18 retrieval).

        The handle is a fresh 32-hex token, so it never collides — two workers
        answering the same file name each get their own handle. The artifact
        is bound to the producing worker's opaque revision token and its own
        file path; retrieval re-fetches the CURRENT upstream bytes from that
        worker (transparent proxy — the gateway stores no image content).
        Bounded: entries past the cap evict oldest-first."""
        rev = self._registry.public_server_revision(server_name)
        handle = secrets.token_hex(16) + ".png"
        while handle in self._image_files:      # collision-safe: redraw
            handle = secrets.token_hex(16) + ".png"
        self._image_files[handle] = _ImageArtifact(
            server=server_name, name=name, rev=rev,
            recorded_at=time.monotonic())
        while len(self._image_files) > IMAGE_FILE_MAP_CAP:
            self._image_files.pop(next(iter(self._image_files)))
        return handle


def _image_not_found(name: str) -> web.Response:
    return web.json_response(
        {"error": {"message": "not found (the gateway keeps recent "
                              "images only)"}},
        status=404)


async def _read_full(resp, limit: int) -> bytes:
    """Read a backend response to EOF under a cumulative size bound (P1.1).

    Reading to EOF keeps the connection clean for the pool and detects true
    size: a backend exceeding the bound is reported as an error instead of
    being silently truncated. Fragmented JSON is reassembled by the caller
    from the complete body.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await resp.content.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise GatewayError(502, "response_too_large",
                               f"backend response exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_done_event(line: bytes) -> bool:
    """True for a terminal SSE data event: a ``data:`` line whose payload is
    exactly ``[DONE]`` (LF or CRLF endings; one optional space after the colon
    per the SSE spec). Anything else — including a literal "[DONE]" embedded
    in JSON text — is not terminal (P1.2)."""
    line = line.rstrip(b"\r")
    if not line.startswith(b"data:"):
        return False
    value = line[len(b"data:"):]
    if value.startswith(b" "):
        value = value[1:]
    return value == b"[DONE]"


def _event_is_error(event: bytes) -> bool:
    """True when an SSE event is a structured error event.

    An ``event:`` line naming an error (``error``, ``response.failed``), or
    any ``data:`` payload that is a JSON object carrying a top-level ``error``
    field — the 200-SSE error shape a transparent upstream can answer even
    when the generation route itself succeeds."""
    for line in event.splitlines():
        body = line.rstrip(b"\r")
        low = body.lower()
        if low.startswith(b"event:"):
            value = body[len(b"event:"):].strip().lower()
            if value in (b"error", b"response.failed"):
                return True
        elif body.startswith(b"data:"):
            payload = body[len(b"data:"):].lstrip(b" ")
            if not payload or payload == b"[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except ValueError:
                continue
            if isinstance(parsed, dict) and "error" in parsed:
                return True
    return False


class _SSEErrorSanitizer:
    """Incremental sanitization of upstream SSE error events.

    A 200 ``text/event-stream`` answer can still carry structured error
    events whose messages name the upstream worker. Every COMPLETE event
    (terminated by a blank line) is examined before the client sees it:
    error events are sanitized server-side, every other event passes through
    byte for byte — inference content and tool-call arguments are never
    rewritten. Incomplete events are held in a buffer bounded to
    ``max_event_bytes``; the full stream is never buffered, and an event
    larger than the bound is streamed as-is rather than held. Event ordering
    and streaming behavior are preserved: each completed event is emitted in
    order as soon as it arrives."""

    def __init__(self, sanitizer=None, context: str | None = None,
                 max_event_bytes: int = MAX_SSE_EVENT_BYTES):
        self._sanitizer = sanitizer
        self._context = context
        self._max = max_event_bytes
        self._buf = b""

    def feed(self, chunk: bytes) -> list[bytes]:
        """Consume chunk bytes; return the completed events (error events
        sanitized, all others verbatim). The incomplete tail stays buffered
        within the bound."""
        self._buf += chunk
        out: list[bytes] = []
        while True:
            event, rest = self._take_event(self._buf)
            if event is None:
                break
            self._buf = rest
            out.append(self._sanitize_event(event))
        if len(self._buf) > self._max:
            # Pathological oversized event: stream it rather than hold it.
            out.append(self._buf)
            self._buf = b""
        return out

    def flush(self) -> bytes:
        """Return the buffered tail (sanitized when it is an error event)."""
        tail, self._buf = self._buf, b""
        if not tail:
            return b""
        return self._sanitize_event(tail)

    @staticmethod
    def _take_event(buf: bytes):
        """Split off the first complete event (terminated by a blank line).

        Returns ``(event_bytes_including_the_terminator, remainder)`` or
        ``(None, None)`` when no blank line has arrived yet. LF and CRLF
        endings are both handled. Direct terminator lookup avoids rescanning
        every preceding line when a read contains many small SSE events."""
        lf = buf.find(b"\n\n")
        crlf = buf.find(b"\n\r\n")
        if lf < 0:
            end = crlf
            width = 3
        elif crlf < 0:
            end = lf
            width = 2
        elif crlf < lf:
            end = crlf
            width = 3
        else:
            end = lf
            width = 2
        if end < 0:
            return None, None
        end += width
        return buf[:end], buf[end:]

    def _sanitize_event(self, event: bytes) -> bytes:
        if self._sanitizer is None or not _event_is_error(event):
            return event
        out = []
        for line in event.splitlines(keepends=True):
            body = line.rstrip(b"\r\n")
            if not body.startswith(b"data:"):
                out.append(line)
                continue
            payload = body[len(b"data:"):]
            lead = b""
            if payload.startswith(b" "):
                lead, payload = b" ", payload[1:]
            stripped = payload.strip()
            if not stripped or stripped == b"[DONE]":
                out.append(line)
                continue
            ending = line[len(body):]          # preserve the original ending
            try:
                parsed = json.loads(payload)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                new = self._sanitizer.obj(parsed, self._context)
                if new != parsed:
                    out.append(b"data:" + lead
                               + json.dumps(new, ensure_ascii=False).encode("utf-8")
                               + ending)
                    continue
            else:
                try:
                    text = payload.decode("utf-8")
                except UnicodeDecodeError:
                    out.append(line)
                    continue
                new_text = self._sanitizer.text(text, self._context)
                if new_text != text:
                    out.append(b"data:" + lead + new_text.encode("utf-8") + ending)
                    continue
            out.append(line)
        return b"".join(out)


def _passthrough_error(status: int, data: bytes, *,
                       content_type: str | None = None,
                       retry_after: str | None = None,
                       sanitizer=None, context: str | None = None) -> web.Response:
    """Forward a non-200 backend response (P1.12 transparent proxy).

    The upstream status, content type and Retry-After pass through as-is; the
    body passes through with its infrastructure references sanitized. Upstream
    server-side isolation (owner directive, 20 December 2026) takes precedence
    over byte-exact forwarding of a FAILURE: an error body may name the worker
    (address, hostname, URL, path), so JSON bodies are re-serialized with every
    string value sanitized and text bodies are sanitized in place. Ordinary
    failure text without infrastructure references is preserved exactly.

    Server-aware (owner directive): when ``sanitizer`` carries the live
    directory, a reference that names the configured worker becomes that
    worker's safe display name; an unidentifiable reference becomes
    ``[redacted]``. Without a sanitizer the plain fixed mask applies. Only
    when no content type is supplied is it inferred from the body (JSON ->
    application/json, otherwise text/plain). Binary bodies pass through
    unchanged — no text to sanitize."""
    if content_type is None:
        content_type = "application/json"
        try:
            json.loads(data)
        except ValueError:
            content_type = "text/plain"
    if "json" in content_type:
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = None
        if parsed is not None:
            if sanitizer is not None:
                parsed = sanitizer.obj(parsed, context)
            else:
                parsed = _mask_obj(parsed)
            data = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        # A declared-JSON body that does not parse falls through to text
        # masking below.
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        pass                       # binary body: nothing to sanitize
    else:
        if sanitizer is not None:
            masked = sanitizer.text(text, context)
        else:
            masked = _mask_text(text)
        if masked != text:
            data = masked.encode("utf-8")
    headers = {"Retry-After": retry_after} if retry_after else {}
    return web.Response(body=data, status=status, content_type=content_type,
                        headers=headers)


def sse_error(status: int, body: str) -> bytes:
    return f"data: {body}\n\ndata: [DONE]\n\n".encode("utf-8")


#: Keys whose subtrees carry error metadata regardless of HTTP status.
_EMBEDDED_ERROR_KEYS = ("error", "detail", "incomplete_details")


def _sanitize_embedded_error(parsed: dict, sanitizer, context: str | None = None):
    """Sanitize recognized error objects inside a buffered JSON answer.

    An HTTP 200 can still carry a structured error: the upstream's error
    shape inside a successful answer (isolation is independent of status).
    The ``error``, ``detail`` and ``incomplete_details`` subtrees are
    diagnostic metadata — every string inside them is sanitized server-side
    (an identified worker's reference becomes its safe display name; an
    unidentifiable one becomes ``[redacted]``). Ordinary model-generated
    content — choices, message text, reasoning, tool-call arguments — is
    never touched. Returns a new dict when anything changed, ``None`` when
    the answer passes through as-is."""
    if sanitizer is None:
        return None
    out = None
    for key in _EMBEDDED_ERROR_KEYS:
        if key not in parsed:
            continue
        value = parsed[key]
        new = sanitizer.obj(value, context)
        if new != value:
            if out is None:
                out = dict(parsed)
            out[key] = new
    return out


async def _safe_write(response: web.StreamResponse, data: bytes) -> None:
    try:
        await response.write(data)
    except (ConnectionResetError, OSError):
        pass
