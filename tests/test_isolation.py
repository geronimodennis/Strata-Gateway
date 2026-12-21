"""Server-side upstream isolation (owner directive, 20 December 2026).

Every client-facing surface — anonymous dashboard users, authenticated
sessions, owner-bearer API clients, AI clients and monitoring clients —
must never receive an upstream infrastructure reference: IPv4/IPv6
addresses, hostnames, domain names, ports, origin URLs, backend credentials,
internal filesystem paths or raw upstream connection exceptions. The mock
workers below carry unique, recognizable infrastructure values; each test
sweeps the client-facing payloads, headers and errors for them.

Isolation takes precedence over transparent forwarding of FAILURES: error
bodies are masked, while ordinary inference content (model text, code
snippets, unrelated URLs) stays intact.
"""
import json

import aiohttp
import pytest
from aiohttp import web

from gateway.app import (RELOADER_KEY, build_private_app,
                         build_public_app, build_single_port_app)
from gateway.mock_server import MockModel, MockState
from gateway.metrics import MetricsCollector
from gateway.proxy import Proxy, new_session
from gateway.redact import mask_infrastructure, mask_infrastructure_obj
from gateway.registry import Registry
from gateway.reload import ConfigReloader
from gateway.state import RuntimeState
from tests.conftest import ID_SECRET, pid, start_app, start_mock

AUTH = {"Authorization": "Bearer test-owner-key"}

# Recognizable infrastructure values used across the suite. None of them
# may appear in any client-facing payload.
DEAD_IPV4 = "198.51.100.11"          # TEST-NET-2, never routed
DEAD_IPV6 = "fd00:5::2"              # unique local, never routed
WORKER_HOST = "worker.internal"      # internal DNS name
WORKER_DOMAIN = "strata.tailnet.example"
WORKER_PORT = "8081"
BACKEND_KEY_VALUE = "secret-key-42"  # a worker credential
INTERNAL_PATH = "/models/qwen4-iq3-s.gguf"   # an internal filesystem path


async def stack(make_config, servers, **overrides):
    """One mock backend + private and public apps (same shape as the
    dashboard suite). Returns handles."""
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key=BACKEND_KEY_VALUE))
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
    # P1.7 follow-up: one gateway-wide runtime state shared by both
    # listeners; public monitoring enabled so the anonymous surface is live.
    runtime = RuntimeState()
    runtime.allow_public_monitoring = True
    private = build_private_app(cfg, registry, metrics, session, proxy,
                                state=runtime)
    public = build_public_app(cfg, registry, metrics, proxy, state=runtime)
    priv_runner, priv_origin = await start_app(private, handler_cancellation=True)
    pub_runner, pub_origin = await start_app(public, handler_cancellation=True)
    return dict(mock_runner=mock_runner, mock_origin=mock_origin, state=state,
                cfg=cfg, session=session, registry=registry, metrics=metrics,
                proxy=proxy, private=private, priv_runner=priv_runner,
                priv_origin=priv_origin, pub_runner=pub_runner,
                pub_origin=pub_origin)


async def teardown(h):
    for key in ("priv_runner", "pub_runner", "mock_runner"):
        await h[key].cleanup()
    await h["registry"].stop()
    await h["metrics"].stop()
    await h["session"].close()


def sweep(payload, forbidden):
    """Assert no forbidden infrastructure string appears in the serialized
    payload. Returns the serialized form for further assertions."""
    text = json.dumps(payload, ensure_ascii=False)
    for value in forbidden:
        assert value not in text, f"{value!r} leaked into the payload: {text}"
    return text


# ---------------------------------------------------------------------------
# The mask itself — directive section 1 examples, deterministic and total.


