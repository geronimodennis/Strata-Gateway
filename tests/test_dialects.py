"""P1.18 native inference routes: every dialect through the gateway.

Chat Completions (the existing suite), Responses, Messages, token counting,
model detail, conditional image generation and file retrieval — each verified
against the native wire contract the mock mirrors (serve/server.py,
serve/responses.py, serve/images.py): dialect payloads, event order, terminal
events, model-identity translation, the P0.5 guard's scope (generation routes
only — the native check_model covers exactly chat/messages/responses), error
shapes, the /v1/v1/* aliases and the credential channels the native accepts.
"""
import asyncio
import json

import aiohttp

from gateway.app import build_private_app, build_single_port_app
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import IMAGE_FILE_NAME, Proxy, new_session
from gateway.registry import Registry
from tests.conftest import ID_SECRET, pid, start_app, start_mock

AUTH = {"Authorization": "Bearer test-owner-key"}
XKEY = {"x-api-key": "test-owner-key"}


class Harness:
    def __init__(self, **handles):
        self.__dict__.update(handles)

    async def close(self):
        for runner in (self.gateway_runner, self.mock_runner):
            if runner is not None:
                await runner.cleanup()
        await self.registry.stop()
        await self.metrics.stop()
        await self.session.close()


async def gateway(make_config, servers, mock_state=None, single_port=False,
                  **overrides):
    """Start a mock Strata server plus a gateway (private or single-port)."""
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
    if single_port:
        app = build_single_port_app(cfg, registry, metrics, session, proxy)
    else:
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


def entry_by_token(data, server, model):
    """Locate one catalog entry by its opaque token suffix.

    Owner decision (21 December 2026): the readable public model ID
    ``{model}-{server}-{computed-id}`` is advertised by default and ends
    with the FULL computed token (the ``m_`` prefix stripped), so the
    opaque ``pid(server, model)`` token is still the routing key.
    """
    suffix = pid(server, model)[len("m_"):]
    return next(entry for entry in data if entry["id"].endswith(suffix))


# --- P1.17 catalog: capabilities, model detail -----------------------------

async def test_catalog_publishes_verified_capabilities(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha", models=[
                          MockModel("vision-model", vision=True)],
                          image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                assert resp.status == 200
                data = (await resp.json())["data"]
        chat = entry_by_token(data, "alpha", "vision-model")
        assert chat["capabilities"] == {
            "input_modalities": ["text", "image"],   # verified from the worker
            "output_modalities": ["text"],
            "vision": True,
            "image_generation": False,
            "tool_calling": None,                    # unknown: never guessed
            "reasoning": None,
            "reasoning_effort": None,                # no native template evidence
        }
        image = entry_by_token(data, "alpha", "qwen-image-2.1-turbo")
        assert image["capabilities"]["output_modalities"] == ["image"]
        assert image["capabilities"]["image_generation"] is True
        assert image["capabilities"]["vision"] is False
    finally:
        await h.close()


async def test_model_detail_serves_the_catalog_entry(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                listed = (await resp.json())["data"][0]
            async with s.get(h.origin + "/v1/models/" + listed["id"],
                             headers=AUTH) as resp:
                assert resp.status == 200
                detail = await resp.json()
            async with s.get(h.origin + "/v1/models/does-not-exist",
                             headers=AUTH) as resp:
                assert resp.status == 404
                err = (await resp.json())["error"]
        assert detail == listed                      # same sanitized entry
        assert err["code"] == "model_not_found"
        assert err["param"] == "model"
    finally:
        await h.close()


async def test_model_detail_resolves_aliases(make_config):
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}",
          "models": [{"id": "qwen4-iq3-s", "alias": "fast"}]}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/fast", headers=AUTH) as resp:
                assert resp.status == 200
                detail = await resp.json()
            for key in ("fast", detail["id"], pid("alpha", "qwen4-iq3-s")):
                async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                                  json={"model": key, "messages": [
                                      {"role": "user", "content": "test"}]}) as response:
                    assert response.status == 200
        assert [r["model"] for r in h.state.request_log
                if r["method"] == "POST"] == ["qwen4-iq3-s"] * 3
        # The alias resolves to the same route; the catalog advertises the
        # readable public ID (owner decision, 21 December 2026) whose suffix
        # is the opaque token.
        assert detail["id"].endswith(pid("alpha", "qwen4-iq3-s")[len("m_"):])
    finally:
        await h.close()


async def test_declared_capabilities_fill_gaps(make_config):
    # P2.7: the config declares what the worker does not report over HTTP;
    # verified fields are never overwritten, unknown stays unknown.
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}",
          "capabilities": {"tools": True, "reasoning": False}}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s"),
                             headers=AUTH) as resp:
                assert resp.status == 200
                caps = (await resp.json())["capabilities"]
        assert caps["tool_calling"] is True          # declared: fills the gap
        assert caps["reasoning"] is False            # declared: fills the gap
        assert caps["vision"] is False               # verified: no image input
        assert caps["input_modalities"] == ["text"]  # verified, untouched
    finally:
        await h.close()


