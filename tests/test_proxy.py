"""Proxy integration tests against in-process mock Strata servers.

Covers the plan's Phase 3 gates: routing by public ID with model-identity
translation, byte-level streaming passthrough (unicode, tool calls,
keep-alives, truncated streams, malformed lines), cancellation propagation,
structured errors, saturation, owner-key auth, and the read-only public
listener.

Review items: P0.5 opt-in worker identity check at dispatch (the worker's
loaded model is proven under its model-change lock before any token);
P1.1 complete HTTP reads (fragmented JSON, oversized backend
responses, large valid responses, cancellation); P1.2 SSE framing across
arbitrary chunk boundaries (split UTF-8, split terminal markers, literal
[DONE] in content, tool calls, reasoning, usage); P1.3 rotation revokes
in-flight privileged streams while unrelated reloads preserve them; P2.4
backend credential semantics (own key vs anonymous vs owner key).
"""
import asyncio
import json
import time

import aiohttp

from gateway.app import build_private_app, build_public_app
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from gateway.state import RuntimeState
from tests.conftest import ID_SECRET, pid, start_app, start_mock, start_mock_on_port

AUTH = {"Authorization": "Bearer test-owner-key"}


class Harness:
    """A started gateway (private listener) in front of one mock backend."""

    def __init__(self, **handles):
        self.__dict__.update(handles)

    async def close(self):
        for runner in (self.gateway_runner, self.mock_runner):
            await runner.cleanup()
        await self.registry.stop()
        await self.metrics.stop()
        await self.session.close()


async def gateway(make_config, servers, mock_state=None, **overrides):
    """Start one mock Strata server plus a gateway private app in front of it.

    A server entry with ``"origin": "{mock}"`` is resolved to the mock's origin.
    """
    mock_state = mock_state if mock_state is not None else MockState(
        label="mock", models=[MockModel("qwen4-iq3-s", context=131072, output=131064)])
    mock_runner, mock_origin, state = await start_mock(mock_state)
    resolved = []
    for server in servers:
        server = dict(server)
        if server.get("origin") == "{mock}":
            server["origin"] = mock_origin
        resolved.append(server)
    cfg = make_config(resolved, **overrides)
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    app = build_private_app(cfg, registry, metrics, session, proxy)
    gateway_runner, origin = await start_app(app, handler_cancellation=True)
    return Harness(gateway_runner=gateway_runner, origin=origin,
                   mock_runner=mock_runner, mock_origin=mock_origin,
                   state=state, config=cfg, session=session,
                   registry=registry, metrics=metrics, proxy=proxy)


def chat_body(model, **extra):
    body = {"model": model, "messages": [{"role": "user", "content": "hello"}]}
    body.update(extra)
    return body


# --- routing and identity translation ------------------------------------

async def test_routes_public_id_and_translates_only_model_identity(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), temperature=0.7, top_p=0.9,
                         max_tokens=64, reasoning_effort="low",
                         strata_mcp=True,
                         x_custom={"keep": True})
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 200
                data = await resp.json()
        assert data["choices"][0]["message"]["content"] == "Mock reply."
        entries = [r for r in h.state.request_log if r["method"] == "POST"]
        assert len(entries) == 1               # dispatched once, never replayed
        entry = entries[0]
        assert entry["model"] == "qwen4-iq3-s"  # backend id, not the public id
        assert entry["temperature"] == 0.7      # sampling settings untouched
        assert entry["messages"] == body["messages"]
        assert entry["extra"]["strata_mcp"] is True
        assert entry["extra"]["x_custom"] == {"keep": True}
    finally:
        await h.close()


async def test_multimodal_and_unknown_fields_pass_through(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url",
             "image_url": {"url": "data:image/png;base64,QUJD"}}]}]
        body = chat_body(pid("alpha", "qwen4-iq3-s"), messages=messages,
                         response_format={"type": "json_object"},
                         future_option={"nested": [1, 2, 3]})
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 200
        entry = h.state.request_log[-1]
        assert entry["messages"] == messages
        assert entry["extra"]["future_option"] == {"nested": [1, 2, 3]}
    finally:
        await h.close()


# --- streaming passthrough -------------------------------------------------

async def test_streaming_passthrough_fidelity(make_config):
    reply = "Ünïcödé 🚀 reply with a long tail so it fragments into many chunks."
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=reply))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "text/event-stream"
                raw = await resp.text()

        assert raw.count("[DONE]") == 1
        assert raw.rstrip().endswith("data: [DONE]")
        contents, models, finish, saw_usage = [], set(), None, False
        for line in raw.splitlines():
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            chunk = json.loads(line[len("data: "):])
            choice = chunk["choices"][0]
            if isinstance(choice["delta"].get("content"), str):
                contents.append(choice["delta"]["content"])
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
            if "usage" in chunk:
                saw_usage = True
            models.add(chunk.get("model"))
        assert "".join(contents) == reply      # unicode survives byte passthrough
        assert models == {"qwen4-iq3-s"}       # backend identity, translated
        assert finish == "stop"
        assert saw_usage
    finally:
        await h.close()


async def test_keepalive_comments_pass_through(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           latency_s=0.7))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()
        assert ": keep-alive" in raw           # queued/waiting comments survive
        assert raw.rstrip().endswith("data: [DONE]")
    finally:
        await h.close()


