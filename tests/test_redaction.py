"""Server-aware infrastructure redaction and display-name isolation
(owner directive + mandatory security audit, 20 December 2026).

Two layers are verified here:

1. Server-aware replacement — an infrastructure reference in a diagnostic
   becomes the configured worker's safe logical name when the identity can
   be reliably established (resolution priority: exact origin, then
   host+port, then unique host, then the request context worker, then
   ``[redacted]``). A worker is never identified by its port alone; an
   ambiguous identity is never guessed; the raw value is never the fallback.
2. Safe display names — a configured worker name that carries infrastructure
   itself (IP, hostname, URL, connection string) never becomes a client-facing
   display name; it falls back to the opaque worker label, and the owner is
   warned locally.

All addresses are fictional (TEST-NET / unique-local) and every credential is
synthetic; no real infrastructure value appears in this file.
"""
import json
import logging
from urllib.parse import urlparse

import aiohttp
import pytest
from aiohttp import web

from gateway.app import build_private_app, build_public_app
from gateway.config import GatewayConfig, ServerConfig
from gateway.ids import server_label
from gateway.metrics import MetricsCollector
from gateway.proxy import Proxy, new_session
from gateway.redact import (REDACTED, ServerDirectory, classify_infrastructure,
                            classify_infrastructure_obj,
                            is_infrastructure_like_name)
from gateway.registry import Registry
from tests.conftest import ID_SECRET, pid, start_app, start_mock
from tests.test_isolation import (AUTH, BACKEND_KEY_VALUE, DEAD_IPV4,
                                  DEAD_IPV6, INTERNAL_PATH, WORKER_DOMAIN,
                                  WORKER_HOST, WORKER_PORT, stack,
                                  stub_worker_app, sweep, teardown)

# Fictional infrastructure used across the suite.
ALPHA_ORIGIN = "http://192.168.1.10:8081"
ALPHA_HOST = "192.168.1.10"
BETA_ORIGIN = "http://10.0.0.5:9090"
BETA_HOST = "10.0.0.5"
GAMMA_ORIGIN = "http://10.0.0.5:8081"      # shares BETA's IP, ALPHA's port
ALPHA_KEY = "alpha-backend-key-42"         # synthetic worker credential
OWNER_KEY = "test-owner-key"


def direct_config(servers, api_key=OWNER_KEY):
    """A config built directly (bypassing name validation) so tests can use
    exotic names — URLs, IPv6 literals — that the shipped validation rejects
    but embedded use and future configs may carry."""
    return GatewayConfig(
        listen="127.0.0.1", port=8081, public_read_only_port=None,
        metrics_interval_seconds=5.0, history_seconds=300.0,
        public_requests_per_minute_per_ip=60, max_public_streams=8,
        max_streams_per_client_per_server=4, api_key=api_key,
        discovery_interval_seconds=30.0, probe_timeout_seconds=5.0,
        servers=tuple(servers), source_path="")


def directory(*entries):
    """A ServerDirectory over (name, origin) pairs with logical display names."""
    return ServerDirectory((name, origin, name) for name, origin in entries)


# ---------------------------------------------------------------------------
# 1. Server-aware replacement — the directive's resolution priority.


def test_directive_examples_replace_address_with_logical_name():
    """The audit's example transformations, verbatim."""
    d = directory(("strata-zf13", ALPHA_ORIGIN))
    assert classify_infrastructure(
        f"Connection refused by {ALPHA_HOST}:8081", d) == \
        "Connection refused by strata-zf13"
    assert classify_infrastructure(
        f"Cannot connect to host {ALPHA_HOST}", d) == \
        "Cannot connect to host strata-zf13"
    assert classify_infrastructure(
        f"Timeout connecting to {ALPHA_ORIGIN}", d) == \
        "Timeout connecting to strata-zf13"
    # The port never survives alongside the name.
    out = classify_infrastructure(f"failed {ALPHA_HOST}:8081", d)
    assert "8081" not in out and "strata-zf13:8081" not in out