# --- P1.13 revision: native pass-through catalog (21 December 2026) ---------
#
# Native Strata is the source of truth for model metadata: the catalog
# publishes each worker's OWN /v1/models entry (sanitized server-side at
# discovery) with only the gateway-required overrides — the readable public
# ``id`` (owner decision, 21 December 2026; the opaque token stays the
# routing-key suffix) and the client display ``name`` — plus the verified
# capabilities block. Nothing is reconstructed or fabricated.

async def test_catalog_preserves_native_metadata(make_config):
    """Every native property, nested object, value and type passes through
    untouched; only ``id`` (opaque), ``name``/``display_name`` (display label)
    and ``capabilities`` (extension) differ from the worker's own entry."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}"}],
        mock_state=MockState(label="alpha", models=[MockModel(
            "qwen4-iq3-s", context=131072, output=131064,
            extra={"description": "native description",
                   "quantization": "Q4_K_M",
                   "meta": {"n_ctx": 131072,
                            "llamaswap": {"max_output_tokens": 131064},
                            "extra_note": 7}})]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.mock_origin + "/v1/models") as resp:
                native = (await resp.json())["data"][0]
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                entry = (await resp.json())["data"][0]
        # Exactly the gateway-required additions; nothing else appears.
        assert set(entry) == set(native) | {"name", "display_name", "capabilities",
                                            "max_output_tokens", "top_provider"}
        # Owner decision (21 December 2026): the readable public ID is
        # advertised by default; the opaque token stays the routing-key
        # suffix (the m_ prefix is stripped, never duplicated).
        assert entry["id"] == "qwen4-iq3-s-alpha-" + pid("alpha", "qwen4-iq3-s")[2:]
        # No native ``name`` and no config label: the safe native id is the
        # display label (the raw id is its only model name); the approved
        # worker display name is appended so every model-worker combination
        # is distinct.
        assert entry["name"] == entry["display_name"] == "qwen4-iq3-s (alpha)"
        for key, value in native.items():
            if key in ("id", "created"):
                continue                       # overridden / clock-sensitive
            assert entry[key] == value, f"{key} diverged from the native entry"
        assert isinstance(entry["created"], int)
        # Capabilities mirror the native architecture, verified only.
        assert entry["capabilities"]["input_modalities"] == ["text"]
        assert entry["capabilities"]["tool_calling"] is None
        # Unknown capabilities stay absent in the OpenRouter vocabulary too;
        # the output limit mirrors the native entry's own value under both
        # the flat alias and OpenRouter's ``top_provider`` shape.
        assert "supported_parameters" not in entry
        assert "reasoning" not in entry
        assert entry["max_output_tokens"] == 131064
        assert entry["top_provider"] == {"max_completion_tokens": 131064}
    finally:
        await h.close()


async def test_catalog_sanitizes_infrastructure_in_native_metadata(make_config):
    """Native metadata is sanitized server-side at discovery: filesystem
    paths and upstream addresses inside a native entry never reach a client;
    ordinary values pass through untouched."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}"}],
        mock_state=MockState(label="alpha", models=[MockModel(
            "qwen4-iq3-s",
            extra={"model_path": "D:\\Development\\Models\\qwen4.gguf",
                   "source": "http://100.78.86.28:8081/models/qwen4.gguf",
                   "note": "kept as-is"})]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                text = await resp.text()
                entry = json.loads(text)["data"][0]
        assert "D:\\Development" not in text      # no filesystem paths
        assert "100.78.86.28" not in text         # no addresses
        assert "qwen4.gguf" not in text           # no raw path fragments
        assert entry["note"] == "kept as-is"      # ordinary value untouched
        assert entry["name"] == "qwen4-iq3-s (alpha)"
    finally:
        await h.close()


async def test_native_name_field_becomes_the_display_label(make_config):
    """When the native model object reports its own ``name``, that value is
    the client display label (native Strata is the source of truth) with the
    worker display name appended; the readable public ID is composed from the
    sanitized native name (owner decision, 21 December 2026) and the opaque
    token stays the routing-key suffix."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}"}],
        mock_state=MockState(label="alpha", models=[MockModel(
            "qwen4-iq3-s", extra={"name": "Qwen4 IQ3 XXS 262K"})]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                entry = (await resp.json())["data"][0]
        assert entry["id"] == ("qwen4-iq3-xxs-262k-alpha-"
                               + pid("alpha", "qwen4-iq3-s")[len("m_"):])
        assert entry["name"] == "Qwen4 IQ3 XXS 262K (alpha)"
        assert entry["display_name"] == "Qwen4 IQ3 XXS 262K (alpha)"
        assert "qwen4-iq3-s" not in json.dumps(entry)         # raw id unpublished
    finally:
        await h.close()


async def test_config_display_name_takes_precedence_and_safety(make_config):
    """An explicitly approved ``display_name`` is the client label and takes
    precedence over the native name. A label that carries infrastructure
    itself never becomes a public label — it falls back to the safe native
    label with a local warning (owner directive)."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}",
          "models": [{"id": "qwen4-iq3-s", "display_name": "Lab Qwen4"},
                     {"id": "second", "display_name": "10.0.0.5:8081"}]}],
        mock_state=MockState(label="alpha", models=[
            MockModel("qwen4-iq3-s", extra={"name": "Native Name"}),
            MockModel("second")]),
    )
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                data = (await resp.json())["data"]
        first = entry_by_token(data, "alpha", "qwen4-iq3-s")
        assert first["name"] == "Lab Qwen4 (alpha)"   # approved label wins
        assert first["display_name"] == "Lab Qwen4 (alpha)"
        second = entry_by_token(data, "alpha", "second")
        assert second["name"] == "second (alpha)"     # unsafe label -> native id
        assert second["display_name"] == "second (alpha)"
        assert "10.0.0.5" not in json.dumps(data)    # never published
        # Owner decision (21 December 2026): the readable ID's model component
        # comes from NATIVE metadata — the native name when reported, else the
        # safe native id — never the config label, never the raw backend id.
        assert first["id"] == "native-name-alpha-" + pid("alpha", "qwen4-iq3-s")[2:]
        assert second["id"] == "second-alpha-" + pid("alpha", "second")[2:]
    finally:
        await h.close()