async def test_tool_call_streaming(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        tools = [{"type": "function",
                  "function": {"name": "get_weather",
                               "parameters": {"type": "object",
                                              "properties": {"city": {"type": "string"}}}}}]
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True, tools=tools,
                         tool_choice="auto")
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()

        first = None
        fragments = []
        finish = None
        for line in raw.splitlines():
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            chunk = json.loads(line[len("data: "):])
            choice = chunk["choices"][0]
            calls = choice["delta"].get("tool_calls")
            if calls:
                call = calls[0]
                if "id" in call:
                    first = call
                if "function" in call and "arguments" in call["function"]:
                    fragments.append(call["function"]["arguments"])
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]

        assert first is not None
        assert first["type"] == "function"
        assert first["function"]["name"] == "get_weather"
        assert first["function"]["arguments"] == ""
        assert "".join(fragments) == '{"city": "Paris"}'
        assert finish == "tool_calls"
        assert h.state.request_log[-1]["tools"] == ["get_weather"]
    finally:
        await h.close()


async def test_truncated_stream_reports_interruption_no_false_success(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           disconnect_after=1))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()
        assert "[DONE]" not in raw             # no false success marker
        assert "interrupted" in raw            # reported as an interruption
    finally:
        await h.close()


async def test_malformed_backend_line_passes_through(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           malformed=True))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()
        assert "data: {oops" in raw            # byte-for-byte passthrough
        assert raw.rstrip().endswith("data: [DONE]")
    finally:
        await h.close()


# --- prefill freeze and mid-stream pause (stall/resume regression) ----------
#
# Investigation (31 December 2026): the "mid-generation pause" observed
# through the gateway is the worker's own thinking/prefill freeze, faithfully
# mirrored — not a gateway-induced stall. These tests pin the streaming
# contract so a future change cannot reintroduce a stall:
#   * a long worker prefill (``latency_s``) is mirrored, not timed out;
#   * the idle deadline resets on EVERY chunk (proxy.py ``_forward_stream``),
#     so a slow-but-alive stream survives to its terminal marker;
#   * a genuinely idle stream (inter-chunk gap above the idle deadline) is
#     interrupted honestly, never given a false success marker.


async def test_prefill_freeze_is_mirrored_not_stalled(make_config):
    """A long worker prefill (keep-alive comments before the first token) is
    mirrored byte-for-byte: the gateway neither times out nor drops the
    stream, and the full contract survives — content intact, terminal marker
    present, request dispatched exactly once (never replayed).
    """
    reply = "prefill freeze reply with a long tail so it fragments into chunks."
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=reply,
                                           latency_s=1.5))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"] == "text/event-stream"
                raw = await resp.text()
        assert ": keep-alive" in raw               # prefill wait comments survive
        assert raw.rstrip().endswith("data: [DONE]")
        assert "gateway: stream interrupted" not in raw
        contents = []
        for line in raw.splitlines():
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            chunk = json.loads(line[len("data: "):])
            delta = chunk["choices"][0]["delta"]
            if isinstance(delta.get("content"), str):
                contents.append(delta["content"])
        assert "".join(contents) == reply          # content intact after the freeze
        posts = [r for r in h.state.request_log if r["method"] == "POST"]
        assert len(posts) == 1                     # dispatched once, never replayed
    finally:
        await h.close()


async def test_mid_generation_pause_resumes_in_order(make_config):
    """A thinking pause between chunks (``chunk_latency_s``) is mirrored: every
    chunk arrives in order, the idle deadline resets on each chunk so the slow
    stream is not cut, and the stream reaches its terminal marker without an
    interruption comment.
    """
    reply = "a pause mid generation must resume in order with no lost bytes."
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=reply,
                                           chunk_latency_s=0.25))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 200
                raw = await resp.text()
        assert raw.rstrip().endswith("data: [DONE]")
        assert "gateway: stream interrupted" not in raw
        contents = []
        for line in raw.splitlines():
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            chunk = json.loads(line[len("data: "):])
            delta = chunk["choices"][0]["delta"]
            if isinstance(delta.get("content"), str):
                contents.append(delta["content"])
        assert "".join(contents) == reply          # pause dropped or reordered nothing
    finally:
        await h.close()


async def test_idle_deadline_resets_on_each_chunk(make_config, monkeypatch):
    """The idle deadline resets to IDLE_TIMEOUT_S on every chunk read
    (proxy.py ``_forward_stream``). A stream whose inter-chunk gap stays below
    the deadline survives to its terminal marker; one whose gap exceeds it is
    interrupted honestly with no false success marker. This is the invariant
    that lets a slow-but-alive worker stream through the gateway — without the
    per-chunk reset the idle bound would stay at FIRST_TOKEN_TIMEOUT_S and a
    stalled worker would hold the slot for 30 minutes.
    """
    import gateway.proxy as proxy_mod
    monkeypatch.setattr(proxy_mod, "IDLE_TIMEOUT_S", 0.5)

    # Gap below the idle deadline: the stream survives to the terminal marker.
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           chunk_latency_s=0.15))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()
        assert raw.rstrip().endswith("data: [DONE]")
        assert "gateway: stream interrupted" not in raw
    finally:
        await h.close()

    # Gap above the idle deadline: the stream is interrupted, no false success.
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           chunk_latency_s=1.2))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()
        assert "gateway: stream interrupted" in raw
        assert not raw.rstrip().endswith("data: [DONE]")
    finally:
        await h.close()