def test_exact_origin_match_wins_including_path_prefixes():
    """Rule 1: the exact configured origin, and an origin path prefix
    matching a deeper worker route."""
    d = directory(("strata-alpha", ALPHA_ORIGIN),
                  ("strata-gateway", "http://10.0.0.5:8081/zf13"))
    assert classify_infrastructure(f"url {ALPHA_ORIGIN}/v1/chat", d) == \
        "url strata-alpha"
    assert classify_infrastructure(
        "url http://10.0.0.5:8081/zf13/v1/models", d) == "url strata-gateway"
    # Query parameters and internal paths are removed with the whole URL.
    assert classify_infrastructure(
        f"{ALPHA_ORIGIN}?api_key=secret", d) == "strata-alpha"


def test_workers_sharing_the_same_port():
    """Rule 2: host+port disambiguates workers that share a port; the bare
    host is unique per worker; a bare port never identifies alone."""
    d = directory(("strata-alpha", ALPHA_ORIGIN),        # 192.168.1.10:8081
                  ("strata-beta", "http://10.0.0.5:8081"))   # 10.0.0.5:8081
    assert classify_infrastructure(f"{ALPHA_HOST}:8081", d) == "strata-alpha"
    assert classify_infrastructure("10.0.0.5:8081", d) == "strata-beta"
    assert classify_infrastructure(f"host {ALPHA_HOST}", d) == "host strata-alpha"
    assert classify_infrastructure("host 10.0.0.5", d) == "host strata-beta"
    # Port-only: never a worker identity on its own.
    assert classify_infrastructure("port=8081", d) == "port=" + REDACTED
    assert classify_infrastructure("port=8081", d, context="strata-alpha") == \
        "port=strata-alpha"


def test_workers_sharing_the_same_ip():
    """Rule 2/4: host+port is unique; a bare IP is ambiguous — the context
    worker resolves it, and nothing guesses without context."""
    d = directory(("strata-beta", BETA_ORIGIN),      # 10.0.0.5:9090
                  ("strata-gamma", GAMMA_ORIGIN))    # 10.0.0.5:8081
    assert classify_infrastructure(f"{BETA_HOST}:9090", d) == "strata-beta"
    assert classify_infrastructure(f"{BETA_HOST}:8081", d) == "strata-gamma"
    ambiguous = classify_infrastructure(f"host {BETA_HOST}", d)
    assert ambiguous == f"host {REDACTED}"
    assert classify_infrastructure(f"host {BETA_HOST}", d,
                                   context="strata-beta") == "host strata-beta"
    assert classify_infrastructure(f"host {BETA_HOST}", d,
                                   context="strata-gamma") == "host strata-gamma"


def test_path_prefix_workers_stay_disambiguated():
    """Two workers behind the same host:port, differentiated by URL path
    prefix: the full URL resolves via the prefix; the bare host:port is
    ambiguous and only context resolves it."""
    d = directory(("strata-a", "http://10.0.0.5:8081/alpha"),
                  ("strata-b", "http://10.0.0.5:8081/beta"))
    assert classify_infrastructure(
        "http://10.0.0.5:8081/alpha/v1/chat/completions", d) == "strata-a"
    assert classify_infrastructure(
        "http://10.0.0.5:8081/beta/v1/models", d) == "strata-b"
    assert classify_infrastructure("http://10.0.0.5:8081/gamma", d) == REDACTED
    assert classify_infrastructure("http://10.0.0.5:8081/gamma", d,
                                   context="strata-b") == "strata-b"