async def test_infrastructure_native_id_falls_back_to_opaque(make_config):
    """A native model id that carries an upstream address itself never becomes
    a client label: the opaque public ID stands in and the raw id is never
    published (P0.6/P1.13). The raw id still routes upstream."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}"}],
        mock_state=MockState(label="alpha",
                             models=[MockModel("100.78.86.28:8081")]),
    )
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                text = await resp.text()
        assert "100.78.86.28" not in text
        entry = json.loads(text)["data"][0]
        # Owner decision (21 December 2026): with no readable model component
        # (the native id carries an address itself), the readable ID is the
        # server component plus the full computed token — the address never
        # leaks into the identifier.
        assert entry["id"] == "alpha-" + pid("alpha", "100.78.86.28:8081")[2:]
        # The display label falls back to the opaque public ID with the
        # worker display name appended.
        assert entry["name"] == pid("alpha", "100.78.86.28:8081") + " (alpha)"
        assert entry["display_name"] == entry["name"]
    finally:
        await h.close()


# --- Readable public IDs in generation (owner decision, 21 December 2026) ----

async def test_generation_accepts_readable_ids_and_routes_the_native_model(
        make_config):
    """The generation endpoints accept the readable public ID: the gateway
    translates to the worker's NATIVE model id upstream (the readable parts
    are never forwarded), the opaque id routes identically — the same route,
    the same upstream identity — and the detail endpoint resolves both."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        readable = ("qwen4-iq3-s-alpha-"
                    + pid("alpha", "qwen4-iq3-s")[len("m_"):])
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(readable)) as resp:
                assert resp.status == 200
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "qwen4-iq3-s"))) as resp:
                assert resp.status == 200
            # The detail endpoint resolves the readable ID to the catalog entry.
            async with s.get(h.origin + "/v1/models/" + readable,
                             headers=AUTH) as resp:
                assert resp.status == 200
                detail = await resp.json()
        assert detail["id"] == readable
        # Both generation requests arrived upstream with the NATIVE model id.
        entries = [r for r in h.state.request_log if r["method"] == "POST"]
        assert len(entries) == 2
        assert all(e["model"] == "qwen4-iq3-s" for e in entries)
    finally:
        await h.close()


# --- P1.18 Responses dialect -------------------------------------------------

async def test_responses_translates_model_and_passes_options(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"), "input": "hello there",
                "temperature": 0.5, "max_output_tokens": 64,
                "reasoning": {"effort": "low"},
                "x_custom": {"keep": True}}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/responses", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                data = await resp.json()
        assert data["object"] == "response"
        assert data["status"] == "completed"
        assert data["output"][0]["content"][0]["text"] == "Mock reply."
        entries = [r for r in h.state.request_log if r["method"] == "POST"]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["path"] == "/v1/responses"
        assert entry["model"] == "qwen4-iq3-s"       # backend id, not public id
        assert entry["temperature"] == 0.5
        assert entry["extra"]["x_custom"] == {"keep": True}
        assert entry["extra"]["reasoning"] == {"effort": "low"}
    finally:
        await h.close()


async def test_responses_streaming_keeps_event_order_and_terminal(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"), "input": "hello",
                "stream": True}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/responses", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                assert resp.headers["Content-Type"].startswith("text/event-stream")
                text = await resp.text()
        events = []
        for block in text.split("\n\n"):
            for line in block.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[len("data: "):]))
        kinds = [e["type"] for e in events]
        assert kinds[0] == "response.created"
        assert kinds[1] == "response.in_progress"
        assert "response.output_item.added" in kinds
        assert "response.output_text.delta" in kinds
        assert kinds[-1] == "response.completed"     # terminal, no interrupt
        assert "gateway: stream interrupted" not in text
        assert [e["sequence_number"] for e in events] == list(range(len(events)))
        assert events[-1]["response"]["status"] == "completed"
        assert events[-1]["response"]["usage"]["total_tokens"] > 0
    finally:
        await h.close()