async def test_gateway_stream_timing_overhead_bounded(make_config):
    """The gateway adds no measurable per-stream latency (deterministic timing
    invariant).

    Reading the SAME mock stream directly vs through the gateway stays within a
    conservative bound on TTFT and total duration. The mock sends chunks with a
    known ``chunk_latency_s``; the assertion is a conservative upper bound (not
    an exact timing match), so it is non-flaky on CI wall-clock noise but tight
    enough to catch a blocking operation in the hot path. This is the
    deterministic counterpart the live parity benchmark records but cannot
    assert. No prompts, secrets or addresses appear in the assertion."""
    reply = " ".join(f"tok{i}" for i in range(40))
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=reply,
                                           chunk_latency_s=0.05))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)

        async def timed_read(url, payload, headers):
            """Read one SSE stream, returning (ttft, total, text)."""
            t0 = time.monotonic()
            ttft = None
            parts = []
            async with aiohttp.ClientSession() as s:
                async with s.post(url, headers=headers, json=payload) as resp:
                    assert resp.status == 200
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        if ttft is None:
                            ttft = time.monotonic() - t0
                        parts.append(chunk)
                    total = time.monotonic() - t0
            return ttft, total, b"".join(parts).decode("utf-8", "replace")

        # Direct: read the mock stream straight from the worker (the mock needs
        # no auth by default). Gateway: read the identical stream through it.
        d_ttft, d_total, d_text = await timed_read(
            h.mock_origin + "/v1/chat/completions",
            {**body, "model": "qwen4-iq3-s"}, {})
        g_ttft, g_total, g_text = await timed_read(
            h.origin + "/v1/chat/completions", body, AUTH)

        assert d_ttft is not None and g_ttft is not None
        # Conservative bounds: the gateway must not add a large fixed delay.
        assert g_ttft <= d_ttft + 1.5, \
            f"gateway TTFT {g_ttft:.3f}s vs direct {d_ttft:.3f}s"
        assert g_total <= d_total + 1.5, \
            f"gateway total {g_total:.3f}s vs direct {d_total:.3f}s"
        # Both streams complete with the terminal marker; no gateway interrupt.
        assert d_text.rstrip().endswith("data: [DONE]")
        assert g_text.rstrip().endswith("data: [DONE]")
        assert "gateway: stream interrupted" not in g_text
    finally:
        await h.close()


# --- cancellation ----------------------------------------------------------

async def test_client_disconnect_propagates_to_backend(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True))
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)

        async def stream_request():
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions",
                                  headers=AUTH, json=body) as resp:
                    await resp.text()

        task = asyncio.create_task(stream_request())
        await asyncio.sleep(0.3)
        assert h.proxy.active_streams() == 1   # stream is in flight
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        await asyncio.sleep(1.0)               # poll cadence detects the disconnect
        assert h.state.cancelled is True       # backend saw its client leave
        assert h.proxy.active_streams() == 0   # slot released
    finally:
        await h.close()


# --- structured errors -------------------------------------------------------

async def test_missing_model_400(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json={"messages": []}) as resp:
                assert resp.status == 400
                assert (await resp.json())["error"]["code"] == "missing_model"
    finally:
        await h.close()


async def test_malformed_json_400(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              data=b"not json") as resp:
                assert resp.status == 400
                assert (await resp.json())["error"]["code"] == "malformed_request"
    finally:
        await h.close()


async def test_unknown_model_404(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("nope", "x"))) as resp:
                assert resp.status == 404
                assert (await resp.json())["error"]["code"] == "unknown_model"
    finally:
        await h.close()


async def test_stale_identity_409(make_config):
    h = await gateway(make_config,
                      [{"name": "alpha", "origin": "{mock}",
                        "expected_model": "some-other-model"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 409
                assert (await resp.json())["error"]["code"] == "stale_identity"
    finally:
        await h.close()


# --- P0.5: opt-in worker identity check at dispatch ------------------------

async def control(mock_origin: str, action: str, **body) -> dict:
    """Drive the mock's test-local control API (its model-change lock)."""
    async with aiohttp.ClientSession() as s:
        async with s.post(mock_origin + "/__control",
                          json={"action": action, **body}) as resp:
            assert resp.status == 200
            return await resp.json()


async def _wait_for_route(registry, public: str, timeout: float = 5.0) -> None:
    """Wait until a discovery refresh publishes ``public`` (P0.5 refresh)."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if public in registry.snapshot().routes:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{public!r} never appeared in the registry snapshot")


async def test_expected_model_worker_check_rejects_stale_load(make_config):
    """P0.5 acceptance: discover A, load B before dispatch -> the worker
    check refuses with 409 BEFORE any token; zero generations reach the
    worker; the mismatch triggers a discovery refresh; the stale id leaves
    the published world; swapping back to A restores service."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}", "expected_model": "model-a"}],
        mock_state=MockState(label="mock", models=[MockModel("model-a")]))
    try:
        assert pid("alpha", "model-a") in h.registry.snapshot().routes   # discovered A

        # The worker loads B before dispatch (through its model-change lock).
        await control(h.mock_origin, "load_model", model="model-b")
        h.state.request_log.clear()

        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-a"))) as resp:
                assert resp.status == 409
                err = (await resp.json())["error"]
            assert err["code"] == "stale_identity"
            assert "model-b" in err["message"]        # the worker's real load

        # Zero generation on B: no completion ever reached the worker; the
        # only backend call was the identity probe itself.
        paths = [e["path"] for e in h.state.request_log]
        assert "/v1/chat/completions" not in paths
        assert paths.count("/health") == 1

        # Discovery refreshed: the snapshot now carries the worker's model.
        await _wait_for_route(h.registry, pid("alpha", "model-b"))

        # The stale id is gone from the published world; the new id is stale
        # against the server's expectation until A comes back.
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-a"))) as resp:
                assert resp.status == 404               # no longer published
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-b"))) as resp:
                assert resp.status == 409               # pinned to A, serves B
                assert (await resp.json())["error"]["code"] == "stale_identity"

        # Swap back to A and rediscover: service resumes and generates again.
        await control(h.mock_origin, "load_model", model="model-a")
        await h.registry.probe_all()
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-a"))) as resp:
                assert resp.status == 200
        assert any(e["path"] == "/v1/chat/completions"
                   for e in h.state.request_log)
    finally:
        await h.close()


