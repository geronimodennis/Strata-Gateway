"""Controllable mock Strata servers.

Implements the Strata HTTP contract observed in ``fixtures/mf/`` and
``fixtures/ally/`` so the gateway can be tested deterministically without
inference. The factory makes any number of independent mock instances; two of
them with different model lists reproduce the plan's duplicate-ID and
model-swap gates.

Contract details mirrored from the live servers:
- ``/v1/models`` lists only the loaded model, with ``status.value``,
  ``max_model_len``/``context_length``/``max_context_length``, ``limit``,
  ``meta.n_ctx``/``meta.llamaswap.max_output_tokens`` and ``architecture``.
- ``/health`` reports ``{status, max_context, model, family, images,
  api_key, image_generation, loaded, service}``.
- ``/status`` and ``/slots`` report busy/phase/prompt_tokens/generated.
- ``/metrics`` returns ``{engine, live, requests[]}``; request records carry
  ``prompt_tokens``, ``reused``, ``prompt_read``, ``output_tokens``,
  ``prompt_ms``, ``decode_ms``, ``first_engine_token_s``, ``drafts_offered``,
  ``drafts_accepted`` and friends (the gateway's timing source).
- Completions ignore the requested ``model`` name and answer with the loaded
  model's id (the plan's routing caveat).
- Streaming: comment keep-alives, ``chat.completion.chunk`` deltas
  (``content``, ``reasoning_content``, incremental ``tool_calls``), a final
  chunk with ``usage`` + ``timings``, then a single ``data: [DONE]``.

Test-local control API (NOT part of the Strata contract):
- ``GET  /__control`` -> current state snapshot
- ``POST /__control`` -> ``{"action": ..., ...}`` changes behavior, including
  ``load_model`` (swap the loaded model, the P0.5 worker-swap gate).

P0.5 model-change lock: every model-mutating control action runs under an
``asyncio.Lock``, and the identity-critical reads (``/health``, ``/v1/models``)
and the completions' loaded-model read take the same lock — mirroring the real
Strata worker, which serializes model loads under its internal lock. The
gateway's dispatch-time identity check therefore always sees a consistent
loaded model, never a torn swap.

Run standalone:
    python -m gateway.mock_server --port 9101 --label mock-a [--api-key K]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import random
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

from .bodylimits import APP_MAX_BODY_BYTES

KEEPALIVE = ": keep-alive\n\n"


@dataclass
class MockModel:
    id: str
    context: int = 262144
    output: int = 262136
    #: The native worker reports input modalities from the loaded model's
    #: vision support (``architecture.input_modalities``); the mock mirrors
    #: it so the gateway's verified capability capture can be tested.
    vision: bool = False
    #: Test-local extension (NOT part of the Strata contract): top-level keys
    #: merged into the served entry — mirrors native fields the mock does not
    #: model (``aliases``, extra ``meta`` keys) so sanitization tests can
    #: inject infrastructure-bearing values into a native entry.
    extra: dict = field(default_factory=dict)
    #: P2.7: the native ``/props`` ``chat_template_caps`` booleans the worker
    #: reports for the LOADED model (``supports_tool_calls``,
    #: ``supports_preserve_reasoning``, ...). ``None`` keeps the mock silent
    #: — no template-capability evidence, exactly like a worker whose probe
    #: answer carries none.
    caps: dict | None = None
    #: P2.7: the native ``/props`` ``chat_template`` source for the loaded
    #: model. ``None`` keeps the mock's placeholder template (no
    #: reasoning-effort membership check, so no effort vocabulary).
    chat_template: str | None = None


@dataclass
class MockState:
    label: str = "mock"
    models: list[MockModel] = field(default_factory=lambda: [MockModel("mock-model")])
    loaded: bool = True
    busy: bool = False
    phase: str = "idle"
    prompt_tokens: int = 0
    generated: int = 0
    unauthorized: bool = False          # force 401 even with the right key
    latency_s: float = 0.0              # delay before first byte (queue/prefill wait)
    chunk_latency_s: float = 0.0        # delay between stream chunks
    stall: bool = False                 # hang completions until cancelled
    disconnect_after: int | None = None  # close transport after N data lines
    malformed: bool = False             # emit one invalid data line on next stream
    canned_reply: str = "Mock reply."
    reasoning: str | None = None        # reasoning_content streamed before content
    tool_mode: bool = False             # force tool-call answers even without tools
    write_chunk_size: int | None = None  # split every write across N-byte chunks:
    # the gateway must frame SSE lines (and reassemble plain JSON) across
    # arbitrary byte boundaries, including mid-UTF-8-character (P1.1, P1.2).
    api_key: str | None = None
    #: P1.8: override the /status answer independently of discovery —
    #: ``(code, payload)``; ``payload`` None sends an empty body, a dict is
    #: sent as JSON. The override bypasses the mock's own auth so each
    #: combination can be probed deterministically.
    status_override: tuple | None = None
    #: Isolation testing: override the generation answer —
    #: ``(status, body, content_type[, headers])``; ``body`` is bytes or str.
    #: Applied after auth, before body parsing: a deterministic upstream
    #: answer (e.g. an error body carrying infrastructure references).
    gen_override: tuple | None = None
    #: Isolation testing: raw SSE byte chunks written verbatim on a streaming
    #: generation — a deterministic FRAGMENTED upstream stream (e.g. an error
    #: event split across arbitrary byte boundaries). Applies only when the
    #: request streams; takes precedence over the native stream writer.
    raw_stream: list[bytes] | None = None
    request_log: list[dict] = field(default_factory=list)
    metrics_requests: list[dict] = field(default_factory=list)
    engine_version: str = "mock-0.1"
    cancelled: bool = False             # a stalled generation saw its client leave
    #: P1.18: the image model id (None: no image capability, as a worker
    #: without ``--images``). The native lists it in /v1/models with image
    #: output modalities even when the chat engine is unloaded.
    image_model: str | None = None
    #: P1.18: generated image name -> PNG bytes (the native keeps the newest
    #: images only; the mock prunes like it).
    image_files: dict[str, bytes] = field(default_factory=dict)
    #: P2.7: the worker's shared client defaults (native GET /settings →
    #: ``{"shared": bool, "defaults": {...}}``). Empty by default — the live
    #: workers report no shared defaults. ``defaults.reasoning_effort`` is
    #: the currently selected effort level the gateway catalog publishes.
    shared_defaults: dict = field(default_factory=dict)

    @property
    def loaded_model(self) -> MockModel | None:
        if self.loaded and self.models:
            return self.models[0]
        return None

    def snapshot(self) -> dict:
        return {
            "label": self.label,
            "models": [{"id": m.id, "context": m.context, "output": m.output} for m in self.models],
            "loaded": self.loaded,
            "busy": self.busy,
            "phase": self.phase,
            "unauthorized": self.unauthorized,
            "latency_s": self.latency_s,
            "chunk_latency_s": self.chunk_latency_s,
            "stall": self.stall,
            "disconnect_after": self.disconnect_after,
            "malformed": self.malformed,
            "canned_reply": self.canned_reply,
            "reasoning": self.reasoning,
            "tool_mode": self.tool_mode,
            "write_chunk_size": self.write_chunk_size,
            "api_key": self.api_key,
            "requests": len(self.request_log),
            "metrics_requests": len(self.metrics_requests),
            "image_model": self.image_model,
            "image_files": len(self.image_files),
        }


def _estimate_prompt_tokens(body: dict) -> int:
    chars = 0
    for message in body.get("messages", []):
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chars += len(part["text"])
    return max(1, chars // 4)


def _estimate_responses_tokens(body: dict) -> int:
    """The Responses dialect carries its prompt as ``input``: a string or a
    list of items whose ``content`` is text or content parts."""
    chars = 0
    inp = body.get("input")
    if isinstance(inp, str):
        chars += len(inp)
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                chars += len(item)
            elif isinstance(item, dict):
                content = item.get("content")
                if isinstance(content, str):
                    chars += len(content)
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            chars += len(part["text"])
    return max(1, chars // 4)


#: A deterministic 1x1 PNG (the mock's "image"): valid bytes, one color. The
#: gateway and tests only need bytes, a name and a URL.
_MOCK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwaDgAAAKEAYEml6crAAAAAElFTkSuQmCC")


async def _write_chunked(response: web.StreamResponse, data: bytes,
                         chunk_size: int | None) -> None:
    """Write ``data``, optionally split across several transport writes
    (test knob ``write_chunk_size``), so the client must reassemble SSE
    lines — and plain JSON bodies — across arbitrary byte boundaries."""
    if not chunk_size or chunk_size <= 0 or len(data) <= chunk_size:
        await response.write(data)
        return
    for start in range(0, len(data), chunk_size):
        await response.write(data[start:start + chunk_size])


async def _wait_for_client_or_cancel(request: web.Request, state: MockState) -> bool:
    """Block until the client leaves or the handler is cancelled (the mock's
    stall knob, as in the completions handler). Returns True when the client
    is gone; the framework may cancel us outright, which also counts."""
    deadline = time.monotonic() + 3600
    try:
        while time.monotonic() < deadline:
            transport = getattr(request, "transport", None)
            if transport is None or transport.is_closing():
                state.cancelled = True
                return True
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        state.cancelled = True
        raise
    return False


def _make_app(state: MockState) -> web.Application:
    # Security review (24 December 2026): the mock stands in for a real
    # Strata server that accepts the bodies the gateway forwards, so its
    # body bound matches the gateway's app-wide bound instead of the
    # 1 MiB aiohttp default — a large-but-valid inference request must
    # reach the handler, not be refused by the test double.
    app = web.Application(client_max_size=APP_MAX_BODY_BYTES)

    # P0.5: the mock's model-change lock. Model-mutating control actions hold
    # it; identity-critical reads (/health, /v1/models) and the completions'
    # loaded-model read take it too, so the gateway's identity check can never
    # observe a torn swap.
    model_lock = asyncio.Lock()

    def authed(request: web.Request) -> bool:
        if state.unauthorized:
            return False
        if state.api_key is None:
            return True
        header = request.headers.get("Authorization", "")
        return header == f"Bearer {state.api_key}"

    def unauthorized_response() -> web.Response:
        return web.json_response(
            {"error": {"message": "invalid or missing API key",
                       "type": "authentication_error", "code": "invalid_key"}},
            status=401,
        )

    def log_request(request: web.Request, body: dict | None = None) -> None:
        body = body or {}
        known = {"model", "stream", "tools", "messages", "temperature", "top_p",
                 "max_tokens", "reasoning_effort", "tool_choice",
                 "seed", "stop", "n", "presence_penalty", "frequency_penalty",
                 "logprobs", "top_logprobs", "response_format", "user",
                 # P1.18 dialect fields: the Responses API's input and knobs,
                 # the Anthropic stop shape, and the image job fields.
                 # ``reasoning`` and ``system`` stay OUT of this set so the
                 # parity tests can observe them forwarded verbatim in extra.
                 "input", "instructions", "max_output_tokens",
                 "stop_sequences", "output_format", "size", "steps",
                 "background", "parallel_tool_calls", "previous_response_id",
                 "truncation", "metadata"}
        state.request_log.append({
            "time": time.time(),
            "method": request.method,
            "path": request.path,
            "authorization": request.headers.get("Authorization"),
            "model": body.get("model"),
            "stream": bool(body.get("stream")),
            "tools": [t.get("function", {}).get("name") for t in body.get("tools", [])]
            if isinstance(body.get("tools"), list) else None,
            "keys": sorted(body.keys()),
            "temperature": body.get("temperature"),
            "messages": body.get("messages"),
            "extra": {k: v for k, v in body.items() if k not in known},
        })

    # --- Strata contract endpoints -------------------------------------

    async def health(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        # P0.5: the identity answer is produced under the model-change lock,
        # so a concurrent control swap cannot tear it.
        async with model_lock:
            model = state.loaded_model
            payload = {
                "status": "ok",
                "max_context": model.context if model else 0,
                "model": model.id if model else None,
                "family": "mock",
                # The native reports vision of the loaded model and whether an
                # image model is set up (serve/server.py /health).
                "images": bool(model and model.vision),
                "api_key": state.api_key is not None,
                "image_generation": state.image_model is not None,
                "loaded": state.loaded,
                "service": "strata",
            }
        return web.json_response(payload)

    def models_payload() -> dict:
        data = []
        if state.loaded:
            for model in state.models:
                data.append({
                    "id": model.id,
                    "object": "model",
                    "created": int(time.time()),
                    "owned_by": "strata",
                    "status": {"value": "loaded"},
                    "max_model_len": model.context,
                    "context_length": model.context,
                    "max_context_length": model.context,
                    "limit": {"context": model.context, "output": model.output},
                    "meta": {"n_ctx": model.context,
                             "llamaswap": {"max_output_tokens": model.output}},
                    # The native reports the loaded model's vision support here
                    # (serve/server.py: input_modalities ["text", "image"] when
                    # the model has vision) — the gateway's verified capability
                    # capture reads exactly this field.
                    "architecture": {
                        "input_modalities": ["text", "image"] if model.vision else ["text"],
                        "output_modalities": ["text"],
                    },
                    # Test-local: extra top-level keys (see MockModel.extra).
                    **model.extra,
                })
        # The native lists the image model even when the chat engine is
        # unloaded (the image entry is appended after the loaded-model list
        # is emptied), with text input and image output.
        if state.image_model:
            data.append({
                "id": state.image_model,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "strata",
                "status": {"value": "loaded"},
                "architecture": {"input_modalities": ["text"],
                                 "output_modalities": ["image"]},
            })
        return {"object": "list", "data": data}

    async def v1_models(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        async with model_lock:          # P0.5: consistent loaded-model list
            payload = models_payload()
        return web.json_response(payload)

    async def v1_model_one(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        wanted = request.match_info["model_id"]
        async with model_lock:          # P0.5: consistent loaded-model list
            entries = models_payload()["data"]
        for entry in entries:
            if entry["id"] == wanted:
                return web.json_response(entry)
        return web.json_response({"error": {"message": f"unknown model {wanted}",
                                            "type": "invalid_request_error"}}, status=404)

    async def props(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        model = state.loaded_model
        payload = {
            "default_generation_settings": {
                "n_ctx": model.context if model else 0,
                "params": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "n_predict": -1},
            },
            "total_slots": 1,
            "model_alias": model.id if model else None,
            "chat_template": "{mock chat template}",
        }
        # P2.7: the loaded model's native template evidence — the mock serves
        # it only when the test opts in (MockModel.caps / .chat_template), so
        # the default mock stays silent exactly like a worker without it.
        if model is not None:
            if model.caps is not None:
                payload["chat_template_caps"] = dict(model.caps)
            if model.chat_template is not None:
                payload["chat_template"] = model.chat_template
        return web.json_response(payload)

    async def settings(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        defaults = dict(state.shared_defaults)
        return web.json_response({"shared": bool(defaults), "defaults": defaults})

    async def status(request: web.Request) -> web.Response:
        log_request(request)
        if state.status_override is not None:
            # P1.8: a deterministic /status answer, independent of discovery.
            code, payload = state.status_override
            if payload is None:
                return web.Response(status=code)
            return web.json_response(payload, status=code)
        if not authed(request):
            return unauthorized_response()
        model = state.loaded_model
        return web.json_response({
            "busy": state.busy,
            "queued": 0,
            "phase": state.phase,
            "prompt_tokens": state.prompt_tokens,
            "generated": state.generated,
            "max_tokens": model.output if model else 0,
            "reasoning_recoveries": 0,
            "thinking_budget": 24576,
            "tool": None,
            "tail": "",
            "elapsed_s": 0.0,
        })

    async def slots(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        model = state.loaded_model
        return web.json_response([{
            "id": 0,
            "n_ctx": model.context if model else 0,
            "is_processing": state.busy,
            "n_prompt_tokens": state.prompt_tokens,
        }])

    async def metrics(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        model = state.loaded_model
        return web.json_response({
            "engine": {
                "model": model.id if model else None,
                "max_context": model.context if model else 0,
                "images": False,
                "gen": 1,
                "version": state.engine_version,
                "context": model.context if model else 0,
                "kv": "int8",
                "drafting": "none",
            },
            "live": {
                "state": "generating" if state.busy else ("idle" if state.loaded else "unloaded"),
                "queued": 0,
                "phase": state.phase,
                "prompt_tokens": state.prompt_tokens,
                "prompt_read": None,
                "prompt_total": None,
                "generated": state.generated,
                "max_tokens": model.output if model else 0,
                "elapsed_s": 0.0,
                "tok_s": None,
                "tok_s_mean": None,
                "prefill_tok_s_mean": None,
                "reused": 0,
                "tok_s_window_s": 2.0,
            },
            "requests": state.metrics_requests,
        })

    # --- Completions ----------------------------------------------------

    def timings_for(prompt_n: int, output_n: int, latency_s: float) -> dict:
        prompt_ms = round(latency_s * 1000 + prompt_n * 20, 1)
        decode_ms = round(output_n * 30, 1)
        return {
            "cache_n": 0,
            "prompt_n": prompt_n,
            "prompt_ms": prompt_ms,
            "prompt_per_token_ms": round(prompt_ms / max(prompt_n, 1), 3),
            "prompt_per_second": round(prompt_n / max(prompt_ms / 1000, 1e-9), 1),
            "predicted_n": output_n,
            "predicted_ms": decode_ms,
            "predicted_per_token_ms": round(decode_ms / max(output_n, 1), 3),
            "predicted_per_second": round(output_n / max(decode_ms / 1000, 1e-9), 1),
            "draft_n": 0,
            "draft_n_accepted": 0,
        }

    def record_request(prompt_n: int, output_n: int, timings: dict, finish: str) -> dict:
        record = {
            "id": uuid.uuid4().hex[:12],
            "projection": None,
            "time": time.time(),
            "duration_s": round(timings["prompt_ms"] / 1000 + timings["predicted_ms"] / 1000, 3),
            "finish": finish,
            "gen": 1,
            "prompt_tokens": prompt_n,
            "reused": 0,
            "output_tokens": output_n,
            "first_engine_token_s": round(timings["prompt_ms"] / 1000, 3),
            "prompt_total": prompt_n,
            "prompt_read": prompt_n,
            "reasoning_recoveries": 0,
            "reasoning_repeat_coverage": 0.0,
            "engine_generated": output_n,
            "prompt_ms": timings["prompt_ms"],
            "decode_ms": timings["predicted_ms"],
            "decode_tok_s": timings["predicted_per_second"],
            "hit_rate": None,
            "pcie_share": None,
            "ram_blobs": 0,
            "file_blobs": 0,
            "file_mb": 0,
            "drafts_offered": timings["draft_n"],
            "drafts_accepted": timings["draft_n_accepted"],
        }
        state.metrics_requests.append(record)
        del state.metrics_requests[:-100]
        return record

    def pick_tool(body: dict):
        if not state.tool_mode and not body.get("tools"):
            return None
        tools = body.get("tools") or [{"function": {"name": "mock_tool"}}]
        first = tools[0]
        fn = first.get("function", {})
        name = fn.get("name", "mock_tool")
        params = fn.get("parameters", {})
        if "city" in (params.get("properties") or {}):
            arguments = '{"city": "Paris"}'
        else:
            arguments = "{}"
        return {"name": name, "arguments": arguments}

    async def completions(request: web.Request) -> web.Response:
        if not authed(request):
            return unauthorized_response()
        if state.gen_override is not None:
            # Isolation testing: a deterministic upstream answer applied
            # before body parsing (e.g. an error body carrying infrastructure).
            # ``(status, body, content_type[, headers])``.
            code, body, ctype = state.gen_override[:3]
            extra = state.gen_override[3] if len(state.gen_override) > 3 else None
            if isinstance(body, str):
                body = body.encode("utf-8")
            return web.Response(body=body, status=code, content_type=ctype,
                                headers=extra)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        if not isinstance(body, dict):
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        log_request(request, body)
        async with model_lock:          # P0.5: identity pinned under the lock;
            model = state.loaded_model  # released before streaming so a stall
        if model is None:               # never blocks control or health reads
            return web.json_response({"error": {"message": "model is not loaded",
                                                "type": "server_error",
                                                "code": "model_unloaded"}}, status=503)

        prompt_n = _estimate_prompt_tokens(body)
        stream = bool(body.get("stream"))
        if stream and state.raw_stream is not None:
            # Isolation testing: write the recorded byte chunks verbatim —
            # the gateway must frame, detect and sanitize them across
            # arbitrary network boundaries.
            response = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
            await response.prepare(request)
            for chunk in state.raw_stream:
                await response.write(chunk)
            await response.write_eof()
            return response
        tool = pick_tool(body)
        output_n = len(tool["arguments"]) // 4 + 8 if tool else max(1, len(state.canned_reply) // 4)
        timings = timings_for(prompt_n, output_n, state.latency_s)
        finish = "tool_calls" if tool else "stop"
        usage = {
            "prompt_tokens": prompt_n,
            "completion_tokens": output_n,
            "total_tokens": prompt_n + output_n,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 0},
        }
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"

        if state.stall:
            # Hang until the client leaves. aiohttp drops request.transport to
            # None on connection_lost, so None or a closing transport both mean
            # the client is gone; the framework may also cancel us outright.
            deadline = time.monotonic() + 3600
            try:
                while time.monotonic() < deadline:
                    transport = getattr(request, "transport", None)
                    if transport is None or transport.is_closing():
                        state.cancelled = True
                        break
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                # The framework cancelled the stalled handler: its client left.
                state.cancelled = True
                raise
            if state.cancelled:
                return web.Response(status=499)   # client gone; nothing to serve

        if stream:
            response = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
            await response.prepare(request)
            sent = 0

            async def send(line: str) -> bool:
                nonlocal sent
                await _write_chunked(response, (line + "\n\n").encode("utf-8"),
                                     state.write_chunk_size)
                if not line.startswith(":"):
                    sent += 1
                if state.chunk_latency_s:
                    await asyncio.sleep(state.chunk_latency_s)
                return state.disconnect_after is None or sent <= state.disconnect_after

            if state.latency_s:
                # Comment keep-alives while the request waits, as the real server does.
                deadline = time.monotonic() + state.latency_s
                while time.monotonic() < deadline:
                    # StreamResponse.write() returns None in aiohttp 3.14;
                    # errors surface as exceptions, not a falsy return.
                    await _write_chunked(response, KEEPALIVE.encode("utf-8"),
                                         state.write_chunk_size)
                    await asyncio.sleep(min(0.5, max(0.01, deadline - time.monotonic())))

            base = {"id": completion_id, "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": model.id}

            def chunk(delta: dict, finish_reason: str | None = None, with_usage: bool = False) -> str:
                payload = dict(base)
                choice: dict[str, Any] = {"index": 0, "delta": delta,
                                          "finish_reason": finish_reason}
                payload["choices"] = [choice]
                if with_usage:
                    payload["usage"] = usage
                    payload["timings"] = timings
                return "data: " + json.dumps(payload, ensure_ascii=False)

            if state.malformed:
                state.malformed = False
                await _write_chunked(response, b"data: {oops\n\n",
                                     state.write_chunk_size)
                sent += 1

            # The role chunk is its own SSE line, exactly as the real server
            # sends it (verified in fixtures/mf/completion_stream.json).
            await _write_chunked(
                response,
                (chunk({"role": "assistant", "content": ""}) + "\n\n").encode("utf-8"),
                state.write_chunk_size)
            sent += 1
            if state.disconnect_after is not None and sent > state.disconnect_after:
                await response.write_eof()
                return response

            if state.reasoning:
                for piece in state.reasoning.split(" "):
                    if not await send(chunk({"reasoning_content": piece + " "})):
                        await response.write_eof()
                        return response

            if tool:
                call_id = f"call_{uuid.uuid4().hex[:20]}"
                if not await send(chunk({"tool_calls": [
                    {"index": 0, "id": call_id, "type": "function",
                     "function": {"name": tool["name"], "arguments": ""}}]})):
                    await response.write_eof()
                    return response
                for piece in _fragment_arguments(tool["arguments"]):
                    if not await send(chunk({"tool_calls": [
                        {"index": 0, "function": {"arguments": piece}}]})):
                        await response.write_eof()
                        return response
            else:
                for piece in _fragment_text(state.canned_reply):
                    if not await send(chunk({"content": piece})):
                        await response.write_eof()
                        return response

            if state.disconnect_after is not None and sent > state.disconnect_after:
                await response.write_eof()
                return response

            if not await send(chunk({}, finish, with_usage=True)):
                await response.write_eof()
                return response
            if state.disconnect_after is not None and sent > state.disconnect_after:
                await response.write_eof()
                return response
            await _write_chunked(response, b"data: [DONE]\n\n",
                                 state.write_chunk_size)
            record_request(prompt_n, output_n, timings, finish)
            await response.write_eof()
            return response

        # Non-streaming.
        record_request(prompt_n, output_n, timings, finish)
        message: dict[str, Any] = {"role": "assistant", "content": state.canned_reply}
        if state.reasoning:
            message["reasoning_content"] = state.reasoning
        if tool:
            message["tool_calls"] = [{
                "id": f"call_{uuid.uuid4().hex[:20]}",
                "type": "function",
                "function": {"name": tool["name"], "arguments": tool["arguments"]},
            }]
        raw = json.dumps({
            "id": completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model.id,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": usage,
            "timings": timings,
        }, ensure_ascii=False).encode("utf-8")
        if state.write_chunk_size:
            # Deliver the one JSON document split across many writes: the
            # client must read to EOF and reassemble a fragmented body (P1.1).
            response = web.StreamResponse(status=200,
                                          headers={"Content-Type": "application/json"})
            await response.prepare(request)
            await _write_chunked(response, raw, state.write_chunk_size)
            await response.write_eof()
            return response
        return web.Response(body=raw, content_type="application/json")

    # --- P1.18 dialects: Responses, Messages, token counting, images -------
    #
    # Each mirrors the native route's wire contract (serve/server.py,
    # serve/responses.py, serve/images.py): the requested model is ignored
    # and the answer carries the loaded model's id (model_for), the dialect's
    # own event order and terminal event, and the same error shapes. The
    # /v1/v1/* aliases below are the native V1_V1_ALIASES: an Anthropic client
    # given ".../v1" as its base posts /v1/v1/messages.

    async def responses(request: web.Request) -> web.Response:
        if not authed(request):
            return unauthorized_response()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        if not isinstance(body, dict):
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        log_request(request, body)
        async with model_lock:
            model = state.loaded_model
        if model is None:
            return web.json_response({"error": {"message": "model is not loaded",
                                                "type": "server_error",
                                                "code": "model_unloaded"}}, status=503)

        prompt_n = _estimate_responses_tokens(body)
        output_n = max(1, len(state.canned_reply) // 4)
        timings = timings_for(prompt_n, output_n, state.latency_s)
        stream = bool(body.get("stream"))

        if state.stall and stream:
            if await _wait_for_client_or_cancel(request, state):
                return web.Response(status=499)

        rid = "resp_" + uuid.uuid4().hex[:24]
        iid = "msg_" + uuid.uuid4().hex[:24]
        usage = {"input_tokens": prompt_n,
                 "input_tokens_details": {"cached_tokens": 0},
                 "output_tokens": output_n,
                 "output_tokens_details": {"reasoning_tokens": 0},
                 "total_tokens": prompt_n + output_n}
        base_response = {
            "id": rid, "object": "response", "created_at": int(time.time()),
            "status": "in_progress", "background": False, "error": None,
            "incomplete_details": None,
            "instructions": body.get("instructions"),
            "max_output_tokens": body.get("max_output_tokens"),
            "model": model.id,
            "output": [],
            "parallel_tool_calls": body.get("parallel_tool_calls", True),
            "previous_response_id": None,
            "reasoning": {"effort": None, "summary": None},
            "store": False, "temperature": body.get("temperature"),
            "text": body.get("text") if isinstance(body.get("text"), dict)
                    else {"format": {"type": "text"}},
            "tool_choice": body.get("tool_choice", "auto"),
            "tools": body.get("tools") or [],
            "top_p": body.get("top_p"), "truncation": "disabled",
            "usage": None, "user": None,
            "metadata": body.get("metadata") or {},
        }
        final_output = [{"id": iid, "type": "message", "status": "completed",
                         "role": "assistant",
                         "content": [{"type": "output_text",
                                     "text": state.canned_reply,
                                     "annotations": [], "logprobs": []}]}]

        record_request(prompt_n, output_n, timings, "stop")

        if not stream:
            # The native's non-streaming answer is the response object of the
            # last event (responses.py collect()).
            final = dict(base_response)
            final["status"] = "completed"
            final["completed_at"] = int(time.time())
            final["output"] = final_output
            final["usage"] = usage
            return web.json_response(final)

        # The native event order (responses.py Assembler): created,
        # in_progress, output_item.added, content_part.added, deltas, done
        # events, output_item.done, response.completed — sequence_number from
        # 0, one event per SSE message.
        events: list[dict] = []

        def ev(kind: str, **data) -> None:
            events.append({"type": kind, "sequence_number": len(events), **data})

        ev("response.created", response=dict(base_response))
        ev("response.in_progress", response=dict(base_response))
        open_item = {"id": iid, "type": "message", "status": "in_progress",
                     "role": "assistant", "content": []}
        ev("response.output_item.added", output_index=0, item=dict(open_item))
        open_part = {"type": "output_text", "text": "", "annotations": [],
                     "logprobs": []}
        ev("response.content_part.added", item_id=iid, output_index=0,
           content_index=0, part=dict(open_part))
        ev("response.output_text.delta", item_id=iid, output_index=0,
           content_index=0, delta=state.canned_reply)
        ev("response.output_text.done", item_id=iid, output_index=0,
           content_index=0, text=state.canned_reply, logprobs=[])
        done_part = {"type": "output_text", "text": state.canned_reply,
                     "annotations": [], "logprobs": []}
        ev("response.content_part.done", item_id=iid, output_index=0,
           content_index=0, part=dict(done_part))
        ev("response.output_item.done", output_index=0, item=dict(final_output[0]))
        final = dict(base_response)
        final["status"] = "completed"
        final["completed_at"] = int(time.time())
        final["output"] = final_output
        final["usage"] = usage
        ev("response.completed", response=final)

        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream",
                     "Cache-Control": "no-cache",
                     "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"},
        )
        await response.prepare(request)
        for event in events:
            line = (f"event: {event['type']}\ndata: "
                    f"{json.dumps(event, ensure_ascii=False)}\n\n")
            await _write_chunked(response, line.encode("utf-8"),
                                 state.write_chunk_size)
            if state.chunk_latency_s:
                await asyncio.sleep(state.chunk_latency_s)
        await response.write_eof()
        return response

    async def messages(request: web.Request) -> web.Response:
        if not authed(request):
            return unauthorized_response()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        if not isinstance(body, dict):
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        log_request(request, body)
        async with model_lock:
            model = state.loaded_model
        if model is None:
            return web.json_response({"error": {"message": "model is not loaded",
                                                "type": "server_error",
                                                "code": "model_unloaded"}}, status=503)

        prompt_n = _estimate_prompt_tokens(body)
        output_n = max(1, len(state.canned_reply) // 4)
        timings = timings_for(prompt_n, output_n, state.latency_s)
        mid = "msg_" + uuid.uuid4().hex[:24]
        stream = bool(body.get("stream"))

        if state.stall and stream:
            if await _wait_for_client_or_cancel(request, state):
                return web.Response(status=499)

        if not stream:
            record_request(prompt_n, output_n, timings, "end_turn")
            return web.json_response({
                "id": mid, "type": "message", "role": "assistant",
                "model": model.id,
                "content": [{"type": "text", "text": state.canned_reply}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": prompt_n, "output_tokens": output_n},
            })

        # The native Anthropic event order (server.py anthropic_events):
        # message_start, content_block_start, content_block_delta,
        # content_block_stop, message_delta, message_stop — named events,
        # one JSON per event, no data: [DONE] terminator.
        events = [
            ("message_start", {"type": "message_start", "message": {
                "id": mid, "type": "message", "role": "assistant",
                "model": model.id, "content": [],
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": prompt_n, "output_tokens": 0}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta",
                                               "text": state.canned_reply}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "end_turn",
                                         "stop_sequence": None},
                               "usage": {"input_tokens": 1,
                                         "cache_creation_input_tokens":
                                             max(0, prompt_n - 1),
                                         "cache_read_input_tokens": 0,
                                         "output_tokens": output_n}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream",
                     "Cache-Control": "no-cache",
                     "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"},
        )
        await response.prepare(request)
        for name, event in events:
            line = (f"event: {name}\ndata: "
                    f"{json.dumps(event, ensure_ascii=False)}\n\n")
            await _write_chunked(response, line.encode("utf-8"),
                                 state.write_chunk_size)
            if state.chunk_latency_s:
                await asyncio.sleep(state.chunk_latency_s)
        record_request(prompt_n, output_n, timings, "end_turn")
        await response.write_eof()
        return response

    async def count_tokens(request: web.Request) -> web.Response:
        # The native never checks the model name here and never streams:
        # the count reflects whatever model is loaded (server.py
        # _count_tokens). The /v1/v1/messages/count_tokens alias routes here.
        if not authed(request):
            return unauthorized_response()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        if not isinstance(body, dict):
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        log_request(request, body)
        async with model_lock:
            model = state.loaded_model
        if model is None:
            return web.json_response({"error": {"message": "model is not loaded",
                                                "type": "server_error",
                                                "code": "model_unloaded"}}, status=503)
        return web.json_response({"input_tokens": _estimate_prompt_tokens(body)})

    async def images(request: web.Request) -> web.Response:
        # The serve/images.py contract: one job, the requested model ignored
        # (parse_request never reads it), b64_json or url output. The url base
        # echoes the request Host exactly as the native does, so the gateway's
        # rewrite is exercised for real.
        if not authed(request):
            return unauthorized_response()
        try:
            body = await request.json()
        except json.JSONDecodeError:
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        if not isinstance(body, dict):
            log_request(request)
            return web.json_response({"error": {"message": "malformed JSON body",
                                                "type": "invalid_request_error"}}, status=400)
        log_request(request, body)
        if state.image_model is None:
            return web.json_response(
                {"error": {"type": "invalid_request_error",
                           "code": "images_not_set_up",
                           "message": "image generation is not set up on this server"}},
                status=404)
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return web.json_response(
                {"error": {"type": "invalid_request_error",
                           "message": "prompt: a non-empty string"}}, status=400)
        fmt = body.get("response_format") or "b64_json"
        if fmt not in ("b64_json", "url"):
            return web.json_response(
                {"error": {"type": "invalid_request_error",
                           "message": "response_format: b64_json or url"}}, status=400)
        n = body.get("n", 1)
        if isinstance(n, bool) or not isinstance(n, int) or n < 1 or n > 4:
            return web.json_response(
                {"error": {"type": "invalid_request_error",
                           "message": "n: a whole number, 1 to 4"}}, status=400)
        seed = body.get("seed")
        if seed is None:
            seed = random.SystemRandom().randrange(0, 2 ** 31)
        size = body.get("size") or "1024x1024"
        background = body.get("background") or "auto"

        host = request.headers.get("Host") or "mock"
        scheme = ("https"
                  if (request.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                  else "http")
        base = f"{scheme}://{host}"
        data = []
        for i in range(n):
            name = secrets.token_hex(16) + ".png"
            state.image_files[name] = _MOCK_PNG
            item = {"revised_prompt": prompt, "seed": seed + i}
            if fmt == "url":
                item["url"] = f"{base}/v1/images/files/{name}"
            else:
                item["b64_json"] = base64.b64encode(_MOCK_PNG).decode("ascii")
            data.append(item)
        while len(state.image_files) > 16:      # the native keeps the newest only
            del state.image_files[next(iter(state.image_files))]
        return web.json_response({
            "created": int(time.time()), "data": data, "model": state.image_model,
            "output_format": "png", "size": size,
            "strata": {"seconds": 0.0, "backend": "mock"},
            "background": "transparent" if background == "transparent" else "opaque",
        })

    async def image_file(request: web.Request) -> web.Response:
        # No credential: the 32-hex name is the access (native parity).
        name = request.match_info["name"]
        png = state.image_files.get(name)
        if png is None:
            return web.json_response(
                {"error": {"message": "not found (the server keeps the newest "
                                      "images only)"}}, status=404)
        return web.Response(body=png,
                            headers={"Content-Type": "image/png",
                                     "Cache-Control": "private, max-age=86400"})

    # --- Test-local control API -----------------------------------------

    async def control_state(request: web.Request) -> web.Response:
        return web.json_response(state.snapshot())

    async def control_apply(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"error": "malformed JSON"}, status=400)
        action = body.get("action")
        try:
            async with model_lock:      # P0.5: swaps serialize under the lock
                _apply_action(state, action, body)
        except (KeyError, TypeError, ValueError) as exc:
            return web.json_response({"error": f"bad control: {exc}"}, status=400)
        return web.json_response({"ok": True, "state": state.snapshot()})

    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", v1_models)
    app.router.add_get("/models", v1_models)
    app.router.add_get("/v1/models/{model_id}", v1_model_one)
    app.router.add_get("/props", props)
    # P2.7: the native shared client defaults (the selected reasoning-effort
    # level the gateway catalog publishes). Empty by default, like the live
    # workers.
    app.router.add_get("/settings", settings)
    app.router.add_get("/status", status)
    app.router.add_get("/slots", slots)
    app.router.add_get("/metrics", metrics)
    app.router.add_post("/v1/chat/completions", completions)
    # P1.18: the native dialect routes. The /v1/v1/* pair are the native
    # V1_V1_ALIASES — an Anthropic client given ".../v1" as its base posts
    # /v1/v1/messages and /v1/v1/messages/count_tokens.
    app.router.add_post("/v1/responses", responses)
    app.router.add_post("/v1/messages", messages)
    app.router.add_post("/v1/v1/messages", messages)
    app.router.add_post("/v1/messages/count_tokens", count_tokens)
    app.router.add_post("/v1/v1/messages/count_tokens", count_tokens)
    app.router.add_post("/v1/images/generations", images)
    app.router.add_get("/v1/images/files/{name}", image_file)
    app.router.add_get("/__control", control_state)
    app.router.add_post("/__control", control_apply)
    return app


def _fragment_text(text: str, size: int = 8) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


def _fragment_arguments(arguments: str, size: int = 5) -> list[str]:
    return [arguments[i:i + size] for i in range(0, len(arguments), size)] or ["{}"]


def _mock_model(entry: dict) -> MockModel:
    """Build a MockModel from a control body entry.

    P2.7: the native ``/props`` evidence (``caps`` / ``chat_template``) passes
    through when present, so a test can swap the worker's loaded model WITH
    its template evidence — the replacement-without-stale-capabilities gate.
    """
    kwargs = {"id": entry["id"], "context": entry.get("context", 262144),
              "output": entry.get("output", 262136)}
    caps = entry.get("caps")
    if isinstance(caps, dict):
        kwargs["caps"] = caps
    template = entry.get("chat_template")
    if isinstance(template, str):
        kwargs["chat_template"] = template
    return MockModel(**kwargs)


def _apply_action(state: MockState, action: str, body: dict) -> None:
    if action == "set_models":
        entries = body.get("models")
        if not isinstance(entries, list):
            raise ValueError("models must be a list")
        state.models = [_mock_model(e) for e in entries]
    elif action == "add_model":
        state.models.append(_mock_model(body))
    elif action == "remove_model":
        state.models = [m for m in state.models if m.id != body["id"]]
    elif action == "rename_model":
        old, new = body["old"], body["new"]
        for m in state.models:
            if m.id == old:
                m.id = new
                break
        else:
            raise KeyError(old)
    elif action == "set_loaded":
        state.loaded = bool(body.get("loaded", True))
    elif action == "load_model":
        # P0.5: the worker loads a named model — the worker-swap gate. A known
        # id keeps its configured limits; an unknown id becomes the single
        # loaded model, exactly as a Strata load replaces the worker's model.
        # P2.7: ``caps``/``chat_template`` in the body attach the native
        # template evidence to a freshly loaded model.
        mid = body["model"]
        if not isinstance(mid, str) or not mid.strip():
            raise ValueError("model must be a non-empty string")
        mid = mid.strip()
        known = [m for m in state.models if m.id == mid]
        fresh: dict = {"id": mid}
        caps = body.get("caps")
        if isinstance(caps, dict):
            fresh["caps"] = caps
        template = body.get("chat_template")
        if isinstance(template, str):
            fresh["chat_template"] = template
        state.models = known or [_mock_model(fresh)]
        state.loaded = bool(body.get("loaded", True))
    elif action == "set_busy":
        state.busy = bool(body.get("busy", True))
        state.phase = body.get("phase", "generating")
        state.prompt_tokens = int(body.get("prompt_tokens", 0))
        state.generated = int(body.get("generated", 0))
    elif action == "set_unauthorized":
        state.unauthorized = bool(body.get("unauthorized", True))
    elif action == "set_shared_defaults":
        # P2.7: the worker's shared client defaults (native /settings) — the
        # currently selected reasoning-effort level the catalog publishes.
        defaults = body.get("defaults")
        if not isinstance(defaults, dict):
            raise ValueError("defaults must be an object")
        state.shared_defaults = dict(defaults)
    elif action == "set_image_model":
        # P1.18: give (or take away) the worker's image model — the two
        # workers with different capabilities the acceptance tests need.
        mid = body.get("model")
        state.image_model = mid if isinstance(mid, str) and mid.strip() else None
    elif action == "set_latency":
        state.latency_s = float(body.get("seconds", 0))
    elif action == "set_chunk_latency":
        state.chunk_latency_s = float(body.get("seconds", 0))
    elif action == "set_stall":
        state.stall = bool(body.get("stall", True))
    elif action == "set_disconnect_after":
        value = body.get("after")
        state.disconnect_after = None if value is None else int(value)
    elif action == "set_malformed":
        state.malformed = bool(body.get("malformed", True))
    elif action == "set_canned_reply":
        state.canned_reply = str(body.get("reply", "Mock reply."))
    elif action == "set_reasoning":
        state.reasoning = body.get("reasoning")
    elif action == "set_tool_mode":
        state.tool_mode = bool(body.get("tool_mode", True))
    elif action == "reset":
        state.request_log.clear()
        state.metrics_requests.clear()
    else:
        raise KeyError(action)


def make_state(**kwargs) -> MockState:
    return MockState(**kwargs)


def make_app(state: MockState | None = None, **kwargs) -> tuple[web.Application, MockState]:
    """Build a mock server app. ``state`` overrides keyword configuration."""
    state = state if state is not None else MockState(**kwargs)
    return _make_app(state), state


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a controllable mock Strata server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9101)
    parser.add_argument("--label", default="mock")
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--model", default="mock-model")
    parser.add_argument("--unloaded", action="store_true")
    args = parser.parse_args()
    state = MockState(label=args.label, api_key=args.api_key,
                      models=[MockModel(args.model)], loaded=not args.unloaded)
    app, _ = make_app(state)
    web.run_app(app, host=args.host, port=args.port, print=lambda *_: None)


if __name__ == "__main__":
    main()