# --- P1.18 Messages dialect --------------------------------------------------

async def test_messages_nonstreaming(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 64, "temperature": 0.3,
                "system": "be kind",
                "x_custom": {"keep": True}}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/messages", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                data = await resp.json()
        assert data["type"] == "message"
        assert data["role"] == "assistant"
        assert data["content"][0]["text"] == "Mock reply."
        assert data["stop_reason"] == "end_turn"
        entries = [r for r in h.state.request_log if r["method"] == "POST"]
        entry = entries[0]
        assert entry["path"] == "/v1/messages"
        assert entry["model"] == "qwen4-iq3-s"       # translated identity only
        assert entry["temperature"] == 0.3
        assert entry["extra"]["x_custom"] == {"keep": True}
        assert entry["extra"]["system"] == "be kind"
    finally:
        await h.close()


async def test_messages_streaming_event_order_and_terminal(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 64, "stream": True}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/messages", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                text = await resp.text()
        names = []
        for block in text.split("\n\n"):
            for line in block.splitlines():
                if line.startswith("event: "):
                    names.append(line[len("event: "):].strip())
        assert names == ["message_start", "content_block_start",
                         "content_block_delta", "content_block_stop",
                         "message_delta", "message_stop"]
        assert "gateway: stream interrupted" not in text
        assert "[DONE]" not in text                  # the native sends none
    finally:
        await h.close()


async def test_messages_streaming_pause_is_mirrored(make_config):
    """A thinking pause between Messages events (``chunk_latency_s``) is
    mirrored: the named-event order is preserved, the dialect's own terminal
    ``message_stop`` arrives, and no interruption comment is injected. The
    Messages dialect terminates differently from chat (no ``data: [DONE]``),
    so the stall/resume regression is verified per dialect.
    """
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="m",
                                           models=[MockModel("qwen4-iq3-s")],
                                           chunk_latency_s=0.25))
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "hello"}],
                "stream": True}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/messages", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                text = await resp.text()
        names = []
        for block in text.split("\n\n"):
            for line in block.splitlines():
                if line.startswith("event: "):
                    names.append(line[len("event: "):].strip())
        assert names == ["message_start", "content_block_start",
                         "content_block_delta", "content_block_stop",
                         "message_delta", "message_stop"]
        assert "gateway: stream interrupted" not in text
        assert "[DONE]" not in text                  # the native sends none
    finally:
        await h.close()


async def test_v1_v1_aliases_route_like_the_canonical_routes(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/v1/messages", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user", "content": "hi"}],
                                    "max_tokens": 32}) as resp:
                assert resp.status == 200
                assert (await resp.json())["type"] == "message"
            async with s.post(h.origin + "/v1/v1/messages/count_tokens", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user", "content": "hi"}]}) as resp:
                assert resp.status == 200
                assert "input_tokens" in (await resp.json())
    finally:
        await h.close()


# --- P1.18 token counting: no identity guard (native parity) ------------------

async def test_count_tokens_forwards_and_never_streams(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "count me"}],
                "stream": True}                      # ignored by the native
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/messages/count_tokens", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                assert "text/event-stream" not in resp.headers.get("Content-Type", "")
                data = await resp.json()
        assert data["input_tokens"] > 0
        entries = [r for r in h.state.request_log if r["method"] == "POST"]
        entry = entries[0]
        assert entry["path"] == "/v1/messages/count_tokens"
        assert entry["model"] == "qwen4-iq3-s"
    finally:
        await h.close()


async def test_count_tokens_skips_the_identity_guard(make_config):
    # The native never check_models count_tokens: the count reflects whatever
    # model is loaded. A guarded server whose cached route does not match the
    # expected model goes stale for chat (409) while token counting still
    # answers (200) — the P0.5 guard covers generation only.
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}", "expected_model": "model-a"}],
        mock_state=MockState(label="alpha", models=[MockModel("model-b")]))
    try:
        assert pid("alpha", "model-b") in h.registry.snapshot().routes
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/chat/completions", headers=AUTH,
                              json=chat_body(pid("alpha", "model-b"))) as resp:
                assert resp.status == 409            # guarded: stale identity
            async with s.post(h.origin + "/v1/messages/count_tokens", headers=AUTH,
                              json={"model": pid("alpha", "model-b"),
                                    "messages": [{"role": "user", "content": "x"}]}) as resp:
                assert resp.status == 200            # unguarded: counts anyway
                assert "input_tokens" in (await resp.json())
    finally:
        await h.close()


async def control(origin, action, **kwargs):
    payload = {"action": action, **kwargs}
    async with aiohttp.ClientSession() as s:
        async with s.post(origin + "/__control", json=payload) as resp:
            assert resp.status == 200
            return await resp.json()


# --- P1.18 conditional images and file retrieval -----------------------------