async def test_worker_check_skipped_without_expected_model(make_config):
    """P0.5: a server WITHOUT expected_model is dispatched with no worker
    identity probe — unchanged direct client behavior. The gateway never
    calls /health for it (discovery uses /v1/models and /status)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        h.state.request_log.clear()
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200
        paths = [e["path"] for e in h.state.request_log]
        assert paths.count("/v1/chat/completions") == 1
        assert "/health" not in paths
    finally:
        await h.close()


async def test_expected_model_unloaded_worker_is_stale(make_config):
    """P0.5: an expected_model worker reporting no loaded model is stale —
    409 before any token, never a guess at the previous identity."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}", "expected_model": "qwen4-iq3-s"}])
    try:
        await control(h.mock_origin, "set_loaded", loaded=False)
        h.state.request_log.clear()
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 409
                assert (await resp.json())["error"]["code"] == "stale_identity"
        paths = [e["path"] for e in h.state.request_log]
        assert "/v1/chat/completions" not in paths      # zero generation
    finally:
        await h.close()


async def test_expected_model_probe_failure_is_unverified(make_config):
    """P0.5: when the identity probe itself fails (the worker answers 401),
    identity is unproven — 503 ``identity_unverified``, never a silent pass,
    and no generation."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}", "expected_model": "qwen4-iq3-s"}])
    try:
        h.state.unauthorized = True                     # every backend call 401s
        h.state.request_log.clear()
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 503
                assert (await resp.json())["error"]["code"] == "identity_unverified"
        paths = [e["path"] for e in h.state.request_log]
        assert "/v1/chat/completions" not in paths
    finally:
        await h.close()


async def test_expected_model_swap_during_check_fails_closed(make_config):
    """P0.5 reviewer reproduction: the identity probe answers A while the
    worker gate stays open, the worker loads B inside the check window, and
    the probe result is returned late. The pre-dispatch gate passes, but the
    generation's own reported identity is model-b: the guarded request fails
    closed with 409 stale_identity instead of a silent 200 on the wrong
    model, and discovery refresh republishes the worker's real load."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}", "expected_model": "model-a"}],
        mock_state=MockState(label="mock", models=[MockModel("model-a"),
                                                   MockModel("model-b")]))
    try:
        assert pid("alpha", "model-a") in h.registry.snapshot().routes

        real_verify = h.registry.verify_worker_model

        async def interleaved(server, expected):
            outcome = await real_verify(server, expected)   # worker still A
            await control(h.mock_origin, "load_model", model="model-b")
            return outcome                                  # report A: gate passes

        h.registry.verify_worker_model = interleaved
        h.state.request_log.clear()

        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-a"))) as resp:
                assert resp.status == 409
                err = (await resp.json())["error"]
            assert err["code"] == "stale_identity"
            assert "model-b" in err["message"]        # the worker's real load

        # The worker gate stayed open: the generation DID run on B, but no
        # success reached the client — the reported identity failed closed.
        paths = [e["path"] for e in h.state.request_log]
        assert paths.count("/v1/chat/completions") == 1
        assert paths.count("/health") == 1

        # Discovery refresh republishes the worker's real load.
        await _wait_for_route(h.registry, pid("alpha", "model-b"))
    finally:
        await h.close()


