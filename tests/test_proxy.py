"""Proxy integration tests against in-process mock Strata servers.

Covers the plan's Phase 3 gates: routing by public ID with model-identity
translation, byte-level streaming passthrough (unicode, tool calls,
keep-alives, truncated streams, malformed lines), cancellation propagation,
structured errors, saturation, owner-key auth, and the read-only public
listener.
"""
import asyncio
import json

import aiohttp

from gateway.app import build_private_app, build_public_app
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from tests.conftest import start_app, start_mock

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
    registry = Registry(cfg, session)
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
        body = chat_body("alpha--qwen4-iq3-s", temperature=0.7, top_p=0.9,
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
        body = chat_body("alpha--qwen4-iq3-s", messages=messages,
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
        body = chat_body("alpha--qwen4-iq3-s", stream=True)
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
        body = chat_body("alpha--qwen4-iq3-s", stream=True)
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
        body = chat_body("alpha--qwen4-iq3-s", stream=True, tools=tools,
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
        body = chat_body("alpha--qwen4-iq3-s", stream=True)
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
        body = chat_body("alpha--qwen4-iq3-s", stream=True)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as resp:
                raw = await resp.text()
        assert "data: {oops" in raw            # byte-for-byte passthrough
        assert raw.rstrip().endswith("data: [DONE]")
    finally:
        await h.close()


# --- cancellation ----------------------------------------------------------

async def test_client_disconnect_propagates_to_backend(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True))
    try:
        body = chat_body("alpha--qwen4-iq3-s", stream=True)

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
                              json=chat_body("nope--x")) as resp:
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
                              json=chat_body("alpha--qwen4-iq3-s")) as resp:
                assert resp.status == 409
                assert (await resp.json())["error"]["code"] == "stale_identity"
    finally:
        await h.close()


async def test_unavailable_server_503(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        h.state.unauthorized = True
        await h.registry.probe_all()           # route drops out of traffic
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body("alpha--qwen4-iq3-s")) as resp:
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
                              json=chat_body("alpha--qwen4-iq3-s")) as resp:
                assert resp.status == 503
                assert (await resp.json())["error"]["code"] == "model_unloaded"
    finally:
        await h.close()


async def test_saturation_per_ip(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           stall=True),
                      max_streams_per_ip=1)
    try:
        body = chat_body("alpha--qwen4-iq3-s", stream=True)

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


async def test_body_too_large(make_config, monkeypatch):
    import gateway.proxy as proxy_mod
    monkeypatch.setattr(proxy_mod, "MAX_REQUEST_BYTES", 256)
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = chat_body("alpha--qwen4-iq3-s",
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
                              json=chat_body("alpha--qwen4-iq3-s")) as resp:
                assert resp.status == 401      # no key
                assert (await resp.json())["error"]["code"] == "unauthorized"
            async with s.post(h.origin + "/v1/chat/completions",
                              headers={"Authorization": "Bearer wrong"},
                              json=chat_body("alpha--qwen4-iq3-s")) as resp:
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
        assert [m["id"] for m in data] == ["alpha--qwen4-iq3-s"]
        assert data[0]["max_model_len"] == 131072
        assert data[0]["limit"]["output"] == 131064
        assert h.mock_origin not in text       # no addresses
        assert "test-owner-key" not in text    # no secrets
    finally:
        await h.close()


async def test_public_listener_is_read_only_and_anonymous(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        public_app = build_public_app(h.config, h.registry, h.metrics, h.proxy)
        runner, origin = await start_app(public_app)
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(origin + "/health") as resp:
                    assert resp.status == 200          # anonymous
                async with s.get(origin + "/v1/models") as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data["data"][0]["id"] == "alpha--qwen4-iq3-s"
                async with s.get(origin + "/public/overview") as resp:
                    text = await resp.text()
                    overview = json.loads(text)
                    assert overview["servers"][0]["health"] == "ready"
                    assert h.mock_origin not in text   # no addresses
                    assert "test-owner-key" not in text
                    assert "mock-0.1" not in text      # no engine versions
                async with s.post(origin + "/v1/chat/completions",
                                  json=chat_body("alpha--qwen4-iq3-s")) as resp:
                    assert resp.status == 404          # no generation route
        finally:
            await runner.cleanup()
    finally:
        await h.close()