async def test_images_forward_rewrite_urls_and_serve_files(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(
                          label="alpha", models=[MockModel("qwen4-iq3-s")],
                          image_model="qwen-image-2.1-turbo"))
    try:
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "prompt": "a red cube", "response_format": "url", "n": 2,
                "seed": 7}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json=body) as resp:
                assert resp.status == 200
                data = await resp.json()
            # The gateway rewrote every file URL to its own origin (the client
            # can only reach the gateway), and the worker got the request.
            for item in data["data"]:
                assert item["url"].startswith(h.origin)
                assert "/v1/images/files/" in item["url"]
            assert data["model"] == "qwen-image-2.1-turbo"
            entry = [r for r in h.state.request_log
                     if r["method"] == "POST" and r["path"] == "/v1/images/generations"][0]
            assert entry["model"] == "qwen4-iq3-s"   # identity translated
            # File retrieval through the gateway: the name is the access.
            for item in data["data"]:
                path = item["url"][len(h.origin):]
                async with s.get(h.origin + path, headers=AUTH) as file_resp:
                    assert file_resp.status == 200
                    assert file_resp.headers["Content-Type"] == "image/png"
                    assert file_resp.headers["Cache-Control"] == "private, max-age=86400"
                    body = await file_resp.read()
                    assert body[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        await h.close()


async def test_images_b64_mode_has_no_urls(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "a blue sphere", "seed": 3}) as resp:
                assert resp.status == 200
                data = await resp.json()
        item = data["data"][0]
        assert "url" not in item
        assert item["b64_json"]
        assert item["seed"] == 3
    finally:
        await h.close()


async def test_images_require_the_named_workers_capability(make_config):
    # Two workers, different capabilities: the named model picks the worker —
    # never an arbitrary one, and never a silent fallback.
    runner_a, origin_a, st_a = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")],
                  image_model="qwen-image-2.1-turbo"))
    runner_b, origin_b, st_b = await start_mock(
        MockState(label="beta", models=[MockModel("model-b")]))
    try:
        cfg = make_config([{"name": "alpha", "origin": origin_a},
                           {"name": "beta", "origin": origin_b}])
        session = new_session()
        registry = Registry(cfg, session, id_secret=ID_SECRET)
        await registry.probe_all()
        metrics = MetricsCollector(cfg, registry, session)
        proxy = Proxy(cfg, registry, session)
        app = build_private_app(cfg, registry, metrics, session, proxy)
        gw_runner, gw_origin = await start_app(app, handler_cancellation=True)
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(gw_origin + "/v1/images/generations", headers=AUTH,
                                  json={"model": pid("beta", "model-b"),
                                        "prompt": "x"}) as resp:
                    assert resp.status == 404        # beta has no image model
                    err = (await resp.json())["error"]
                assert err["code"] == "images_not_set_up"
                async with s.post(gw_origin + "/v1/images/generations", headers=AUTH,
                                  json={"model": pid("alpha", "model-a"),
                                        "prompt": "x"}) as resp:
                    assert resp.status == 200        # alpha serves images
        finally:
            await gw_runner.cleanup()
            await registry.stop()
            await metrics.stop()
            await session.close()
    finally:
        await runner_a.cleanup()
        await runner_b.cleanup()


async def test_images_reject_malformed_requests(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"prompt": "no model here"}) as resp:
                assert resp.status == 400            # the gateway needs a model
                assert (await resp.json())["error"]["code"] == "missing_model"
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": ""}) as resp:
                assert resp.status == 400            # the worker's own check
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": "m_x", "prompt": "x"}) as resp:
                assert resp.status == 404            # unknown public id
                assert (await resp.json())["error"]["code"] == "unknown_model"
    finally:
        await h.close()


async def test_image_files_reject_unknown_names(make_config):
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/images/files/" + "a" * 32 + ".png",
                             headers=AUTH) as resp:
                assert resp.status == 404            # never served by it
                assert "error" in (await resp.json())
            async with s.get(h.origin + "/v1/images/files/not-a-name.png",
                             headers=AUTH) as resp:
                assert resp.status == 404            # the native name pattern
    finally:
        await h.close()


async def test_image_file_urls_follow_the_trust_rule(make_config):
    # The rewritten URL's scheme is HTTPS only when a trusted (loopback)
    # ingress says so — a direct peer's self-asserted X-Forwarded-Proto does
    # not count (P0.4/P1.7). In tests the peer IS loopback, so both directions
    # are observable: the host is always the one the client addressed us with.
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations",
                              headers={**AUTH, "Host": "gateway.example",
                                       "X-Forwarded-Proto": "https"},
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "x", "response_format": "url"}) as resp:
                data = await resp.json()
            assert data["data"][0]["url"].startswith("https://gateway.example")
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "x", "response_format": "url"}) as resp:
                data = await resp.json()
            assert data["data"][0]["url"].startswith("http://127.0.0.1:")
    finally:
        await h.close()