async def test_expected_model_stream_swap_during_check_fails_closed(make_config):
    """P0.5 reviewer reproduction on a streaming request: the same late swap
    fails closed BEFORE the stream is committed — the client gets the
    structured 409, never an SSE success on the wrong model."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}", "expected_model": "model-a"}],
        mock_state=MockState(label="mock", models=[MockModel("model-a"),
                                                   MockModel("model-b")]))
    try:
        real_verify = h.registry.verify_worker_model

        async def interleaved(server, expected):
            outcome = await real_verify(server, expected)
            await control(h.mock_origin, "load_model", model="model-b")
            return outcome

        h.registry.verify_worker_model = interleaved
        h.state.request_log.clear()

        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-a"),
                                             stream=True)) as resp:
                assert resp.status == 409
                err = (await resp.json())["error"]
                assert err["code"] == "stale_identity"
                content_type = resp.headers.get("Content-Type", "")
                assert "text/event-stream" not in content_type
    finally:
        await h.close()


async def test_unavailable_server_503(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        h.state.unauthorized = True
        await h.registry.probe_all()           # route drops out of traffic
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 503
                assert (await resp.json())["error"]["code"] == "server_unavailable"
    finally:
        await h.close()


async def test_backend_error_keeps_status_and_details(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        h.state.loaded = False                 # stale route; backend now 503s
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 503
                assert (await resp.json())["error"]["code"] == "model_unloaded"
    finally:
        await h.close()


async def test_saturation_per_ip(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True),
                      max_streams_per_client_per_server=1)
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)

        async def stream_request():
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions",
                                  headers=AUTH, json=body) as resp:
                    await resp.text()

        first = asyncio.create_task(stream_request())
        await asyncio.sleep(0.3)

        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 429
                assert "Retry-After" in resp.headers

        first.cancel()
        try:
            await first
        except (asyncio.CancelledError, Exception):
            pass
        await asyncio.sleep(1.0)
        assert h.proxy.active_streams() == 0
        h.state.stall = False
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 200      # slot released, capacity restored
    finally:
        await h.close()


async def test_zero_stream_limit_delegates_concurrency_to_worker(make_config):
    """A zero gateway per-client/per-server limit keeps accounting but does not
    reject concurrent inference streams; Strata Serve owns admission in this
    mode. Counts release on completion; cancellation release is covered by the
    in-flight tests below."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      max_streams_per_client_per_server=0)
    try:
        for _ in range(32):
            h.proxy._acquire_stream_slot("client", "alpha")
        assert h.proxy.active_streams() == 32
        for _ in range(32):
            h.proxy._release_stream_slot("client", "alpha")
        assert h.proxy.active_streams() == 0
    finally:
        await h.close()


async def test_stream_limit_is_per_client_per_server(make_config):
    """Owner decision (25 December 2026): the cap applies per client identity
    PER resolved backend server. One client may exhaust its bucket on Server A
    while Server B still admits it — including when both servers serve the
    SAME model (independent buckets). Each bucket then exhausts independently."""
    h = await gateway(make_config,
                      [{"name": "alpha", "origin": "{mock}"},
                       {"name": "beta", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True),
                      max_streams_per_client_per_server=1)
    try:
        alpha_body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        beta_body = chat_body(pid("beta", "qwen4-iq3-s"), stream=True)

        async def stream_request(body):
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions",
                                  headers=AUTH, json=body) as resp:
                    await resp.text()

        # One stalled stream holds alpha's single slot.
        alpha_hold = asyncio.create_task(stream_request(alpha_body))
        await asyncio.sleep(0.3)
        # The SAME client with the SAME model on a DIFFERENT server: an
        # independent bucket admits it (an aggregate cap would refuse here).
        beta_hold = asyncio.create_task(stream_request(beta_body))
        await asyncio.sleep(0.3)
        assert h.proxy.active_streams() == 2      # both streams in flight
        assert len(h.proxy._streams) == 2         # two independent buckets

        async with aiohttp.ClientSession() as s:
            # alpha's bucket is exhausted -> 429 with Retry-After.
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=alpha_body) as resp:
                assert resp.status == 429
                assert "Retry-After" in resp.headers
            # beta's bucket is exhausted too -> 429.
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=beta_body) as resp:
                assert resp.status == 429

        alpha_hold.cancel()
        beta_hold.cancel()
        await asyncio.gather(alpha_hold, beta_hold, return_exceptions=True)
        await asyncio.sleep(1.5)      # disconnect detection drains the slots
        assert h.proxy.active_streams() == 0
        assert h.proxy._streams == {}
    finally:
        await h.close()


async def test_models_on_one_server_share_the_stream_bucket(make_config):
    """All models on ONE server share that server's bucket: a client at the
    limit on one model is refused on a different model of the same server."""
    h = await gateway(make_config,
                      [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s"),
                                                   MockModel("qwen4-iq3-t")],
                                           stall=True),
                      max_streams_per_client_per_server=2)
    try:
        s_body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)
        t_body = chat_body(pid("alpha", "qwen4-iq3-t"), stream=True)

        async def stream_request(body):
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions",
                                  headers=AUTH, json=body) as resp:
                    await resp.text()

        first = asyncio.create_task(stream_request(s_body))
        second = asyncio.create_task(stream_request(s_body))
        await asyncio.sleep(0.3)
        assert h.proxy.active_streams() == 2      # the server bucket is full

        async with aiohttp.ClientSession() as s:
            # A DIFFERENT model on the SAME server: shared bucket -> 429.
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=t_body) as resp:
                assert resp.status == 429
                assert "Retry-After" in resp.headers

        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        await asyncio.sleep(1.5)
        assert h.proxy.active_streams() == 0
    finally:
        await h.close()