def test_ipv4_and_ipv6_formats():
    """IPv4, IPv4:port, bracketed IPv6:port, bare IPv6 and the aiohttp
    connect-failure tuple all resolve."""
    d2 = directory(("strata-alpha", "http://" + DEAD_IPV4 + ":8081"),
                   ("strata-v6", f"http://[{DEAD_IPV6}]:8081"))
    assert classify_infrastructure(f"{DEAD_IPV4}:8081", d2) == "strata-alpha"
    assert classify_infrastructure(DEAD_IPV4, d2) == "strata-alpha"
    assert classify_infrastructure(f"[{DEAD_IPV6}]:8081", d2) == "strata-v6"
    assert classify_infrastructure(DEAD_IPV6, d2) == "strata-v6"
    assert classify_infrastructure(f"('{DEAD_IPV4}', 8081)", d2) == "strata-alpha"
    assert classify_infrastructure(f"('{DEAD_IPV6}', 8081)", d2) == "strata-v6"


def test_unknown_address_becomes_redacted():
    """An address that matches no configured worker is never exposed and
    never attributed: the generic fallback replaces it."""
    d = directory(("strata-alpha", ALPHA_ORIGIN))
    out = classify_infrastructure("connect 10.9.8.7:1234 failed", d)
    assert out == "connect " + REDACTED + " failed"
    assert "10.9.8.7" not in out and "1234" not in out
    # Context does not rescue an inconsistent reference.
    assert classify_infrastructure("connect 10.9.8.7:1234", d,
                                   context="strata-alpha") == \
        "connect " + REDACTED
    # The raw value is never the fallback, in any form.
    assert "10.9.8.7" not in out and "1234" not in out


def test_ambiguous_host_with_context_is_resolved():
    """Rule 4: the known originating worker resolves an ambiguous host when
    consistent with the reference."""
    d = directory(("strata-beta", BETA_ORIGIN),
                  ("strata-gamma", GAMMA_ORIGIN))
    assert classify_infrastructure(f"to {BETA_HOST}", d,
                                   context="strata-beta") == "to strata-beta"
    # A context whose origin does not match the reference does not guess.
    d2 = directory(("strata-alpha", ALPHA_ORIGIN))
    assert classify_infrastructure(f"to {BETA_HOST}", d2,
                                   context="strata-alpha") == "to " + REDACTED


def test_nested_json_error_objects():
    """Nested dicts and lists are sanitized at every depth."""
    d = directory(("strata-alpha", ALPHA_ORIGIN))
    source = {"error": {"message": f"upstream {ALPHA_ORIGIN} failed",
                        "trace": [{"host": ALPHA_HOST, "port": 8081}],
                        "meta": ["x", f"http://{ALPHA_HOST}:8081/v1/models"]}}
    out = classify_infrastructure_obj(source, d)
    assert out["error"]["message"] == "upstream strata-alpha failed"
    assert out["error"]["trace"][0]["host"] == "strata-alpha"
    # Non-strings pass through unchanged: a bare integer is not a text
    # reference, and the host string above carries the identity.
    assert out["error"]["trace"][0]["port"] == 8081
    assert out["error"]["meta"][1] == "strata-alpha"
    # Structure and non-string values survive.
    assert json.loads(json.dumps(source)) == source


def test_secret_values_are_replaced():
    """Configured credential values are replaced wherever they appear."""
    d = directory(("strata-alpha", ALPHA_ORIGIN))
    out = classify_infrastructure(f"key {ALPHA_KEY} rejected", d,
                                  secrets=(ALPHA_KEY, OWNER_KEY))
    assert out == "key " + REDACTED + " rejected"
    assert ALPHA_KEY not in out


def test_filesystem_paths_and_authorization_headers():
    """Absolute paths and authorization headers are implementation details."""
    d = directory(("strata-alpha", ALPHA_ORIGIN))
    assert classify_infrastructure(
        r"reading C:\Users\John\config.json failed", d) == \
        "reading " + REDACTED + " failed"
    assert classify_infrastructure("reading /home/joe/strata/gateway.json", d) == \
        "reading " + REDACTED
    assert classify_infrastructure(
        "Authorization: Bearer secret-value", d) == REDACTED
    assert classify_infrastructure("auth Bearer secret-value", d) == \
        "auth " + REDACTED