async def test_image_handles_never_collide(make_config):
    """P1.18 reviewer reproduction: two workers answering the SAME file name
    each get their own opaque handle. The old basename-keyed map let the second
    record overwrite the first's entry, so the first response's rewritten URL
    silently served the second worker's image. Handles are unique per record
    and bound to the producing worker's opaque revision and name."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        h1 = h.proxy._record_image_file("same.png", "alpha")
        h2 = h.proxy._record_image_file("same.png", "beta")
        assert h1 != h2                          # distinct handles, no collision
        assert IMAGE_FILE_NAME.match(h1)         # native name shape
        assert IMAGE_FILE_NAME.match(h2)
        a1, a2 = h.proxy._image_files[h1], h.proxy._image_files[h2]
        assert (a1.server, a1.name) == ("alpha", "same.png")
        assert (a2.server, a2.name) == ("beta", "same.png")
        # Bound to the opaque worker revision: the configured alpha worker
        # carries a w_ token; an unknown name carries none.
        assert a1.rev is not None and a1.rev.startswith("w_")
        assert a2.rev is None
        # No raw origin survives in the routing metadata.
        for artifact in (a1, a2):
            assert not hasattr(artifact, "origin")
    finally:
        await h.close()


async def test_image_handle_is_opaque_and_serves_its_own_worker(make_config):
    """The generation response carries a fresh opaque handle (never the worker's
    own name), bound to the producing worker's opaque revision; retrieval
    streams that worker's CURRENT bytes through the gateway (P1.18
    transparent proxy)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "x", "response_format": "url"}) as resp:
                data = await resp.json()
            url = data["data"][0]["url"]
            handle = url.rsplit("/", 1)[-1]
            assert IMAGE_FILE_NAME.match(handle)          # opaque 32-hex .png
            assert url.startswith(h.origin)               # rewritten to the gateway
            artifact = h.proxy._image_files.get(handle)
            assert artifact is not None                   # recorded under the handle
            assert artifact.server == "alpha"
            assert artifact.rev == h.proxy._registry.public_server_revision("alpha")
            assert artifact.name != handle                # bound to the worker's own name
            async with s.get(url, headers=AUTH) as file_resp:
                assert file_resp.status == 200
                body = await file_resp.read()
                assert body[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        await h.close()


async def test_image_handle_expires_past_retention_window(make_config, monkeypatch):
    """A handle past the worker's retention window is gone (P1.18): retrieval
    404s even though the gateway could still ask the worker."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "x", "response_format": "url"}) as resp:
                data = await resp.json()
            url = data["data"][0]["url"]
        monkeypatch.setattr("gateway.proxy.IMAGE_FILE_TTL_S", 0.05)
        await asyncio.sleep(0.1)
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=AUTH) as resp:
                assert resp.status == 404
                assert "error" in (await resp.json())
    finally:
        await h.close()


async def test_image_handle_bound_to_worker_revision(make_config):
    """A handle is tied to the producing worker's opaque revision token.
    Replacing the same-name backend with a different origin changes the
    revision, invalidating the old handle — it never silently serves through
    the replacement (P1.18)."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h.origin + "/v1/images/generations", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "x", "response_format": "url"}) as resp:
                data = await resp.json()
            url = data["data"][0]["url"]
        # A second, different backend takes over the same server name.
        runner, replacement_origin, _state = await start_mock(
            MockState(label="alpha-replacement", models=[MockModel("qwen4-iq3-s")],
                      image_model="qwen-image-2.1-turbo"))
        try:
            await h.registry.apply_config(make_config(
                [{"name": "alpha", "origin": replacement_origin}]))
            async with aiohttp.ClientSession() as s:
                async with s.get(url, headers=AUTH) as resp:
                    assert resp.status == 404          # bound to the old revision
        finally:
            await runner.cleanup()
    finally:
        await h.close()


# --- P1.18 credentials: the native's two channels -----------------------------

async def test_x_api_key_is_accepted_like_bearer(make_config):
    # The native accepts Bearer or x-api-key (serve/server.py _authorized);
    # the Anthropic SDK sends x-api-key, so the gateway must too.
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=XKEY) as resp:
                assert resp.status == 200
            async with s.post(h.origin + "/v1/messages", headers=XKEY,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user", "content": "hi"}],
                                    "max_tokens": 32}) as resp:
                assert resp.status == 200
            async with s.get(h.origin + "/v1/models",
                             headers={"x-api-key": "wrong"}) as resp:
                assert resp.status == 401            # invalid: never downgraded
    finally:
        await h.close()


async def test_session_cookie_cannot_infer_single_port(make_config):
    # P1.7 route matrix extended to every native inference route (P1.18): a
    # browser session unlocks monitoring only.
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      single_port=True)
    try:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            async with s.post(h.origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"}) as resp:
                assert resp.status == 200            # unlocked by form
            for path, body in (
                ("/v1/chat/completions", chat_body(pid("alpha", "qwen4-iq3-s"))),
                ("/v1/responses", {"model": pid("alpha", "qwen4-iq3-s"),
                                   "input": "hi"}),
                ("/v1/messages", {"model": pid("alpha", "qwen4-iq3-s"),
                                  "messages": [{"role": "user", "content": "hi"}],
                                  "max_tokens": 32}),
                ("/v1/messages/count_tokens",
                 {"model": pid("alpha", "qwen4-iq3-s"),
                  "messages": [{"role": "user", "content": "hi"}]}),
                ("/v1/images/generations", {"model": pid("alpha", "qwen4-iq3-s"),
                                            "prompt": "x"}),
            ):
                async with s.post(h.origin + path, json=body) as resp:
                    assert resp.status == 401, path
                    assert (await resp.json())["error"]["code"] == "bearer_required"
            # The bearer credential works on the same session-less requests.
            async with s.post(h.origin + "/v1/messages", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user", "content": "hi"}],
                                    "max_tokens": 32}) as resp:
                assert resp.status == 200
    finally:
        await h.close()