async def test_stream_limit_hot_reload_applies_to_new_admissions(make_config):
    """The scalar hot-applies through BOTH names: an in-flight stream keeps
    its admitted slot across a reload, and the next admission is judged
    against the new value (canonical key, then the legacy alias)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True),
                      max_streams_per_client_per_server=2)
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True)

        async def stream_request():
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions",
                                  headers=AUTH, json=body) as resp:
                    await resp.text()

        first = asyncio.create_task(stream_request())
        await asyncio.sleep(0.3)
        assert h.proxy.active_streams() == 1          # stream is in flight

        # Lower the cap via the CANONICAL key: the in-flight stream keeps its
        # admitted slot; the next admission is judged against the new scalar.
        h.proxy.apply_config(make_config(
            [{"name": "alpha", "origin": h.mock_origin}],
            max_streams_per_client_per_server=1))
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                assert resp.status == 429              # count 1 >= new limit 1

        # Raise it via the LEGACY alias: the same client is admitted again and
        # the in-flight stream still survives.
        h.proxy.apply_config(make_config(
            [{"name": "alpha", "origin": h.mock_origin}],
            max_streams_per_ip=4))                     # legacy alias
        second = asyncio.create_task(stream_request())
        await asyncio.sleep(0.3)
        assert h.proxy.active_streams() == 2
        assert not first.done()                        # survived both reloads

        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        await asyncio.sleep(1.5)
        assert h.proxy.active_streams() == 0
    finally:
        await h.close()


async def test_body_too_large(make_config, monkeypatch):
    import gateway.proxy as proxy_mod
    monkeypatch.setattr(proxy_mod, "MAX_REQUEST_BYTES", 256)
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = chat_body(pid("alpha", "qwen4-iq3-s"),
                         messages=[{"role": "user", "content": "x" * 1000}])
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 413
                assert (await resp.json())["error"]["code"] == "body_too_large"
    finally:
        await h.close()


# --- auth, models endpoint, public listener ----------------------------------

async def test_owner_key_required_on_private_listener(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/health") as resp:
                assert resp.status == 200      # liveness stays open
            async with s.post(h.origin + "/v1/chat/completions",
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 401      # no key
                assert (await resp.json())["error"]["code"] == "unauthorized"
            async with s.post(h.origin + "/v1/chat/completions",
                              headers={"Authorization": "Bearer wrong"},
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 401      # wrong key
            async with s.get(h.origin + "/v1/models",
                             headers=AUTH) as resp:
                assert resp.status == 200      # correct key
    finally:
        await h.close()


async def test_models_endpoint_lists_public_ids(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                assert resp.status == 200
                text = await resp.text()
                data = json.loads(text)["data"]
        # Owner decision (21 December 2026): the catalog advertises the
        # readable public ID ``{model}-{server}-{computed-id}`` by default;
        # the opaque token stays the routing-key suffix (both route).
        assert [m["id"] for m in data] == ["qwen4-iq3-s-alpha-"
                                           + pid("alpha", "qwen4-iq3-s")[2:]]
        assert data[0]["max_model_len"] == 131072
        assert data[0]["limit"]["output"] == 131064
        assert h.mock_origin not in text       # no addresses
        assert "test-owner-key" not in text    # no secrets
    finally:
        await h.close()


async def test_models_catalog_survives_outage_and_republishes_after_restart(
        make_config):
    """GET /v1/models across an A -> B worker restart (private listener):
    the catalog keeps the last-known model through the outage, one coalesced
    refresh after the restart publishes the new model and drops the old one
    from list, detail and admission — and a catalog read never probes the
    worker itself. Owner-key auth on the private listener is unchanged."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("model-a")]))
    probe_calls = {"n": 0}
    real_probe = h.registry._probe_server

    async def counting(server):
        probe_calls["n"] += 1
        return await real_probe(server)

    h.registry._probe_server = counting

    def has(data, model):
        suffix = pid("alpha", model)[len("m_"):]
        return any(entry["id"].endswith(suffix) for entry in data)

    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                assert resp.status == 200
                data = (await resp.json())["data"]
            assert has(data, "model-a") and not has(data, "model-b")
            # The private catalog never serves anonymous clients.
            async with s.get(h.origin + "/v1/models") as resp:
                assert resp.status == 401

            # The worker restarts on the SAME origin with model B loaded.
            port = int(h.mock_origin.rsplit(":", 1)[1])
            await h.mock_runner.cleanup()
            h.mock_runner, _origin, _st = await start_mock_on_port(
                MockState(label="alpha", models=[MockModel("model-b")]), port)

            # Through the outage the catalog keeps the last-known model...
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                data = (await resp.json())["data"]
            assert has(data, "model-a")
            assert probe_calls["n"] == 0       # ... and the READ never probes

            # ... and one refresh after the restart publishes model B
            # everywhere: list, detail and admission agree; A is gone.
            await h.registry.refresh("alpha")
            assert probe_calls["n"] == 1       # exactly one probe, no storm
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                data = (await resp.json())["data"]
            assert has(data, "model-b") and not has(data, "model-a")
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "model-a"),
                             headers=AUTH) as resp:
                assert resp.status == 404      # stale detail never survives
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "model-b"),
                             headers=AUTH) as resp:
                assert resp.status == 200
            assert probe_calls["n"] == 1       # reads never probe
    finally:
        await h.close()