def test_ordinary_numbers_and_metrics_untouched():
    """Token counts, timestamps and measurements are never replaced just
    because they resemble a port number."""
    d = directory(("strata-alpha", ALPHA_ORIGIN))   # port 8081
    text = ("generated 8081 tokens in 12.5 seconds, prompt 4096 tokens, "
            "latency 0.8s, context 131072")
    assert classify_infrastructure(text, d) == text


# ---------------------------------------------------------------------------
# 2. Safe display names — registry level.


def test_name_detection_matrix():
    """The unsafe/safe name classification across every infrastructure
    form and every approved logical label shape."""
    hosts = frozenset({"192.168.1.10", "strata.tailnet.example"})
    unsafe = ["192.168.1.10", "10.0.0.5:8081", "fd00:5::2", "[fd00:5::2]",
              "http://10.0.0.5:8081", "https://x.example/p", "worker.internal",
              "strata.tailnet.example", "8081", "", "   "]
    safe = ["strata-zf13", "strata_ally", "alpha", "beta-1", "mock-0.1",
            "v0.2.32-19", "0.1.80", "qwen4.iq3", "localhost", "node1",
            "strata-ally"]
    for name in unsafe:
        assert is_infrastructure_like_name(name, hosts), name
    for name in safe:
        assert not is_infrastructure_like_name(name, hosts), name


def test_logical_names_pass_through_unchanged():
    cfg = direct_config([
        ServerConfig("strata-zf13", ALPHA_ORIGIN, ALPHA_KEY),
        ServerConfig("strata-ally", BETA_ORIGIN, "ally-key"),
    ])
    registry = Registry(cfg, id_secret=ID_SECRET)
    assert registry.safe_display_name("strata-zf13") == "strata-zf13"
    assert registry.safe_display_name("strata-ally") == "strata-ally"


def test_address_like_names_fall_back_to_opaque_label():
    """Every address-bearing configured name becomes the opaque worker
    label — never another address — and the fallback is stable."""
    cfg = direct_config([
        ServerConfig("192.168.1.10", ALPHA_ORIGIN, ALPHA_KEY),       # IPv4
        ServerConfig("fd00:5::2", f"http://[{DEAD_IPV6}]:8081", None),   # IPv6
        ServerConfig("worker.internal", f"http://{WORKER_HOST}:8081", None),
        ServerConfig("http://10.0.0.5:8081", GAMMA_ORIGIN, None),    # URL
        ServerConfig("10.0.0.5:8081", GAMMA_ORIGIN, None),           # conn string
        ServerConfig("10.0.0.5", GAMMA_ORIGIN, None),                # bare IP
    ])
    registry = Registry(cfg, id_secret=ID_SECRET)
    for name in ("192.168.1.10", "fd00:5::2", "worker.internal",
                 "http://10.0.0.5:8081", "10.0.0.5:8081", "10.0.0.5"):
        display = registry.safe_display_name(name)
        assert display == server_label(ID_SECRET, name)
        assert display.startswith("s_")
        # Never another address-based name.
        assert ":" not in display and "://" not in display
        assert not is_infrastructure_like_name(display)
        # Deterministic across instances (the secret persists).
        again = Registry(cfg, id_secret=ID_SECRET)
        assert again.safe_display_name(name) == display


def test_name_matching_configured_origin_host_is_unsafe():
    """A name that IS a configured upstream host never displays; a name
    that merely resembles one stays a logical label."""
    cfg = direct_config([
        ServerConfig("zf13.tailnet.ts.net",
                     "http://zf13.tailnet.ts.net:8081", None),
        ServerConfig("zf13", "http://10.0.0.9:8081", None),
    ])
    registry = Registry(cfg, id_secret=ID_SECRET)
    assert registry.safe_display_name("zf13.tailnet.ts.net") == \
        server_label(ID_SECRET, "zf13.tailnet.ts.net")
    assert registry.safe_display_name("zf13") == "zf13"