async def test_anonymous_can_read_catalog_and_image_files_single_port(make_config):
    # P1.17/P1.18: the sanitized catalog (list and detail) and the image file
    # route (the name is the access, as natively) are open to anonymous
    # clients on the single-port listener; inference is not.
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("qwen4-iq3-s")],
                                           image_model="qwen-image-2.1-turbo"),
                      single_port=True)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s")) as resp:
                assert resp.status == 200
                assert "capabilities" in (await resp.json())
            async with s.post(h.origin + "/v1/images/generations",
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "prompt": "x", "response_format": "url"}) as resp:
                assert resp.status == 401            # inference: bearer needed
            async with s.get(h.origin + "/v1/images/files/" + "b" * 32 + ".png") as resp:
                assert resp.status == 404            # unknown name, no credential
    finally:
        await h.close()


async def test_catalog_republishes_after_model_swap_single_port(make_config):
    """A -> B on the single-port listener: anonymous model discovery stays
    open and serves the fresh catalog after ONE coalesced refresh (a catalog
    read alone never probes the worker), while anonymous inference stays
    closed — listener and auth behavior unchanged."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha",
                                           models=[MockModel("model-a")]),
                      single_port=True)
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
        # The worker swaps to model B (it stays up).
        await control(h.mock_origin, "load_model", model="model-b")
        async with aiohttp.ClientSession() as s:
            # Without a refresh the coherent snapshot still shows model A...
            async with s.get(h.origin + "/v1/models") as resp:   # anonymous
                assert resp.status == 200
                data = (await resp.json())["data"]
            assert has(data, "model-a") and not has(data, "model-b")
            assert probe_calls["n"] == 0         # reads never probe

            # ... and ONE coalesced refresh publishes B and drops A.
            await h.registry.refresh("alpha")
            assert probe_calls["n"] == 1
            async with s.get(h.origin + "/v1/models") as resp:
                assert resp.status == 200
                data = (await resp.json())["data"]
            assert has(data, "model-b") and not has(data, "model-a")

            # Listener/auth behavior unchanged: anonymous inference 401.
            async with s.post(h.origin + "/v1/chat/completions",
                              json=chat_body(pid("alpha", "model-b"))) as resp:
                assert resp.status == 401
    finally:
        await h.close()


# --- P2.7 follow-up: native tool/reasoning discovery (21 December 2026) ------
#
# The worker's OWN /props evidence fills tool calling and reasoning: the
# chat-template capability probes are applied ONLY to the route whose model
# matches the loaded ``model_alias``. The template definition (parsed, never
# executed, never published) yields the model family's reasoning-effort
# vocabulary; the selected level comes from the worker's shared settings.
# Config declarations fill what native evidence leaves unknown; native
# evidence — including an explicit False — takes precedence. Unknown stays
# unknown: never guessed from names, context size or isolated keywords.

#: The verified Qwen4 template shape (serve/tests/data/qwen4/chat_template.jinja):
#: its own membership check over ``reasoning_effort`` is the vocabulary source.
QWEN4_TEMPLATE = (
    "{%- set enable_thinking = enable_thinking | default(none) -%}\n"
    "{%- set reasoning_effort = reasoning_effort | default(none) -%}\n"
    "{%- if reasoning_effort is not none and reasoning_effort not in "
    "('xhigh', 'high', 'low', 'off') -%}\n"
    "{{- raise_exception('Unexpected reasoning effort ' ~ reasoning_effort "
    "~ '. Supported efforts are xhigh, high, low and off.') -}}\n"
    "{%- endif -%}\n"
    "{%- if enable_thinking %}<think>{% else %}<think></think>{% endif -%}\n"
)

#: The live worker's reported probes (one idle worker, 21 December): every
#: rendering probe true for the verified Qwen4 template.
QWEN4_CAPS = {"supports_tools": True, "supports_tool_calls": True,
              "supports_system_role": True, "supports_parallel_tool_calls": True,
              "supports_preserve_reasoning": True}


async def test_native_template_evidence_published(make_config):
    """P2.7: the verified Qwen4 evidence publishes tool calling and reasoning
    true on the model-matched route; list and detail agree; the raw /props
    (template source, caps dict) never surfaces."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha", models=[
                          MockModel("qwen4-iq3-s", caps=dict(QWEN4_CAPS),
                                    chat_template=QWEN4_TEMPLATE)]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                listed = (await resp.json())["data"][0]
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s"),
                             headers=AUTH) as resp:
                detail = await resp.json()
        assert detail == listed                          # list/detail parity
        caps = listed["capabilities"]
        assert caps["tool_calling"] is True              # template renders tool calls
        assert caps["reasoning"] is True                 # template carries reasoning
        assert caps["reasoning_effort"] == {
            "supported": ["xhigh", "high", "low", "off"],  # the template's own vocabulary
            "selected": None,                            # no shared defaults configured
        }
        # The raw /props never surfaces: no template source, no caps dict.
        assert "chat_template" not in listed
        assert "chat_template_caps" not in listed
    finally:
        await h.close()


