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
- ``POST /__control`` -> ``{"action": ..., ...}`` changes behavior.

Run standalone:
    python -m gateway.mock_server --port 9101 --label mock-a [--api-key K]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

KEEPALIVE = ": keep-alive\n\n"


@dataclass
class MockModel:
    id: str
    context: int = 262144
    output: int = 262136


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
    api_key: str | None = None
    request_log: list[dict] = field(default_factory=list)
    metrics_requests: list[dict] = field(default_factory=list)
    engine_version: str = "mock-0.1"
    cancelled: bool = False             # a stalled generation saw its client leave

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
            "api_key": self.api_key,
            "requests": len(self.request_log),
            "metrics_requests": len(self.metrics_requests),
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


def _make_app(state: MockState) -> web.Application:
    app = web.Application()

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
                 "max_tokens", "reasoning", "reasoning_effort", "tool_choice",
                 "seed", "stop", "n", "presence_penalty", "frequency_penalty",
                 "logprobs", "top_logprobs", "response_format", "user"}
        state.request_log.append({
            "time": time.time(),
            "method": request.method,
            "path": request.path,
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
        model = state.loaded_model
        return web.json_response({
            "status": "ok",
            "max_context": model.context if model else 0,
            "model": model.id if model else None,
            "family": "mock",
            "images": False,
            "api_key": state.api_key is not None,
            "image_generation": False,
            "loaded": state.loaded,
            "service": "strata",
        })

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
                    "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                })
        return {"object": "list", "data": data}

    async def v1_models(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        return web.json_response(models_payload())

    async def v1_model_one(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        wanted = request.match_info["model_id"]
        for entry in models_payload()["data"]:
            if entry["id"] == wanted:
                return web.json_response(entry)
        return web.json_response({"error": {"message": f"unknown model {wanted}",
                                            "type": "invalid_request_error"}}, status=404)

    async def props(request: web.Request) -> web.Response:
        log_request(request)
        if not authed(request):
            return unauthorized_response()
        model = state.loaded_model
        return web.json_response({
            "default_generation_settings": {
                "n_ctx": model.context if model else 0,
                "params": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "n_predict": -1},
            },
            "total_slots": 1,
            "model_alias": model.id if model else None,
            "chat_template": "{mock chat template}",
        })

    async def status(request: web.Request) -> web.Response:
        log_request(request)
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
        model = state.loaded_model
        if model is None:
            return web.json_response({"error": {"message": "model is not loaded",
                                                "type": "server_error",
                                                "code": "model_unloaded"}}, status=503)

        prompt_n = _estimate_prompt_tokens(body)
        stream = bool(body.get("stream"))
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
                await response.write((line + "\n\n").encode("utf-8"))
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
                    await response.write(KEEPALIVE.encode("utf-8"))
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
                await response.write(b"data: {oops\n\n")
                sent += 1

            # The role chunk is its own SSE line, exactly as the real server
            # sends it (verified in fixtures/mf/completion_stream.json).
            await response.write(
                (chunk({"role": "assistant", "content": ""}) + "\n\n").encode("utf-8"))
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
            await response.write(b"data: [DONE]\n\n")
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
        return web.json_response({
            "id": completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model.id,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": usage,
            "timings": timings,
        })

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
            _apply_action(state, action, body)
        except (KeyError, TypeError, ValueError) as exc:
            return web.json_response({"error": f"bad control: {exc}"}, status=400)
        return web.json_response({"ok": True, "state": state.snapshot()})

    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", v1_models)
    app.router.add_get("/models", v1_models)
    app.router.add_get("/v1/models/{model_id}", v1_model_one)
    app.router.add_get("/props", props)
    app.router.add_get("/status", status)
    app.router.add_get("/slots", slots)
    app.router.add_get("/metrics", metrics)
    app.router.add_post("/v1/chat/completions", completions)
    app.router.add_get("/__control", control_state)
    app.router.add_post("/__control", control_apply)
    return app


def _fragment_text(text: str, size: int = 8) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]


def _fragment_arguments(arguments: str, size: int = 5) -> list[str]:
    return [arguments[i:i + size] for i in range(0, len(arguments), size)] or ["{}"]


def _apply_action(state: MockState, action: str, body: dict) -> None:
    if action == "set_models":
        entries = body.get("models")
        if not isinstance(entries, list):
            raise ValueError("models must be a list")
        state.models = [MockModel(id=e["id"], context=e.get("context", 262144),
                                  output=e.get("output", 262136)) for e in entries]
    elif action == "add_model":
        state.models.append(MockModel(id=body["id"], context=body.get("context", 262144),
                                      output=body.get("output", 262136)))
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
    elif action == "set_busy":
        state.busy = bool(body.get("busy", True))
        state.phase = body.get("phase", "generating")
        state.prompt_tokens = int(body.get("prompt_tokens", 0))
        state.generated = int(body.get("generated", 0))
    elif action == "set_unauthorized":
        state.unauthorized = bool(body.get("unauthorized", True))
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