def test_unsafe_name_warns_locally_once(caplog):
    """The owner is warned about an address-bearing name on the local
    channel only — once per name, never on a client surface."""
    cfg = direct_config([ServerConfig("192.168.1.10", ALPHA_ORIGIN, ALPHA_KEY)])
    with caplog.at_level(logging.WARNING, logger="gateway.registry"):
        registry = Registry(cfg, id_secret=ID_SECRET)
        # Republishing the same config must not warn again.
        registry._rebuild_presentation(cfg)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "192.168.1.10" in warnings[0]        # local: the raw name is visible
    assert server_label(ID_SECRET, "192.168.1.10") in warnings[0]


def test_routing_identity_unchanged_by_display_names():
    """Internal identity, public IDs and routing keep the raw name; the
    display name is a presentation-layer replacement only."""
    from gateway.ids import public_id
    cfg = direct_config([ServerConfig("192.168.1.10", ALPHA_ORIGIN, ALPHA_KEY,
                                      expected_model="qwen4-iq3-s")])
    registry = Registry(cfg, id_secret=ID_SECRET)
    display = registry.safe_display_name("192.168.1.10")
    # Routing lookups resolve both the raw name and the display name.
    assert registry.resolve_server("192.168.1.10") == "192.168.1.10"
    assert registry.resolve_server(display) == "192.168.1.10"
    assert registry.resolve_server("no-such-worker") is None
    assert registry.server_config("192.168.1.10") is not None
    assert registry.server_config(display) is None    # raw-only lookup
    # Public IDs derive from the RAW identity, unaffected by the display.
    assert public_id(ID_SECRET, "192.168.1.10", "qwen4-iq3-s") == \
        pid("192.168.1.10", "qwen4-iq3-s")
    assert registry.public_server_label("192.168.1.10") == \
        server_label(ID_SECRET, "192.168.1.10")


# ---------------------------------------------------------------------------
# 3. HTTP surfaces — the same guarantees end to end against the mock worker.


async def test_upstream_error_replaces_worker_address_with_logical_name(make_config):
    """A non-200 failure body naming the producing worker's own address is
    replaced server-side with that worker's safe logical name (request
    context + exact origin match); no raw address, host or port survives."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    origin = h["mock_origin"]
    parsed = urlparse(origin)
    host, port = parsed.hostname, parsed.port
    h["state"].gen_override = (
        500,
        json.dumps({"error": {
            "message": f"upstream {origin}/v1/chat failed ({host}:{port})",
            "type": "server_error", "code": "upstream_unavailable"}}),
        "application/json")
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 500                  # status kept
                body = await resp.json()
        message = body["error"]["message"]
        # Both references named the producing worker: they become its name.
        assert "alpha" in message
        assert origin not in message
        assert host not in message
        assert str(port) not in message
        assert body["error"]["type"] == "server_error"
        assert body["error"]["code"] == "upstream_unavailable"
        sweep(body, (origin, host, str(port), "http://"))
    finally:
        await teardown(h)


async def test_embedded_200_error_object_is_sanitized(make_config):
    """Isolation is independent of HTTP status: a 200 answer carrying the
    upstream's error shape has its error subtree sanitized server-side,
    while the rest of the answer passes through untouched."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    origin = h["mock_origin"]
    parsed = urlparse(origin)
    host, port = parsed.hostname, parsed.port
    h["state"].gen_override = (
        200,
        json.dumps({
            "model": "qwen4-iq3-s",
            "error": {"message": f"worker at {origin} ({host}:{port}) unreachable",
                      "type": "server_error"},
            "usage": {"total_tokens": 42},
        }),
        "application/json")
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 200                  # status kept
                body = await resp.json()
        # The error subtree is sanitized; the rest is untouched.
        assert origin not in body["error"]["message"]
        assert host not in body["error"]["message"]
        assert str(port) not in body["error"]["message"]
        assert "alpha" in body["error"]["message"]
        assert body["error"]["type"] == "server_error"
        assert body["usage"]["total_tokens"] == 42
        assert body["model"] == "qwen4-iq3-s"
    finally:
        await teardown(h)