async def test_openrouter_vocabulary_aliases_carry_evidence(make_config):
    """P2.7 follow-up: clients that read OpenRouter-style listings (OpenCode
    gateway discovery, ``"format": "openrouter"``) receive the verified
    evidence as OpenRouter vocabulary — ``supported_parameters`` for tool and
    reasoning support, ``reasoning.supported_efforts`` for the template's own
    effort vocabulary, and the output limit under ``max_output_tokens`` and
    OpenRouter's ``top_provider`` shape — instead of falling back to their
    defaults."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha", models=[
                          MockModel("qwen4-iq3-s", caps=dict(QWEN4_CAPS),
                                    chat_template=QWEN4_TEMPLATE,
                                    context=131072, output=131064)]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s"),
                             headers=AUTH) as resp:
                entry = await resp.json()
        assert entry["supported_parameters"] == ["tools", "reasoning"]
        assert entry["reasoning"] == {
            "supported_efforts": ["xhigh", "high", "low", "off"]}
        assert entry["max_output_tokens"] == 131064
        assert entry["top_provider"] == {"max_completion_tokens": 131064}
    finally:
        await h.close()


async def test_native_explicit_false_precedes_declaration(make_config):
    """An explicit False from the worker's own probe is verified evidence and
    is never overwritten by the config declaration."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}",
          "capabilities": {"tools": True, "reasoning": True}}],
        mock_state=MockState(label="alpha", models=[
            MockModel("qwen4-iq3-s",
                      caps={"supports_tool_calls": False,
                            "supports_preserve_reasoning": True,
                            "supports_reasoning": False},
                      chat_template=QWEN4_TEMPLATE)]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s"),
                             headers=AUTH) as resp:
                caps = (await resp.json())["capabilities"]
        assert caps["tool_calling"] is False             # native wins over declaration
        assert caps["reasoning"] is False
        assert caps["reasoning_effort"]["supported"] == ["xhigh", "high", "low", "off"]
    finally:
        await h.close()


async def test_evidence_applies_only_to_the_matched_model(make_config):
    """The worker reports on the model it loaded: only the route whose id
    matches ``model_alias`` receives the evidence; the others stay unknown."""
    h = await gateway(
        make_config,
        [{"name": "alpha", "origin": "{mock}",
          "models": [{"id": "qwen4-iq3-s"}, {"id": "other-model"}]}],
        mock_state=MockState(label="alpha", models=[
            MockModel("qwen4-iq3-s",
                      caps={"supports_tool_calls": True,
                            "supports_preserve_reasoning": True},
                      chat_template=QWEN4_TEMPLATE),
            MockModel("other-model")]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models", headers=AUTH) as resp:
                data = (await resp.json())["data"]
        matched = entry_by_token(data, "alpha", "qwen4-iq3-s")["capabilities"]
        unmatched = entry_by_token(data, "alpha", "other-model")["capabilities"]
        assert matched["tool_calling"] is True and matched["reasoning"] is True
        assert unmatched["tool_calling"] is None         # mismatched: stays unknown
        assert unmatched["reasoning"] is None
        assert unmatched["reasoning_effort"] is None
    finally:
        await h.close()


async def test_malformed_and_missing_evidence_stay_unknown(make_config):
    """Missing, non-boolean and non-object evidence stays None — never
    guessed — and nothing is inferred from names or context size."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(label="alpha", models=[
                          MockModel("qwen4-iq3-s",
                                    caps={"supports_tool_calls": "yes",   # non-boolean
                                          "supports_preserve_reasoning": 1})]))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s"),
                             headers=AUTH) as resp:
                caps = (await resp.json())["capabilities"]
        assert caps["tool_calling"] is None              # non-boolean: unknown
        assert caps["reasoning"] is None
        assert caps["reasoning_effort"] is None          # no template, no defaults
    finally:
        await h.close()


async def test_selected_effort_is_distinct_from_support(make_config):
    """Support stays true while the selected level is ``off``: the catalog
    publishes the worker's shared-default level verbatim, never conflated
    with capability."""
    h = await gateway(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      mock_state=MockState(
                          label="alpha",
                          models=[MockModel("qwen4-iq3-s", caps=dict(QWEN4_CAPS),
                                            chat_template=QWEN4_TEMPLATE)],
                          shared_defaults={"reasoning_effort": "off"}))
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.origin + "/v1/models/" + pid("alpha", "qwen4-iq3-s"),
                             headers=AUTH) as resp:
                caps = (await resp.json())["capabilities"]
        assert caps["reasoning"] is True                 # support: unaffected by the level
        assert caps["reasoning_effort"] == {"supported": ["xhigh", "high", "low", "off"],
                                            "selected": "off"}
    finally:
        await h.close()