def test_mask_covers_every_directive_example():
    """IPv4, IPv6, hostnames, domain names, ports, URLs and the aiohttp
    tuple form are all masked; the mask is a fixed token, never encoding or
    obfuscation, and deterministic."""
    # Whole infrastructure references become exactly the fixed mask.
    whole = [
        "http://198.51.100.11:8081/v1/chat/completions",
        "https://worker.internal:8081",
        "http://strata.tailnet.example:8081",
        "http://[fd00:5::2]:8081",
        "fd00:5::2:8081",
        "fd00:5::2",
        "fe80::1",
        "::1",
        "worker.internal:8081",
        "localhost:8081",
        "strata:8081",
        "('198.51.100.11', 8081)",
    ]
    for text in whole:
        masked = mask_infrastructure(text)
        assert masked == "***", f"{text!r} -> {masked!r}"
        # Deterministic: the same input always masks the same.
        assert mask_infrastructure(text) == masked
    # Partial references: the infrastructure substring is masked; the
    # surrounding words survive (diagnostics stay readable).
    partial = [
        "Cannot connect to host 198.51.100.11:8081 ssl:default",
        "Connect call failed ('198.51.100.11', 8081)",
        "worker.internal:8081 refused",
    ]
    for text in partial:
        masked = mask_infrastructure(text)
        assert "198.51.100.11" not in masked
        assert "worker.internal" not in masked
        assert "8081" not in masked
    # Idempotent.
    once = mask_infrastructure("http://198.51.100.11:8081")
    assert mask_infrastructure(once) == once
    # Non-infrastructure text is untouched.
    assert mask_infrastructure("the worker did not answer /settings") \
        == "the worker did not answer /settings"
    for safe in ("0.1.80", "e.g.", "mock-0.1", "v0.2.32-19", "qwen4.iq3",
                 "ssl:default", "type:server_error", "servers[0].origin"):
        assert mask_infrastructure(safe) == safe


def test_mask_object_recursion_preserves_structure_and_numbers():
    """The recursive masker masks strings inside dicts/lists, keeps numbers,
    booleans and null, and never mutates the input."""
    source = {"error": {"message": "worker at http://198.51.100.11:8081 failed",
                        "code": "server_error"},
              "count": 7, "ok": True, "extra": None,
              "items": ["worker.internal:8081", "worker.internal",
                        "plain text", "0.1.80", "e.g."]}
    frozen = json.dumps(source, sort_keys=True)
    masked = mask_infrastructure_obj(source)
    assert json.dumps(source, sort_keys=True) == frozen      # input untouched
    assert masked["error"]["code"] == "server_error"         # structure kept
    assert masked["count"] == 7 and masked["ok"] is True     # values kept
    assert masked["extra"] is None
    assert DEAD_IPV4 not in masked["error"]["message"]
    assert WORKER_HOST not in masked["items"][0]             # host:port
    assert WORKER_HOST not in masked["items"][1]             # bare hostname
    assert masked["items"][2] == "plain text"                # no false positive
    assert masked["items"][3] == "0.1.80"                    # version string
    assert masked["items"][4] == "e.g."                      # abbreviation


# ---------------------------------------------------------------------------
# Admin, public and single-port payloads (directive sections 1-3).


async def test_admin_payloads_have_no_infrastructure(make_config):
    """The owner-bearer admin surface never receives a raw origin, the
    backend credential or the internal config path — in /admin/servers,
    /gateway/status, /admin/metrics or /admin/config."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
        {"name": "beta", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    port = h["mock_origin"].rsplit(":", 1)[-1]
    forbidden = (h["mock_origin"], "127.0.0.1", f":{port}", BACKEND_KEY_VALUE)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h["priv_origin"] + "/admin/servers",
                             headers=AUTH) as resp:
                servers = await resp.json()
            async with s.get(h["priv_origin"] + "/gateway/status",
                             headers=AUTH) as resp:
                status = await resp.json()
            async with s.get(h["priv_origin"] + "/admin/metrics",
                             headers=AUTH) as resp:
                metrics = await resp.json()
            async with s.get(h["priv_origin"] + "/admin/config",
                             headers=AUTH) as resp:
                config = await resp.json()
        # No origin field anywhere.
        for row in servers["servers"]:
            assert "origin" not in row
        for row in status["servers"]:
            assert "origin" not in row
        # No internal filesystem path in the reload status.
        assert "config_path" not in config
        # Full sweep of every serialized payload.
        for payload in (servers, status, metrics, config):
            sweep(payload, forbidden)
    finally:
        await teardown(h)


async def test_public_payloads_have_no_infrastructure(make_config):
    """Anonymous clients — the public listener, the public overview and the
    public page — receive only opaque identifiers and logical names: no
    addresses, credentials, versions or paths (legacy dual-listener mode)."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    port = h["mock_origin"].rsplit(":", 1)[-1]
    forbidden = (h["mock_origin"], "127.0.0.1", f":{port}", BACKEND_KEY_VALUE)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h["pub_origin"] + "/public/overview") as resp:
                overview = await resp.json()
            async with s.get(h["pub_origin"] + "/gateway/public/metrics") as resp:
                pub_metrics = await resp.json()
            async with s.get(h["pub_origin"] + "/health") as resp:
                health = await resp.json()
            async with s.get(h["pub_origin"] + "/v1/models") as resp:
                models = await resp.json()
            async with s.get(h["pub_origin"] + "/dashboard") as resp:
                page = await resp.text()
        sweep(overview, forbidden)
        sweep(pub_metrics, forbidden)
        sweep(health, forbidden)
        sweep(models, forbidden)
        assert h["mock_origin"] not in page
        assert BACKEND_KEY_VALUE not in page
        # The public page's data source is the sanitized snapshot only.
        assert "/public/overview" in page
    finally:
        await teardown(h)