async def test_200_inference_content_is_never_rewritten(make_config):
    """Ordinary model-generated text is NOT sanitized: an address inside the
    model's own prose survives byte for byte (only recognized error
    subtrees are diagnostic metadata)."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    origin = h["mock_origin"]
    answer = {"id": "cmpl-1", "model": "qwen4-iq3-s",
              "choices": [{"index": 0,
                           "message": {"role": "assistant",
                                       "content": f"The server at {origin} "
                                                 f"replied with 8081 tokens."},
                           "finish_reason": "stop"}],
              "usage": {"prompt_tokens": 5, "completion_tokens": 3}}
    h["state"].gen_override = (200, json.dumps(answer), "application/json")
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 200
                body = await resp.json()
        assert body == answer            # byte-for-byte semantic equality
        assert origin in body["choices"][0]["message"]["content"]
    finally:
        await teardown(h)


async def test_fragmented_sse_error_events_are_sanitized(make_config):
    """A structured error event split across arbitrary chunk boundaries is
    still framed, detected and sanitized BEFORE the client sees it; the
    terminal marker and event order survive."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    origin = h["mock_origin"]
    event = (b"event: error\n"
             b'data: {"error": {"message": "connect failed to '
             + origin.encode("utf-8") + b'", "type": "server_error"}}\n\n'
             b"data: [DONE]\n\n")
    # Split mid-word and mid-JSON: the gateway must reassemble on its own.
    cuts = [0, 9, 23, 40, len(event) - 6, len(event)]
    h["state"].raw_stream = [event[cuts[i]:cuts[i + 1]]
                             for i in range(len(cuts) - 1)
                             if cuts[i + 1] > cuts[i]]
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}],
                                    "stream": True}) as resp:
                assert resp.status == 200
                text = await resp.text()
        assert origin not in text
        assert "127.0.0.1" not in text
        port = urlparse(origin).port
        assert f":{port}" not in text and str(port) not in text
        assert "alpha" in text                       # the worker's own name
        assert "[DONE]" in text                      # terminal marker kept
    finally:
        await teardown(h)