async def test_public_listener_is_read_only_and_anonymous(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        # P1.7 follow-up: public monitoring enabled for this listener so the
        # anonymous monitoring surface is live (disabled has its own tests).
        runtime = RuntimeState()
        runtime.allow_public_monitoring = True
        public_app = build_public_app(h.config, h.registry, h.metrics, h.proxy,
                                      state=runtime)
        runner, origin = await start_app(public_app)
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(origin + "/health") as resp:
                    assert resp.status == 200          # anonymous
                async with s.get(origin + "/v1/models") as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    # Owner decision (21 December 2026): the readable public
                    # ID is advertised by default on every surface.
                    assert data["data"][0]["id"].endswith(pid("alpha", "qwen4-iq3-s")[2:])
                async with s.get(origin + "/public/overview") as resp:
                    text = await resp.text()
                    overview = json.loads(text)
                    assert overview["servers"][0]["health"] == "ready"
                    assert h.mock_origin not in text   # no addresses
                    assert "test-owner-key" not in text
                    assert "mock-0.1" not in text      # no engine versions
                async with s.post(origin + "/v1/chat/completions",
                                  json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                    assert resp.status == 404          # no generation route
        finally:
            await runner.cleanup()
    finally:
        await h.close()


# --- complete HTTP reads (P1.1) -----------------------------------------------

async def test_fragmented_plain_json_reassembled(make_config):
    """A backend delivering one JSON document split across many transport
    writes must be read to EOF and reassembled before parsing (P1.1)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           write_chunk_size=7))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200
                data = await resp.json()
        assert data["choices"][0]["message"]["content"] == "Mock reply."
        assert data["usage"]["prompt_tokens"] >= 1
    finally:
        await h.close()


async def test_backend_response_too_large_reports_502_and_recovers(make_config,
                                                                   monkeypatch):
    """An oversized backend response is reported under the cumulative bound
    and does not corrupt the pool: the next request succeeds (P1.1)."""
    import gateway.proxy as proxy_mod
    monkeypatch.setattr(proxy_mod, "MAX_REQUEST_BYTES", 8192)
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply="x" * 40000))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 502
                assert (await resp.json())["error"]["code"] == "response_too_large"
            h.state.canned_reply = "ok"      # same connection pool, small reply
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200
                assert (await resp.json())["choices"][0]["message"]["content"] == "ok"
    finally:
        await h.close()


async def test_large_valid_backend_response_passes_with_cleanup(make_config):
    """A 2 MiB legitimate response passes under the default bound and leaves
    no tracked state behind (P1.1, P2.3)."""
    big = "y" * (2 * 1024 * 1024)
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=big))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200
                data = await resp.json()
        assert data["choices"][0]["message"]["content"] == big
        assert h.proxy.active_streams() == 0      # slot released
        assert h.proxy._stream_keys == {}         # no stale key tracking
        posts = [r for r in h.state.request_log if r["method"] == "POST"]
        assert len(posts) == 1                    # dispatched once
    finally:
        await h.close()


async def test_concurrent_large_requests_complete_and_clean_up(make_config):
    """Two 1 MiB responses in flight together complete and leave no tracked
    state behind (P2.3 concurrent large requests and cleanup)."""
    big = "z" * (1024 * 1024)
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=big))
    try:
        async def one():
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                                  json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert len(data["choices"][0]["message"]["content"]) == len(big)

        await asyncio.gather(one(), one())
        assert h.proxy.active_streams() == 0
        assert h.proxy._stream_keys == {}
    finally:
        await h.close()


async def test_client_disconnect_cancels_plain_generation(make_config):
    """A client that leaves a non-streaming generation cancels the backend
    request; it is never replayed (P1.1 cancellation)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True))
    try:
        async def plain_request():
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                                  json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                    return await resp.text()

        task = asyncio.create_task(plain_request())
        await asyncio.sleep(0.4)          # request reaches the stalled backend
        task.cancel()                     # the client leaves
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        await asyncio.sleep(1.0)          # poll cadence detects the disconnect
        assert h.state.cancelled is True  # backend saw its client leave
        posts = [r for r in h.state.request_log
                 if r["path"] == "/v1/chat/completions"]
        assert len(posts) == 1            # dispatched once, never replayed
        assert h.proxy.active_streams() == 0
        h.state.stall = False             # capacity restored after cancellation
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200
    finally:
        await h.close()


# --- SSE framing across arbitrary chunk boundaries (P1.2) ----------------------

def _sse_data_lines(raw: str) -> list[str]:
    return [line for line in raw.splitlines() if line.startswith("data: ")]


def _sse_payload(line: str) -> dict:
    return json.loads(line[len("data: "):])


def _sse_content(data_lines: list[str]) -> str:
    parts = []
    for line in data_lines:
        if line == "data: [DONE]":
            continue
        delta = _sse_payload(line)["choices"][0].get("delta") or {}
        if isinstance(delta.get("content"), str):
            parts.append(delta["content"])
    return "".join(parts)


async def test_stream_fidelity_under_byte_split_writes(make_config):
    """Splitting every SSE event across single-byte writes must not change
    the forwarded stream: exact content across mid-UTF-8 boundaries, one
    terminal marker, one usage block, no replay (P1.2)."""
    reply = "Ünïcode — 日本語 🎛 mixed"
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply=reply,
                                           write_chunk_size=1))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"),
                                             stream=True)) as resp:
                assert resp.status == 200
                raw = await resp.text()
        data_lines = _sse_data_lines(raw)
        done = [l for l in data_lines if l == "data: [DONE]"]
        assert len(done) == 1                       # terminal marker exactly once
        assert _sse_content(data_lines) == reply    # split UTF-8 intact
        usage = [l for l in data_lines if l != "data: [DONE]"
                 and "usage" in _sse_payload(l)]
        assert len(usage) == 1                      # usage rides one chunk
        assert _sse_payload(usage[0])["choices"][0]["finish_reason"] == "stop"
    finally:
        await h.close()