async def test_single_port_surfaces_have_no_infrastructure(make_config):
    """The default single-port listener: anonymous monitoring and the
    authenticated admin surface both stay free of upstream infrastructure —
    for bearer clients and for browser sessions alike (P1.7 mode)."""
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key=BACKEND_KEY_VALUE))
    cfg = make_config([{"name": "alpha", "origin": mock_origin,
                        "api_key": BACKEND_KEY_VALUE}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    # P1.7 follow-up: public monitoring enabled so the anonymous monitoring
    # surface is live (the disabled behaviour has its own tests).
    runtime = RuntimeState()
    runtime.allow_public_monitoring = True
    app = build_single_port_app(cfg, registry, metrics, session, proxy,
                                state=runtime)
    runner, origin = await start_app(app, handler_cancellation=True)
    port = mock_origin.rsplit(":", 1)[-1]
    forbidden = (mock_origin, "127.0.0.1", f":{port}", BACKEND_KEY_VALUE)
    try:
        # unsafe=True: aiohttp's default jar rejects cookies on bare-IP
        # hosts; browsers accept them (same rule as the auth suite).
        async with aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
            # Anonymous monitoring.
            async with s.get(origin + "/public/overview") as resp:
                sweep(await resp.json(), forbidden)
            # Bearer client.
            async with s.get(origin + "/admin/servers",
                             headers=AUTH) as resp:
                sweep(await resp.json(), forbidden)
            async with s.get(origin + "/gateway/status",
                             headers=AUTH) as resp:
                sweep(await resp.json(), forbidden)
            async with s.get(origin + "/admin/config",
                             headers=AUTH) as resp:
                assert "config_path" not in (await resp.json())
            # Browser session: unlock, then the same admin surfaces.
            async with s.post(origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status == 302
            async with s.get(origin + "/admin/servers") as resp:
                body = await resp.json()
                for row in body["servers"]:
                    assert "origin" not in row
                sweep(body, forbidden)
    finally:
        await runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()
        await mock_runner.cleanup()


# ---------------------------------------------------------------------------
# Failure paths: sanitized gateway errors (directive section 6).


async def test_dispatch_failure_message_is_sanitized(make_config):
    """A backend that dies between discovery and dispatch yields a sanitized
    503 — the raw exception (which carries the upstream address) stays in the
    server-side log, never in the client body."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    port = h["mock_origin"].rsplit(":", 1)[-1]
    forbidden = (h["mock_origin"], "127.0.0.1", f":{port}")
    try:
        await h["mock_runner"].cleanup()      # the worker dies; state stays ready
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 503
                body = await resp.json()
        assert body["error"]["code"] == "server_unavailable"
        assert "upstream connection failed" in body["error"]["message"]
        sweep(body, forbidden)
    finally:
        await teardown(h)


@pytest.mark.parametrize("dead_origin", [
    "http://worker.internal:8081",        # hostname: immediate DNS failure
    "http://[fd00:5::2]:8081",            # IPv6: immediate route failure
])
async def test_unreachable_worker_last_error_is_masked(make_config, dead_origin):
    """An unreachable worker's last_error carries the raw connection
    exception server-side; the client payload sees it sanitized — no
    hostname, no address, no port. Server-aware (owner directive): the
    reference belongs to the configured worker, so it is replaced with that
    worker's logical name, never with the raw value."""
    cfg = make_config([{"name": "alpha", "origin": dead_origin,
                        "api_key": BACKEND_KEY_VALUE}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    private = build_private_app(cfg, registry, metrics, session, proxy)
    runner, origin = await start_app(private, handler_cancellation=True)
    try:
        await registry.probe_all()
        info = registry.snapshot().server("alpha")
        assert info.state.value == "unreachable"
        async with aiohttp.ClientSession() as s:
            async with s.get(origin + "/admin/servers",
                             headers=AUTH) as resp:
                body = await resp.json()
            async with s.get(origin + "/gateway/status",
                             headers=AUTH) as resp:
                status = await resp.json()
        row = body["servers"][0]
        assert row["last_error"]                     # the diagnostic survives
        # Server-aware (owner directive): when the raw exception carries the
        # address, the sanitized diagnostic names the configured worker
        # instead. A machine whose IPv6 route blackholes instead of failing
        # yields a bare ``TimeoutError()`` — no reference, nothing to
        # replace — so the name substitution is asserted unless the
        # diagnostic is that timeout form.
        if row["last_error"] != "TimeoutError()":
            assert "alpha" in row["last_error"]
        sweep(body, (dead_origin, "worker.internal", "fd00:5::2"))
        sweep(status, (dead_origin, "worker.internal", "fd00:5::2"))
        # The port never survives either — checked on the sanitized field
        # itself (timestamps elsewhere may coincidentally contain digits).
        assert "8081" not in row["last_error"]
    finally:
        await runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


# ---------------------------------------------------------------------------
# Upstream error bodies and headers (directive section 4).


async def test_upstream_error_body_infrastructure_is_masked(make_config):
    """An upstream FAILURE body that names infrastructure is sanitized in
    place: the status, structure, content type and Retry-After survive, but
    no address, hostname or URL reaches the client (isolation takes
    precedence over byte-exact forwarding of a failure)."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    h["state"].gen_override = (
        500,
        json.dumps({"error": {
            "message": f"upstream worker at http://{WORKER_DOMAIN}:8081 "
                       f"({DEAD_IPV4}:8081, {WORKER_HOST}) is unavailable",
            "type": "server_error", "code": "upstream_unavailable"}}),
        "application/json")
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 500                      # status kept
                assert "json" in resp.headers.get("Content-Type", "")
                body = await resp.json()
        # Structure survives; references that name no configured worker
        # become the generic fallback (server-aware: none of the referenced
        # addresses matches the configured worker's own origin, so nothing
        # can be attributed to a name).
        assert body["error"]["type"] == "server_error"
        assert body["error"]["code"] == "upstream_unavailable"
        assert "[redacted]" in body["error"]["message"]
        sweep(body, (DEAD_IPV4, WORKER_HOST, WORKER_DOMAIN, "8081",
                     "http://", "https://"))
    finally:
        await teardown(h)


async def test_upstream_error_text_and_binary_bodies(make_config):
    """A text error body is masked in place; a binary body (no text to mask)
    passes through byte for byte."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    h["state"].gen_override = (
        502, f"gateway to {WORKER_HOST}:8081 failed ({DEAD_IPV4}:8081)",
        "text/plain")
    png = bytes(range(256))                      # binary: undecodable as UTF-8
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 502
                text = await resp.text()
        assert WORKER_HOST not in text and DEAD_IPV4 not in text
        assert "8081" not in text
        h["state"].gen_override = (404, png, "image/png")
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                assert resp.status == 404
                assert await resp.read() == png     # byte for byte
    finally:
        await teardown(h)


async def test_upstream_headers_do_not_reach_the_client(make_config):
    """Infrastructure-bearing upstream response headers (Server, Location,
    Link, Via, X-Forwarded-*, custom diagnostics) are not forwarded; only the
    gateway's own headers reach the client."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    h["state"].gen_override = (
        503, json.dumps({"error": {"message": "overloaded",
                                   "type": "server_error"}}),
        "application/json",
        {"Server": f"{WORKER_HOST}:8081",
         "Location": f"http://{WORKER_HOST}:8081/elsewhere",
         "Content-Location": f"http://{DEAD_IPV4}:8081/copy",
         "Link": f"<http://{WORKER_DOMAIN}:8081/next>; rel=next",
         "Via": f"1.1 {WORKER_HOST}",
         "X-Forwarded-For": DEAD_IPV4,
         "X-Worker-Internal": INTERNAL_PATH})
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as resp:
                headers = {k.lower(): v for k, v in resp.headers.items()}
        for name in ("location", "content-location", "link", "via",
                     "x-forwarded-for", "x-worker-internal"):
            assert name not in headers, f"{name} forwarded upstream"
        assert headers.get("server", "").count(WORKER_HOST) == 0
        for value in headers.values():
            assert DEAD_IPV4 not in value
            assert WORKER_HOST not in value
    finally:
        await teardown(h)


# ---------------------------------------------------------------------------
# Worker settings adapters (directive sections 3 and 7).


def stub_worker_app(state):
    """A stub worker speaking the native settings contract with a backend
    credential that must never surface in a browser response."""

    async def get_settings(request):
        return web.json_response({"shared": False, "defaults": state["defaults"]})

    async def post_settings(request):
        body = await request.json()
        state["defaults"] = dict(body.get("defaults") or {})
        return web.json_response({"ok": True})

    async def get_config(request):
        return web.json_response({"file": INTERNAL_PATH, "keys": state["keys"],
                                  "note": "next start"})

    async def post_config(request):
        await request.json()
        return web.json_response({"ok": True})

    async def models(request):
        return web.json_response({"data": [{"id": "qwen4-iq3-s"}]})

    app = web.Application()
    app.router.add_get("/settings", get_settings)
    app.router.add_post("/settings", post_settings)
    app.router.add_get("/config", get_config)
    app.router.add_post("/config", post_config)
    app.router.add_get("/v1/models", models)
    return app


async def test_worker_settings_payloads_have_no_infrastructure(make_config):
    """The settings/config adapters expose only logical labels and setting
    values — never the worker's address, credential or internal file label —
    and an unreachable worker yields a sanitized failure."""
    from aiohttp import web

    state = {"defaults": {"temperature": 0.5},
             "keys": [{"key": "mtp", "value": False, "kind": "bool"}]}
    runner, origin = await start_app(stub_worker_app(state))
    cfg = make_config([{"name": "wk", "origin": origin,
                        "api_key": BACKEND_KEY_VALUE}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    private = build_private_app(cfg, registry, metrics, session, proxy)
    priv_runner, priv_origin = await start_app(private, handler_cancellation=True)
    forbidden = (origin, "127.0.0.1", BACKEND_KEY_VALUE)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(priv_origin + "/admin/worker/settings?server=wk",
                             headers=AUTH) as resp:
                body = await resp.json()
            assert body["server"] == "wk"               # logical label only
            assert "origin" not in body
            sweep(body, forbidden + (INTERNAL_PATH,))
            # The file label is stripped from the config scope too.
            async with s.get(priv_origin + "/admin/worker/config?server=wk",
                             headers=AUTH) as resp:
                cfg_body = await resp.json()
            sweep(cfg_body, forbidden + (INTERNAL_PATH,))
            # A write returns logical data only.
            async with s.post(
                    priv_origin + "/admin/worker/settings?server=wk",
                    headers={**AUTH, "X-Strata-Confirm": "worker-settings"},
                    json={"revision": body["revision"], "confirm": True,
                          "changes": {"temperature": 0.7}}) as resp:
                written = await resp.json()
            assert written["revision"] == body["revision"] + 1
            sweep(written, forbidden + (INTERNAL_PATH,))
        # Unreachable worker: the sanitized Problem keeps no address.
        await runner.cleanup()
        async with aiohttp.ClientSession() as s:
            async with s.get(priv_origin + "/admin/worker/settings?server=wk",
                             headers=AUTH) as resp:
                assert resp.status == 504
                problem = await resp.json()
        assert "the worker did not answer /settings" in problem["error"]["message"]
        sweep(problem, forbidden)
    finally:
        await priv_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


# ---------------------------------------------------------------------------
# Reload problems carry masked values (directive section 5).


async def test_reload_problem_messages_are_masked(make_config, tmp_path):
    """A reload failure that echoes a config value (an origin or a path)
    reports the raw diagnostic server-side; the client payload sees the
    masked message and no internal filesystem path."""
    from gateway.reload import ConfigReloader

    mock_runner, mock_origin, state = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key=BACKEND_KEY_VALUE))
    cfg = make_config([{"name": "alpha", "origin": mock_origin,
                        "api_key": BACKEND_KEY_VALUE}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    private = build_private_app(cfg, registry, metrics, session, proxy)
    # Attach the reloader BEFORE the app starts: a frozen application
    # rejects state changes (aiohttp 3.14 deprecation).
    cfg_path = tmp_path / "gateway.json"
    base = {"api_key": "test-owner-key",
            "servers": [{"name": "alpha", "origin": mock_origin,
                         "api_key": BACKEND_KEY_VALUE}]}
    cfg_path.write_text(json.dumps(base), encoding="utf-8")
    reloader = ConfigReloader(cfg, str(cfg_path))
    private[RELOADER_KEY] = reloader
    runner, origin = await start_app(private, handler_cancellation=True)
    try:
        # A bad origin makes validation fail and the error echoes the value.
        bad = {"api_key": "test-owner-key",
               "servers": [{"name": "alpha",
                            "origin": f"ftp://{WORKER_DOMAIN}:{WORKER_PORT}",
                            "api_key": BACKEND_KEY_VALUE}]}
        cfg_path.write_text(json.dumps(bad), encoding="utf-8")
        applied = await reloader.reload_once()
        assert not applied                       # the bad config never applied
        status = reloader.status().as_dict()
        assert status["problems"], "the invalid reload recorded no problem"
        # The raw diagnostic carries the echoed value server-side; the HTTP
        # payload masks it and drops the internal config path.
        raw = json.dumps(status, ensure_ascii=False)
        assert WORKER_DOMAIN in raw               # server-side sees it
        async with aiohttp.ClientSession() as s:
            async with s.get(origin + "/admin/config", headers=AUTH) as resp:
                payload = await resp.json()
        assert "config_path" not in payload
        for problem in payload["problems"]:
            assert WORKER_DOMAIN not in problem["message"]
            assert str(WORKER_PORT) not in problem["message"]
            # Server-aware: the echoed value names no configured worker, so
            # it becomes the generic fallback.
            assert "[redacted]" in problem["message"]
    finally:
        await reloader.stop()
        await runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()
        await mock_runner.cleanup()


# ---------------------------------------------------------------------------
# Content preservation: application content stays intact (directive section 4).


async def test_inference_content_is_never_masked(make_config):
    """Model answers and user content pass through untouched: a reply that
    names hosts, addresses and ports itself (application content, not
    infrastructure metadata) survives the gateway byte for byte."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY_VALUE},
    ])
    reply = (f"The worker {WORKER_HOST} at http://{DEAD_IPV4}:8081 answered "
             f"on port 8081; the model is fine.")
    h["state"].canned_reply = reply
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/v1/chat/completions",
                              headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": reply}]}) as resp:
                assert resp.status == 200
                body = await resp.json()
        assert body["choices"][0]["message"]["content"] == reply
    finally:
        await teardown(h)


# ---------------------------------------------------------------------------
# Dashboard HTML: the embedded pages carry no infrastructure either.


def test_dashboard_html_has_no_infrastructure():
    """The embedded dashboard/public/unlock pages never embed an address,
    port or credential; the nav persistence code keys on the opaque revision
    token only (P1.5) and never writes the raw origin."""
    from gateway.app import _dashboard_html, _unlock_html

    dash = _dashboard_html(True)
    pub = _dashboard_html(True, public_mode=True)
    unlock = _unlock_html()

    for html in (dash, pub, unlock):
        assert "127.0.0.1" not in html
        assert "localhost:8081" not in html
        assert ":8081" not in html.split("<style")[0]   # no port in markup head

    # navSave persists only the permitted fields — never the raw origin.
    nav = dash.split("function navSave")[1].split("function navClear")[0]
    assert "origin:" not in nav          # no origin field is persisted
    assert "rev:" in nav
    # The legacy migration reads st.origin but the persisted record never
    # carries it: navLoad drops the origin and flags the record for migration.
    load = dash.split("function navLoad")[1].split("function navSave")[0]
    assert "st.origin" in load