async def test_fragmented_inference_events_pass_through_verbatim(make_config):
    """Ordinary SSE events — including addresses inside the model's own
    delta text — are forwarded byte for byte across arbitrary fragmentation:
    the inference stream is never rewritten, only framed."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    blob = b"".join([
        b'data: {"id":"1","object":"chat.completion.chunk","choices":'
        b'[{"index":0,"delta":{"content":"hello"}}]}\n\n',
        b'data: {"id":"1","object":"chat.completion.chunk","choices":'
        b'[{"index":0,"delta":{"content":" at 127.0.0.1"}}]}\n\n',
        b"data: [DONE]\n\n",
    ])
    h["state"].raw_stream = [blob[:17], blob[17:58], blob[58:120], blob[120:]]
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}],
                                    "stream": True}) as resp:
                assert resp.status == 200
                text = await resp.text()
        assert text == blob.decode("utf-8")   # verbatim, ordering preserved
    finally:
        await teardown(h)


async def test_address_named_worker_gets_opaque_display_on_surfaces(make_config):
    """A configured name that carries infrastructure itself never becomes a
    client-facing display name on ANY surface: anonymous public monitoring,
    the admin server list, the metrics rows and the status adapter all carry
    the opaque worker label instead — and the raw name appears nowhere."""
    raw_name = "192.168.1.10"                 # passes name validation (dots)
    h = await stack(make_config, [
        {"name": raw_name, "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    origin = h["mock_origin"]
    opaque = server_label(ID_SECRET, raw_name)
    forbidden = (origin, "127.0.0.1", raw_name, BACKEND_KEY_VALUE)
    try:
        async with aiohttp.ClientSession() as s:
            # Anonymous public monitoring.
            async with s.get(h["pub_origin"] + "/public/overview") as resp:
                overview = await resp.json()
            row = overview["servers"][0]
            assert row["name"] == opaque
            assert row["server"] == opaque
            sweep(overview, forbidden)
            # Authenticated admin surfaces.
            async with s.get(h["priv_origin"] + "/admin/servers",
                             headers=AUTH) as resp:
                servers = await resp.json()
            assert servers["servers"][0]["name"] == opaque
            sweep(servers, forbidden + (raw_name,))
            async with s.get(h["priv_origin"] + "/admin/metrics",
                             headers=AUTH) as resp:
                metrics_body = await resp.json()
            for row in metrics_body["servers"]:
                assert row["server"] == opaque
            async with s.get(h["priv_origin"] + "/gateway/status",
                             headers=AUTH) as resp:
                status = await resp.json()
            assert status["servers"][0]["name"] == opaque
            sweep(status, forbidden)
    finally:
        await teardown(h)


async def test_logical_named_worker_keeps_its_name_on_surfaces(make_config):
    """An approved logical name passes through unchanged on every surface —
    the opaque fallback applies only to address-bearing names."""
    h = await stack(make_config, [
        {"name": "strata-zf13", "origin": "{mock}",
         "api_key": BACKEND_KEY_VALUE},
    ])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h["pub_origin"] + "/public/overview") as resp:
                overview = await resp.json()
            assert overview["servers"][0]["name"] == "strata-zf13"
            async with s.get(h["priv_origin"] + "/admin/servers",
                             headers=AUTH) as resp:
                servers = await resp.json()
            assert servers["servers"][0]["name"] == "strata-zf13"
    finally:
        await teardown(h)


async def test_settings_resolve_raw_or_display_name(make_config):
    """The worker-settings adapter accepts the raw configured name OR the
    safe display name the dashboard carries; both resolve to exactly one
    worker and the payload carries the safe display name."""
    state = {"defaults": {"temperature": 0.5},
             "keys": [{"key": "mtp", "value": False, "kind": "bool"}]}
    runner, origin = await start_app(stub_worker_app(state))
    cfg = make_config([{"name": "192.168.1.10", "origin": origin,
                        "api_key": BACKEND_KEY_VALUE}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    private = build_private_app(cfg, registry, metrics, session, proxy)
    priv_runner, priv_origin = await start_app(private, handler_cancellation=True)
    display = server_label(ID_SECRET, "192.168.1.10")
    forbidden = (origin, "127.0.0.1", BACKEND_KEY_VALUE, INTERNAL_PATH)
    try:
        async with aiohttp.ClientSession() as s:
            # The opaque display name resolves to the worker.
            async with s.get(priv_origin + "/admin/worker/settings"
                             + f"?server={display}", headers=AUTH) as resp:
                assert resp.status == 200
                body = await resp.json()
            assert body["server"] == display
            assert "origin" not in body
            sweep(body, forbidden)
            # The raw configured name still resolves (owner/CLI path).
            async with s.get(priv_origin + "/admin/worker/settings"
                             + "?server=192.168.1.10", headers=AUTH) as resp:
                assert resp.status == 200
                body = await resp.json()
            assert body["server"] == display
            sweep(body, forbidden)
            # An unknown name is still a clean 404.
            async with s.get(priv_origin + "/admin/worker/settings"
                             + "?server=nope", headers=AUTH) as resp:
                assert resp.status == 404
    finally:
        await priv_runner.cleanup()
        await runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()