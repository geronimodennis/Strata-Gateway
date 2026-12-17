"""Request handler: authenticate, select one destination, forward, cancel.

Plan Phase 3 rules implemented here:
- Resolve the exact public ID, forward to ONE backend using its original model
  ID, translate only the model identity field. Messages, multimodal content,
  sampling settings, reasoning options, tools, tool choice, usage and unknown
  extensions pass through untouched. Client tools are never executed here.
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
  503 unavailable server, 504 timeout before headers. Backend errors keep
  their status and safe details.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import aiohttp
from aiohttp import web

from .config import GatewayConfig
from .registry import Registry, Route, ServerUnavailable, StaleIdentity, UnknownModel

log = logging.getLogger("gateway.proxy")

#: Hard bound on client request bodies (multimodal payloads can be large).
MAX_REQUEST_BYTES = 64 * 1024 * 1024

# Separate timeouts (plan): connection, first token, idle between chunks.
CONNECT_TIMEOUT_S = 10.0
FIRST_TOKEN_TIMEOUT_S = 1800.0   # long prompts can prefill for minutes
IDLE_TIMEOUT_S = 300.0

#: Shared connection pool bounds.
POOL_LIMIT = 128
POOL_LIMIT_PER_HOST = 32

DONE_MARKER = b"[DONE]"
INTERRUPT_COMMENT = b": gateway: stream interrupted before the terminal marker\n\n"

#: How often the streaming loop checks for a client disconnect while blocked
#: on the upstream read. Cheap: one timer wake-up per stream per second.
DISCONNECT_POLL_S = 0.5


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
        self._streams_per_ip: dict[str, int] = {}
        self.started_at = time.time()

    # -- helpers ----------------------------------------------------------

    def client_ip(self, request: web.Request) -> str:
        return request.remote or "unknown"

    def _acquire_stream_slot(self, ip: str) -> None:
        count = self._streams_per_ip.get(ip, 0)
        if count >= self._config.max_streams_per_ip:
            raise GatewayError(429, "saturation",
                              f"too many streams from this client (limit {self._config.max_streams_per_ip})",
                              retry_after=1)
        self._streams_per_ip[ip] = count + 1

    def _release_stream_slot(self, ip: str) -> None:
        count = self._streams_per_ip.get(ip, 0)
        if count <= 1:
            self._streams_per_ip.pop(ip, None)
        else:
            self._streams_per_ip[ip] = count - 1

    def active_streams(self) -> int:
        return sum(self._streams_per_ip.values())

    def apply_config(self, config: GatewayConfig) -> None:
        """Hot reload: swap the config reference (stream limits apply to the
        next request; in-flight streams keep the config they were admitted
        with, so removals drain gracefully instead of interrupting)."""
        self._config = config

    async def _dispatch(self, request: web.Request, server, payload: dict,
                        headers: dict, timeout: aiohttp.ClientTimeout):
        """Send the upstream request ONCE, racing a client disconnect.

        Before backend headers arrive the handler is not streaming yet, so
        the read loop below cannot see the client leave. We watch the server
        transport on the DISCONNECT_POLL_S cadence (one timer wake-up per
        second per in-flight request) and cancel the upstream request when
        the client disconnects: that closes the backend connection and stops
        the generation. With ``handler_cancellation`` enabled on the runner,
        aiohttp cancels the handler task directly and this race is a
        no-op fallback; either way the request is never replayed.
        """
        post_task = asyncio.ensure_future(
            self._session.post(server.origin + "/v1/chat/completions",
                               json=payload, headers=headers, timeout=timeout,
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
        """OpenAI-style list from the current registry, no network wait."""
        snapshot = self._registry.snapshot()
        data = []
        for route in snapshot.routes.values():
            entry = {
                "id": route.public_id,
                "object": "model",
                "created": int(route.published_at),
                "owned_by": "strata",
                "status": {"value": "loaded"},
            }
            if route.context is not None:
                entry["max_model_len"] = route.context
                entry["context_length"] = route.context
                entry["max_context_length"] = route.context
                entry["limit"] = {"context": route.context}
                entry["meta"] = {"n_ctx": route.context}
            if route.output_limit is not None:
                entry.setdefault("limit", {})["output"] = route.output_limit
            data.append(entry)
        return web.json_response({"object": "list", "data": data})

    async def chat_completions(self, request: web.Request) -> web.Response:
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

            try:
                route = await self._registry.admit(model)
            except UnknownModel:
                raise GatewayError(404, "unknown_model", f"unknown model {model!r}")
            except ServerUnavailable as exc:
                raise GatewayError(503, "server_unavailable",
                                   f"{exc.route.public_id} is {exc.state.value}")
            except StaleIdentity as exc:
                raise GatewayError(409, "stale_identity",
                                   f"{exc.route.public_id}: backend identity is stale "
                                   f"(expected {exc.expected!r}); discovery refreshed")

            server = self._registry.server_config(route.server)
            if server is None:
                raise GatewayError(503, "server_unavailable", f"server {route.server!r} vanished")

            # Translate only the model identity field.
            payload["model"] = route.model_id
            headers = {"Content-Type": "application/json"}
            if server.api_key:
                headers["Authorization"] = f"Bearer {server.api_key}"

            self._acquire_stream_slot(ip)
            try:
                if payload.get("stream"):
                    return await self._forward_stream(request, server, payload, headers)
                return await self._forward_plain(request, server, payload, headers)
            finally:
                self._release_stream_slot(ip)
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

    async def _forward_plain(self, request, server, payload: dict,
                             headers: dict) -> web.Response:
        timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S,
                                        sock_read=FIRST_TOKEN_TIMEOUT_S)
        try:
            resp = await self._dispatch(request, server, payload, headers, timeout)
            async with resp:
                status = resp.status
                data = await resp.content.read(MAX_REQUEST_BYTES)
        except GatewayError:
            raise
        except asyncio.TimeoutError:
            raise GatewayError(504, "timeout", "backend did not answer in time")
        except (aiohttp.ClientError, OSError) as exc:
            raise GatewayError(503, "server_unavailable", f"backend error: {exc!r}")

        if status != 200:
            return _passthrough_error(status, data)
        try:
            parsed = json.loads(data)
            if not isinstance(parsed, dict) or "choices" not in parsed:
                raise ValueError("no choices")
        except ValueError:
            raise GatewayError(502, "malformed_backend",
                               "backend response is not a chat completion")
        return web.Response(body=data, status=200, content_type="application/json")

    async def _forward_stream(self, request, server, payload: dict,
                              headers: dict) -> web.Response:
        """Stream one backend response through to the client, byte for byte.

        The upstream request is dispatched ONCE (never replayed). The client
        response is only prepared after backend headers arrive, so a slow or
        dead backend still yields a proper 504/503 before headers. After that,
        failures end the stream with an SSE comment, never a false success
        marker. Client disconnects are detected while blocked on the upstream
        read (poll cadence) and propagate by closing the upstream connection;
        the backend stops the generation and the request is never replayed.
        """
        loop = asyncio.get_running_loop()
        # sock_read covers the wait for backend headers AND the first byte, so
        # "dispatch -> first token" is bounded by FIRST_TOKEN_TIMEOUT_S. Later
        # chunks are bounded by the idle deadline below.
        timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S,
                                        sock_read=FIRST_TOKEN_TIMEOUT_S)
        try:
            resp = await self._dispatch(request, server, payload, headers, timeout)
        except GatewayError:
            raise
        except asyncio.TimeoutError:
            raise GatewayError(504, "timeout", "backend did not answer in time")
        except (aiohttp.ClientError, OSError) as exc:
            raise GatewayError(503, "server_unavailable", f"backend error: {exc!r}")

        response = None
        try:
            if resp.status != 200:
                data = await resp.content.read(MAX_REQUEST_BYTES)
                return _passthrough_error(resp.status, data)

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
            idle_deadline = loop.time() + FIRST_TOKEN_TIMEOUT_S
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
                    if DONE_MARKER in chunk:
                        saw_done = True
                    try:
                        await response.write(chunk)
                    except (ConnectionResetError, OSError):
                        break  # client disconnected mid-stream
            finally:
                # Closing the upstream connection propagates cancellation:
                # the backend stops the generation. Never replayed.
                resp.close()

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


def _passthrough_error(status: int, data: bytes) -> web.Response:
    content_type = "application/json"
    try:
        json.loads(data)
    except ValueError:
        content_type = "text/plain"
    return web.Response(body=data, status=status, content_type=content_type)


def sse_error(status: int, body: str) -> bytes:
    return f"data: {body}\n\ndata: [DONE]\n\n".encode("utf-8")


async def _safe_write(response: web.StreamResponse, data: bytes) -> None:
    try:
        await response.write(data)
    except (ConnectionResetError, OSError):
        pass