async def test_literal_done_marker_in_content_is_not_terminal(make_config):
    """The literal text [DONE] inside generated content must not end the
    stream; only a bare ``data: [DONE]`` line does (P1.2)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           canned_reply="before [DONE] after",
                                           write_chunk_size=1))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"),
                                             stream=True)) as resp:
                raw = await resp.text()
        data_lines = _sse_data_lines(raw)
        done = [l for l in data_lines if l == "data: [DONE]"]
        assert len(done) == 1                       # exactly the real marker
        assert _sse_content(data_lines) == "before [DONE] after"
        finishes = [_sse_payload(l)["choices"][0]["finish_reason"]
                    for l in data_lines if l != "data: [DONE]"]
        assert finishes[-1] == "stop"               # the stream ran to completion
    finally:
        await h.close()


async def test_tool_call_stream_under_byte_split(make_config):
    """Fragmented tool-call arguments reassemble exactly when every write
    is split at byte boundaries (P1.2)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           tool_mode=True,
                                           write_chunk_size=1))
    try:
        tools_def = [{"type": "function",
                      "function": {"name": "mock_tool",
                                   "parameters": {"properties": {
                                       "city": {"type": "string"}}}}}]
        body = chat_body(pid("alpha", "qwen4-iq3-s"), stream=True, tools=tools_def)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=body) as resp:
                raw = await resp.text()
        data_lines = _sse_data_lines(raw)
        arguments = []
        names = []
        for line in data_lines:
            if line == "data: [DONE]":
                continue
            for call in (_sse_payload(line)["choices"][0].get("delta") or {}
                         ).get("tool_calls", []):
                fn = call.get("function") or {}
                if fn.get("name"):
                    names.append(fn["name"])
                if fn.get("arguments"):
                    arguments.append(fn["arguments"])
        assert names[:1] == ["mock_tool"]
        assert "".join(arguments) == '{"city": "Paris"}'
        done = [l for l in data_lines if l == "data: [DONE]"]
        assert len(done) == 1
    finally:
        await h.close()


async def test_reasoning_and_usage_under_byte_split(make_config):
    """Reasoning content and the usage block survive byte-split writes
    intact, each exactly once (P1.2)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           reasoning="think step by step",
                                           write_chunk_size=1))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"),
                                             stream=True)) as resp:
                raw = await resp.text()
        data_lines = _sse_data_lines(raw)
        reasoning = []
        for line in data_lines:
            if line == "data: [DONE]":
                continue
            delta = _sse_payload(line)["choices"][0].get("delta") or {}
            if isinstance(delta.get("reasoning_content"), str):
                reasoning.append(delta["reasoning_content"])
        assert "".join(reasoning) == "think step by step "
        usage = [l for l in data_lines if l != "data: [DONE]"
                 and "usage" in _sse_payload(l)]
        assert len(usage) == 1
        assert _sse_payload(usage[0])["usage"]["completion_tokens"] >= 1
        done = [l for l in data_lines if l == "data: [DONE]"]
        assert len(done) == 1
    finally:
        await h.close()


# --- backend credential semantics (P2.4) ---------------------------------------

async def test_backend_key_is_sent_not_the_owner_key(make_config):
    """A server entry with its own key sends exactly that key upstream —
    never the owner key (P2.4 distinct keys)."""
    h = await gateway(make_config,
                      [{"name": "alpha", "origin": "{mock}",
                        "api_key": "backend-secret"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           api_key="backend-secret"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200      # the backend accepted its own key
        entry = [r for r in h.state.request_log if r["method"] == "POST"][-1]
        assert entry["authorization"] == "Bearer backend-secret"
        assert "test-owner-key" not in entry["authorization"]
    finally:
        await h.close()


async def test_omitted_backend_key_means_anonymous(make_config):
    """An omitted (or empty) backend key sends no Authorization header at
    all — the request is anonymous (P2.4)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200      # anonymous backend accepts
        entry = [r for r in h.state.request_log if r["method"] == "POST"][-1]
        assert entry["authorization"] is None  # no header sent, not the owner key
    finally:
        await h.close()


# --- key rotation vs in-flight streams (P1.3) -----------------------------------

async def test_rotation_revokes_inflight_streams_unrelated_reload_preserves(make_config):
    """Key rotation cancels privileged streams admitted with the old key;
    an unrelated reload leaves them running (P1.3)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True))
    try:
        async def stream_request():
            async with aiohttp.ClientSession() as s:
                async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                                  json=chat_body(pid("alpha", "qwen4-iq3-s"),
                                                 stream=True)) as resp:
                    return await resp.text()

        task = asyncio.create_task(stream_request())
        await asyncio.sleep(0.4)
        assert h.proxy.active_streams() == 1          # stream is in flight

        # Unrelated reload (same owner key, different limit): it survives.
        h.proxy.apply_config(make_config(
            [{"name": "alpha", "origin": h.mock_origin}],
            max_streams_per_client_per_server=8))
        await asyncio.sleep(0.2)
        assert not task.done()
        assert h.proxy.active_streams() == 1

        # Rotation: the old-key stream is revoked immediately.
        h.proxy.apply_config(make_config(
            [{"name": "alpha", "origin": h.mock_origin}],
            api_key="rotated-key"))
        await asyncio.sleep(0.5)
        assert task.done()                            # cancelled, not left hanging
        assert h.proxy.active_streams() == 0          # slot released
    finally:
        await h.close()
