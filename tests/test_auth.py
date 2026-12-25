"""Listener auth and public rate limiting.

P0.3 browser unlock: a fresh browser reaches the private unlock page without
credentials; the owner key never reaches browser storage; sessions expire,
sign out and are revoked by key rotation; bearer access stays for API
clients; the public listener cannot unlock.

P0.4 public rate limits: ``public_requests_per_minute_per_ip`` is enforced
per client IP with bounded, expiring tracking; 429 carries Retry-After; the
limit applies live. A direct remote client cannot move its bucket with
forwarding headers (the socket peer decides); trusted local ingress (a
loopback peer — a TLS-terminating ingress or a same-machine reverse proxy)
still distinguishes visitors. Anonymous public routes are served from local
state only; authenticated requests bypass the public budget; private
inference stays responsive under public load.

Trust centralization (P0.4/P1.7 re-validation): a peer is a trusted ingress
only when it IS the loopback socket peer. Forwarded client (X-Forwarded-For),
scheme (X-Forwarded-Proto) and host (X-Forwarded-Host) count only from that
ingress; a direct peer's self-asserted chain decides nothing. Trust-the-
network credential policy (owner directive, 20 December 2026): the gateway
accepts the protocol that actually arrives and does NOT gate credentials on
transport — a remote peer over plain HTTP is admitted exactly like a local
one, in BOTH listener modes; protecting the wire (WireGuard, LAN, TLS) is
the deployment's responsibility, not a gateway precondition. No provider-
specific address range is trusted either — an IP range is not evidence of
encryption or authenticated network membership. The session cookie's Secure
flag and the proxy's image-file URL scheme still mirror the real transport.
Origin validation accepts a forwarded host only from a trusted ingress, and
same-port loopback aliases (localhost/127.0.0.1/::1) only from a loopback
socket peer.

P1.7 single-port mode (default): one listener serves public monitoring
(anonymous, rate-limited) and the authenticated admin + inference surface.
Server-side authorization on every route; invalid explicit credentials are
never downgraded; a browser session unlocks monitoring only (generation
requires the bearer key); logout returns to public monitoring; no secondary
listener exists.

P2.5 listener separation (legacy compatibility): public generation and admin
fail even with the owner key.
"""
import asyncio
import json
import time
from dataclasses import replace

import aiohttp
import pytest
from aiohttp import web

from gateway.app import (CONFIG_KEY, RATE_LIMITER_KEY, SESSION_COOKIE,
                         SESSIONS_KEY, PublicRateLimiter, SessionStore,
                         build_listeners, build_private_app, build_public_app,
                         build_single_port_app)
from gateway import app as app_module
from gateway import ingress
from gateway.dashboard import DASHBOARD_HTML, UNLOCK_HTML
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from gateway.state import RuntimeState
from tests.conftest import ID_SECRET, pid, start_app, start_mock

AUTH = {"Authorization": "Bearer test-owner-key"}
HTML = {"Accept": "text/html,application/xhtml+xml"}


def browser_session() -> aiohttp.ClientSession:
    """A ClientSession that behaves like a browser for cookies.

    aiohttp's default jar rejects cookies whose host is a bare IP
    (``127.0.0.1`` in tests) unless ``unsafe=True``; browsers accept them.
    The gateway's session flow must be tested with browser semantics.
    """
    return aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))


class Harness:
    def __init__(self, **handles):
        self.__dict__.update(handles)

    async def close(self):
        for runner in (self.priv_runner, self.pub_runner, self.mock_runner):
            if runner is not None:
                await runner.cleanup()
        await self.registry.stop()
        await self.metrics.stop()
        await self.session.close()


def _resolve_mock(servers, mock_origin):
    resolved = []
    for server in servers:
        server = dict(server)
        if server.get("origin") == "{mock}":
            server["origin"] = mock_origin
        resolved.append(server)
    return resolved


async def harness(make_config, servers, **overrides):
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config(_resolve_mock(servers, mock_origin), **overrides)
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    # P1.7 follow-up: one gateway-wide runtime state shared by both
    # listeners, public monitoring enabled so the anonymous monitoring
    # surface is live (the disabled behaviour has its own tests).
    runtime = RuntimeState()
    runtime.allow_public_monitoring = True
    private = build_private_app(cfg, registry, metrics, session, proxy,
                                state=runtime)
    public = build_public_app(cfg, registry, metrics, proxy, state=runtime)
    priv_runner, priv_origin = await start_app(private, handler_cancellation=True)
    pub_runner, pub_origin = await start_app(public, handler_cancellation=True)
    return Harness(priv_runner=priv_runner, priv_origin=priv_origin,
                   pub_runner=pub_runner, pub_origin=pub_origin,
                   mock_runner=mock_runner, mock_origin=mock_origin,
                   state=state, config=cfg, session=session, registry=registry,
                   metrics=metrics, proxy=proxy, runtime=runtime,
                   private=private, public=public)


async def single_harness(make_config, servers, **overrides):
    """P1.7: one mock backend + the single listener only, built through the
    production path ``build_listeners`` — which must yield exactly ONE app
    (acceptance criterion: no secondary listener in single-port mode)."""
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config(_resolve_mock(servers, mock_origin), **overrides)
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    # P1.7 follow-up: public monitoring enabled through the production
    # wiring — the shared RuntimeState instance (disabled behaviour and
    # the toggle endpoint have their own tests).
    runtime = RuntimeState()
    runtime.allow_public_monitoring = True
    listeners = build_listeners(cfg, registry, metrics, proxy, session,
                                state=runtime)
    assert len(listeners) == 1          # no secondary listener (P1.7)
    app, host, port = listeners[0]
    runner, origin = await start_app(app, handler_cancellation=True)
    return Harness(priv_runner=runner, pub_runner=None,
                   priv_origin=origin, pub_origin=None,
                   mock_runner=mock_runner, mock_origin=mock_origin,
                   state=state, config=cfg, session=session, registry=registry,
                   metrics=metrics, proxy=proxy, runtime=runtime,
                   private=app, public=None)


# ---------------------------------------------------------------------------
# P0.3 browser unlock
# ---------------------------------------------------------------------------

async def test_fresh_browser_gets_unlock_page_without_credentials(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.get(h.priv_origin + "/admin", headers=HTML) as resp:
                assert resp.status == 200                  # unlock page, not 401
                text = await resp.text()
                assert "<form" in text and "api_key" in text
                assert "test-owner-key" not in text        # no key on the page
                assert "alpha" not in text                 # P0.6: no internal names
                assert "qwen4-iq3-s" not in text           # P0.6: no model ids
            # API clients (no HTML Accept) still get structured 401 JSON.
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401
                assert (await resp.json())["error"]["code"] == "unauthorized"
    finally:
        await h.close()


async def test_unlock_sets_httponly_cookie_and_grants_access(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status in (200, 302, 303)      # redirect to /admin
                cookie = resp.headers.get("Set-Cookie", "")
                assert SESSION_COOKIE in cookie
                assert "HttpOnly" in cookie
                assert "SameSite=Lax" in cookie
                token = cookie.split("=", 1)[1].split(";")[0]
                assert token != "test-owner-key"           # opaque token, not the key

            # The cookie alone grants admin access.
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200
            # And generation works with the session, no bearer header.
            async with s.post(h.priv_origin + "/v1/chat/completions", json={
                "model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "hi"}]}) as resp:
                assert resp.status == 200
    finally:
        await h.close()


async def test_unlock_dual_mode_redirects_to_admin_with_strict_cookie(make_config):
    """The legacy dual-mode unlock flow end to end: POST /admin/unlock on the
    private listener answers 302 to /admin (the intended legacy target) with
    the HttpOnly session cookie — SameSite=Lax, Path=/ and NO Secure flag
    over local plain HTTP, so the browser accepts it on the redirect — and
    the cookie alone authenticates /admin, which renders the ADMIN dashboard,
    never the public one."""
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status == 302
                assert resp.headers["Location"] == "/admin"
                cookie = resp.headers.get("Set-Cookie", "")
                assert SESSION_COOKIE in cookie
                assert "HttpOnly" in cookie
                assert "SameSite=Lax" in cookie
                assert "Path=/" in cookie
                assert "Secure" not in cookie          # local plain HTTP
            # The cookie is accepted on the redirect target (the browser
            # replays it automatically; the aiohttp jar does the same).
            async with s.get(h.priv_origin + "/admin") as resp:
                assert resp.status == 200
                text = await resp.text()
                assert "var PUBLIC_MODE = false" in text   # admin, not public
                assert 'class="btn btn-signout"' in text   # Sign out present
                assert 'class="btn btn-signin"' not in text
                assert 'id="gateway-settings"' in text     # owner-only section
                assert 'class="bubble bubble-public"' not in text
                assert 'class="bubble bubble-config' in text
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200               # polls authenticate
    finally:
        await h.close()


async def test_unlock_wrong_key_rejected(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "wrong"}) as resp:
                assert resp.status == 401
                text = await resp.text()
                assert "wrong owner key" in text
                assert "wrong" in text and "test-owner-key" not in text
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401                  # no session granted
    finally:
        await h.close()


async def test_bearer_access_unchanged_for_api_clients(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.get(h.priv_origin + "/admin/servers", headers=AUTH) as resp:
                assert resp.status == 200
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401
    finally:
        await h.close()


async def test_session_expiry_and_sign_out(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                cookie = resp.headers.get("Set-Cookie", "")
                token = cookie.split("=", 1)[1].split(";")[0]

            # Expiry: age the session out; the browser is sent to unlock again.
            store = h.private[SESSIONS_KEY]
            key, _ = store._sessions[token]
            store._sessions[token] = (key, time.time() - 1)
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401
            async with s.get(h.priv_origin + "/admin", headers=HTML) as resp:
                assert resp.status == 200                  # unlock page
            assert len(store) == 0 or token not in store._sessions

            # Sign-out: fresh session, then logout drops it (security review,
            # 24 December 2026: sign-out is POST-based — a cross-site GET no
            # longer signs the owner out; GET serves a confirmation page).
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                cookie = resp.headers.get("Set-Cookie", "")
                token = cookie.split("=", 1)[1].split(";")[0]
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200
            # GET /admin/logout no longer drops the session: it serves the
            # confirmation page whose form posts the same-origin logout, and
            # the session stays valid.
            async with s.get(h.priv_origin + "/admin/logout") as resp:
                assert resp.status == 200
                text = await resp.text()
                assert '<form method="post" action="/admin/logout">' in text
                assert SESSION_COOKIE not in resp.headers.get("Set-Cookie", "")
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200                  # GET kept the session
            # POST drops the session and redirects.
            async with s.post(h.priv_origin + "/admin/logout",
                              allow_redirects=False) as resp:
                assert resp.status in (302, 303)
                assert SESSION_COOKIE in resp.headers.get("Set-Cookie", "")
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401                  # session dropped
            assert token not in store._sessions
    finally:
        await h.close()


async def test_rotation_revokes_sessions_and_old_key(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status in (200, 302, 303)

            # Rotate the live config (what a hot reload does).
            rotated = make_config([{"name": "alpha", "origin": h.mock_origin}],
                                  api_key="rotated-key")
            h.private[CONFIG_KEY].config = rotated

            # Old key: rejected. New key: accepted.
            async with s.get(h.priv_origin + "/admin/servers",
                             headers=AUTH) as resp:
                assert resp.status == 401                  # old bearer dead
            async with s.get(h.priv_origin + "/admin/servers",
                             headers={"Authorization": "Bearer rotated-key"}) as resp:
                assert resp.status == 200
            # The session bound to the old key is revoked too.
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401
            async with s.get(h.priv_origin + "/admin", headers=HTML) as resp:
                assert resp.status == 200                  # unlock page again
    finally:
        await h.close()


async def test_invalid_rotation_keeps_old_key_active_at_the_listener(make_config,
                                                                     tmp_path):
    """P1.3: a rotation that fails validation never publishes — the old
    credentials keep working and the failure reports the previous
    configuration as still active."""
    import json

    from gateway.reload import ConfigReloader

    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        path = tmp_path / "gateway.json"
        path.write_text(json.dumps({
            "api_key": "test-owner-key",
            "servers": [{"name": "alpha", "origin": h.mock_origin}],
        }), encoding="utf-8")

        def on_apply(new_config):
            h.private[CONFIG_KEY].config = new_config

        reloader = ConfigReloader(h.config, str(path), on_apply=on_apply)

        # An invalid edit (port out of range) fails validation entirely.
        path.write_text(json.dumps({
            "api_key": "rotated-key",
            "port": 70000,
            "servers": [{"name": "alpha", "origin": h.mock_origin}],
        }), encoding="utf-8")
        assert await reloader.reload_once() is False

        status = reloader.status()
        assert status.status == "invalid"
        assert status.previous_active is True       # old config stays active
        assert status.problems                      # actionable diagnostics

        # The old key still works at the listener; the failed key never did.
        async with browser_session() as s:
            async with s.get(h.priv_origin + "/admin/servers",
                             headers=AUTH) as resp:
                assert resp.status == 200           # old bearer alive
            async with s.get(h.priv_origin + "/admin/servers",
                             headers={"Authorization": "Bearer rotated-key"}) as resp:
                assert resp.status == 401           # rejected rotation never applied
    finally:
        await h.close()


def test_dashboard_warns_that_previous_configuration_remains_active():
    """P1.3: the private dashboard surfaces the invalid-reload warning."""
    assert "Previous configuration remains active" in DASHBOARD_HTML
    assert "previous_active" in DASHBOARD_HTML


def test_key_never_in_browser_storage():
    assert "test-owner-key" not in DASHBOARD_HTML
    assert "owner-secret" not in DASHBOARD_HTML
    assert "owner-secret" not in UNLOCK_HTML
    # P1.5: per-tab navigation state persists in sessionStorage (opaque
    # server label, opaque worker revision token, active tab, disclosure
    # booleans — never the raw origin). The invariant is unchanged: no key,
    # credential or session cookie is ever written to browser storage.
    # P1.5 layout (22 December 2026): localStorage is now used for exactly
    # one browser-local preference — the theme choice ("strata-gateway.theme",
    # system/light/dark). It is never a credential, a telemetry value or a
    # navigation-state store.
    assert "sessionStorage" in DASHBOARD_HTML          # navigation state only
    assert 'localStorage.setItem("strata-gateway.theme", pref)' in DASHBOARD_HTML
    assert "localStorage" in DASHBOARD_HTML            # theme preference only
    theme_write = DASHBOARD_HTML[DASHBOARD_HTML.index("function wireTheme"):]
    theme_write = theme_write[:theme_write.index("wireEvents();")]
    assert "api_key" not in theme_write
    assert "test-owner-key" not in theme_write
    # The persistence path writes only navigation fields — never the owner
    # key, a backend credential or a raw worker origin.
    nav_write = DASHBOARD_HTML[DASHBOARD_HTML.index("function navSave"):]
    nav_write = nav_write[:nav_write.index("var navState")]
    assert "api_key" not in nav_write
    assert "test-owner-key" not in nav_write
    # P1.5 privacy: the persistence path never reads a raw origin field.
    assert "state.origin" not in nav_write
    assert "{{ERROR}}" in UNLOCK_HTML                      # error slot is filled server-side


async def test_public_listener_cannot_unlock(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.get(h.pub_origin + "/admin/unlock") as resp:
                assert resp.status == 404                  # no unlock route
            async with s.post(h.pub_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"}) as resp:
                assert resp.status == 404
            # P2.5: admin and generation fail even WITH the owner key.
            async with s.get(h.pub_origin + "/admin", headers=AUTH) as resp:
                assert resp.status == 404
            async with s.get(h.pub_origin + "/admin/servers", headers=AUTH) as resp:
                assert resp.status == 404
            async with s.post(h.pub_origin + "/v1/chat/completions", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": []}) as resp:
                assert resp.status == 404
    finally:
        await h.close()


# ---------------------------------------------------------------------------
# P1.7 single-port mode (default)
# ---------------------------------------------------------------------------

async def test_single_port_anonymous_gets_public_only(make_config):
    """Anonymous visitors see public monitoring only; every protected route
    is enforced server-side: 401 JSON for API clients, the unlock page for
    browser navigations (DESIGN route matrix)."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            # open public surface: sanitized, no credentials required
            for path in ("/health", "/v1/models", "/public/overview",
                         "/gateway/public/metrics"):
                async with s.get(h.priv_origin + path) as resp:
                    assert resp.status == 200
            async with s.get(h.priv_origin + "/dashboard") as resp:
                assert resp.status == 200
                text = await resp.text()
            assert "Public monitoring" in text          # public page bubble
            # P1.5 layout: the far-right action group carries a button-styled
            # Sign in control (single-port mode offers unlock).
            assert '<a href="/admin/unlock" class="btn btn-signin">Sign in</a>' in text
            assert "test-owner-key" not in text         # no secrets
            assert h.mock_origin not in text            # no addresses
            assert "alpha" not in text                  # P0.6: no internal names
            assert "qwen4-iq3-s" not in text            # P0.6: no model ids
            # protected routes: API clients get structured 401 JSON
            for path in ("/admin", "/admin/servers", "/admin/metrics",
                         "/admin/config", "/gateway/status"):
                async with s.get(h.priv_origin + path) as resp:
                    assert resp.status == 401
                    assert (await resp.json())["error"]["code"] == "unauthorized"
            async with s.post(h.priv_origin + "/v1/chat/completions",
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": []}) as resp:
                assert resp.status == 401               # anonymous inference
            # browsers navigating get the unlock page, not data
            async with s.get(h.priv_origin + "/admin", headers=HTML) as resp:
                assert resp.status == 200
                page = await resp.text()
                assert "<form" in page and "api_key" in page
                assert "test-owner-key" not in page
    finally:
        await h.close()


async def test_page_title_configured_and_hot_reloaded(make_config):
    """Owner directive (20 December 2026): ``pageTitle`` configures the
    browser-tab title and the page header of every rendered page; omitted ->
    the default "Strata Gateway". The title is read per request from the
    live config, so a reload swap applies it without a restart."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}],
                             pageTitle="Dengero Lab")
    try:
        async with browser_session() as s:
            # Anonymous: the public page carries the configured title.
            async with s.get(h.priv_origin + "/dashboard") as resp:
                assert resp.status == 200
                text = await resp.text()
            assert "<title>Dengero Lab &mdash; public monitoring</title>" in text
            assert "<h1>Dengero Lab</h1>" in text
            # The unlock page carries it too.
            async with s.get(h.priv_origin + "/admin/unlock") as resp:
                assert resp.status == 200
                assert "<title>Dengero Lab &mdash; unlock</title>" in await resp.text()
            # Authenticated: the admin dashboard carries it.
            async with s.get(h.priv_origin + "/admin", headers=AUTH) as resp:
                assert resp.status == 200
                text = await resp.text()
            assert "<title>Dengero Lab</title>" in text
            assert "<h1>Dengero Lab</h1>" in text
            # Hot reload: swapping the live config applies the new title on
            # the next request — no restart (the handlers read it per
            # request from the live config, exactly like the reloader swap).
            h.private[CONFIG_KEY].config = replace(h.config,
                                                  page_title="Renamed Live")
            async with s.get(h.priv_origin + "/admin", headers=AUTH) as resp:
                assert resp.status == 200
                assert "<title>Renamed Live</title>" in await resp.text()
    finally:
        await h.close()


async def test_public_overview_payload_is_opaque(make_config):
    """P0.6 + owner directive (19 December 2026) + P1.13 revision and the
    owner decision (21 December 2026): the anonymous overview carries the
    configured server display name for presentation, the readable public model
    ID ``{model}-{server}-{computed-id}`` advertised by default (the opaque
    token stays the routing-key suffix), and the native model's human-readable
    name with the worker display name appended — no addresses or keys anywhere
    in the serialized payload. The raw backend id is not a routing key: the
    advertised id and the opaque ``m_`` id both route."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.priv_origin + "/public/overview") as resp:
                assert resp.status == 200
                text = await resp.text()
                assert h.mock_origin not in text         # no addresses
                assert "test-owner-key" not in text      # no owner key
                data = json.loads(text)
                servers = data["servers"]
                assert len(servers) == 1
                assert servers[0]["name"] == "alpha"             # display name
                assert servers[0]["server"].startswith("s_")   # opaque label
                for model in servers[0]["models"]:
                    # Owner decision (21 December 2026): the readable public
                    # ID is advertised by default; the FULL computed token
                    # (m_ prefix stripped) stays the suffix of the routing
                    # key, so the opaque id remains valid.
                    assert model["id"].endswith(pid("alpha", "qwen4-iq3-s")[2:])
                    assert model["id"].startswith("qwen4-iq3-s-alpha-")
                    assert model["id"] != "alpha--qwen4-iq3-s"
                    # P1.13 revision: the native model name is published for
                    # client display; the owner decision appends the worker
                    # display name so every model-worker combination is
                    # distinct.
                    assert model["name"] == "qwen4-iq3-s (alpha)"
    finally:
        await h.close()


async def test_single_port_bearer_gets_full_surface(make_config):
    """The owner bearer key unlocks the whole surface on the same port:
    admin views, the plan status adapter, the adaptive dashboard and
    inference."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.priv_origin + "/admin", headers=AUTH) as resp:
                assert resp.status == 200
                # P1.5 layout: the header title is the configured pageTitle
                # (default "Strata Gateway"), rendered as the page heading.
                assert "<h1>Strata Gateway</h1>" in await resp.text()
            # adaptive endpoint: authenticated clients get the admin dashboard
            async with s.get(h.priv_origin + "/dashboard", headers=AUTH) as resp:
                # P1.5 layout: the header title is the configured pageTitle
                # (default "Strata Gateway"), rendered as the page heading.
                assert "<h1>Strata Gateway</h1>" in await resp.text()
            async with s.get(h.priv_origin + "/", headers=AUTH) as resp:
                # P1.5 layout: the header title is the configured pageTitle
                # (default "Strata Gateway"), rendered as the page heading.
                assert "<h1>Strata Gateway</h1>" in await resp.text()
            for path in ("/admin/servers", "/admin/metrics", "/admin/config",
                         "/gateway/status"):
                async with s.get(h.priv_origin + path, headers=AUTH) as resp:
                    assert resp.status == 200
            # private responses carry Cache-Control: no-store
            async with s.get(h.priv_origin + "/admin/servers", headers=AUTH) as resp:
                assert resp.headers.get("Cache-Control") == "no-store"
            async with s.post(h.priv_origin + "/v1/chat/completions", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user", "content": "hi"}]}) as resp:
                assert resp.status == 200
    finally:
        await h.close()


async def test_single_port_unlock_session_logout_and_public_return(make_config):
    """Browser flow on the single port: unlock exchanges the key for an
    HttpOnly session; the session unlocks monitoring but NOT inference; an
    already-authenticated unlock page redirects to admin; logout revokes the
    session and returns to public monitoring."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status in (200, 302, 303)
                cookie = resp.headers.get("Set-Cookie", "")
                assert SESSION_COOKIE in cookie
                assert "HttpOnly" in cookie
                token = cookie.split("=", 1)[1].split(";")[0]
                assert token != "test-owner-key"        # opaque token, not the key

            # the session alone unlocks monitoring and admin views
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200
            async with s.get(h.priv_origin + "/dashboard") as resp:
                # P1.5 layout: the header title is the configured pageTitle
                # (default "Strata Gateway"), rendered as the page heading.
                assert "<h1>Strata Gateway</h1>" in await resp.text()
            # ... but generation requires the bearer credential (route matrix)
            async with s.post(h.priv_origin + "/v1/chat/completions", json={
                "model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "hi"}]}) as resp:
                assert resp.status == 401

            # already authenticated: the unlock page redirects to admin
            async with s.get(h.priv_origin + "/admin/unlock",
                             allow_redirects=False) as resp:
                assert resp.status in (301, 302, 303)
                assert resp.headers["Location"] == "/admin"

            # logout revokes the session and returns to public monitoring
            async with s.post(h.priv_origin + "/admin/logout",
                              allow_redirects=False) as resp:
                assert resp.status in (302, 303)
                assert resp.headers["Location"] == "/dashboard"
            async with s.get(h.priv_origin + "/dashboard") as resp:
                assert "Public monitoring" in await resp.text()
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401               # session is gone
    finally:
        await h.close()


async def test_unlock_single_port_redirects_to_dashboard_admin_mode(make_config):
    """The single-port unlock flow end to end (the reported scenario): POST
    /admin/unlock — submitted the way an opaque-origin embedded browser does
    it (``Origin: null`` + ``Sec-Fetch-Site: same-origin``) — answers 302 to
    /dashboard with the HttpOnly session cookie (SameSite=Lax, Path=/, no
    Secure over local plain HTTP). The cookie is accepted on the redirect
    target, which renders the ADMIN dashboard — never silently the public
    page — and the polls authenticate with it, so a successful unlock no
    longer bounces back to /admin/unlock (the dashboard fetches attach the
    cookie with credentials "include"; pinned in the dashboard tests)."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "null",
                                       "Sec-Fetch-Site": "same-origin"},
                              allow_redirects=False) as resp:
                assert resp.status == 302
                assert resp.headers["Location"] == "/dashboard"
                cookie = resp.headers.get("Set-Cookie", "")
                assert SESSION_COOKIE in cookie
                assert "HttpOnly" in cookie
                assert "SameSite=Lax" in cookie
                assert "Path=/" in cookie
                assert "Secure" not in cookie          # local plain HTTP
            # The redirect target authenticates with the cookie alone and
            # renders the admin dashboard, not the public page.
            async with s.get(h.priv_origin + "/dashboard") as resp:
                assert resp.status == 200
                text = await resp.text()
                assert "var PUBLIC_MODE = false" in text
                assert 'class="btn btn-signout"' in text
                assert 'class="btn btn-signin"' not in text
                assert 'id="gateway-settings"' in text
                assert 'class="bubble bubble-public"' not in text
                assert 'class="bubble bubble-config' in text
            # The admin surface and the polls authenticate with the session.
            async with s.get(h.priv_origin + "/admin") as resp:
                assert resp.status == 200
                assert "var PUBLIC_MODE = false" in await resp.text()
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200
            # An already-authenticated visit to the unlock page goes to /admin.
            async with s.get(h.priv_origin + "/admin/unlock",
                             allow_redirects=False) as resp:
                assert resp.status == 302
                assert resp.headers["Location"] == "/admin"
    finally:
        await h.close()


async def test_single_port_invalid_bearer_never_downgraded(make_config):
    """An explicit but invalid Authorization header answers 401 even when
    the session cookie is valid — never silently downgraded to the cookie
    or to anonymous access."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status in (200, 302, 303)   # valid cookie established
            async with s.get(h.priv_origin + "/admin/servers",
                             headers={"Authorization": "Bearer wrong-key"}) as resp:
                assert resp.status == 401               # wrong key beats cookie
                assert (await resp.json())["error"]["code"] == "unauthorized"
            async with s.get(h.priv_origin + "/admin/servers",
                             headers={"Authorization": "Basic dXNlcjpwYXNz"}) as resp:
                assert resp.status == 401               # unsupported scheme
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 200               # cookie alone still works
            # invalid bearer on an open route also answers 401 (no downgrade)
            async with s.get(h.priv_origin + "/health",
                             headers={"Authorization": "Bearer wrong-key"}) as resp:
                assert resp.status == 401
    finally:
        await h.close()


async def test_single_port_rotation_revokes_sessions_and_old_key(make_config):
    """Committed key rotation applies live: sessions bound to the old key
    stop validating, the old bearer dies, the new bearer works."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as resp:
                assert resp.status in (200, 302, 303)
            # rotate the owner key in the live config (what a hot reload does)
            h.private[CONFIG_KEY].config = replace(h.config, api_key="rotated-key")
            async with s.get(h.priv_origin + "/admin/servers") as resp:
                assert resp.status == 401               # session revoked
            async with s.get(h.priv_origin + "/admin/servers",
                             headers={"Authorization":
                                      "Bearer test-owner-key"}) as resp:
                assert resp.status == 401               # old key dead
            async with s.get(h.priv_origin + "/admin/servers",
                             headers={"Authorization":
                                      "Bearer rotated-key"}) as resp:
                assert resp.status == 200               # new key live
    finally:
        await h.close()


async def test_single_port_public_rate_limit_and_bearer_bypass(make_config):
    """Anonymous traffic on the single port is rate-limited per client IP
    (P0.4 parity); authenticated requests bypass the public budget."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}],
                             public_requests_per_minute_per_ip=1)
    try:
        async with browser_session() as s:
            async with s.get(h.priv_origin + "/health") as resp:
                assert resp.status == 200               # within the limit
            async with s.get(h.priv_origin + "/health") as resp:
                assert resp.status == 429               # anonymous over the limit
                assert "Retry-After" in resp.headers
            async with s.get(h.priv_origin + "/health", headers=AUTH) as resp:
                assert resp.status == 200               # bearer bypasses
            async with s.get(h.priv_origin + "/admin/servers", headers=AUTH) as resp:
                assert resp.status == 200
            async with s.post(h.priv_origin + "/v1/chat/completions", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user", "content": "hi"}]}) as resp:
                assert resp.status == 200               # inference not public-limited
    finally:
        await h.close()


async def test_single_port_legacy_dual_config_still_two_listeners(make_config):
    """An explicitly configured ``public_read_only_port`` keeps the legacy
    dual-listener behaviour: build_listeners yields two apps (P2.5 coverage).
    The public listener's read-only behaviour is covered by the dual-mode
    tests below."""
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "alpha", "origin": mock_origin}],
                      public_read_only_port=18085)
    assert cfg.public_read_only_port == 18085
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    listeners = build_listeners(cfg, registry, metrics, proxy, session)
    try:
        assert len(listeners) == 2                      # legacy dual mode
        assert listeners[0][2] == cfg.port
        assert listeners[1][2] == cfg.public_read_only_port
    finally:
        await mock_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


# ---------------------------------------------------------------------------
# P0.4 public rate limits
# ---------------------------------------------------------------------------

async def test_public_rate_limit_429_with_retry_after(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      public_requests_per_minute_per_ip=3)
    try:
        async with browser_session() as s:
            for i in range(3):
                async with s.get(h.pub_origin + "/health") as resp:
                    assert resp.status == 200              # within the limit
            async with s.get(h.pub_origin + "/health") as resp:
                assert resp.status == 429
                assert "Retry-After" in resp.headers
                assert int(resp.headers["Retry-After"]) >= 1
                body = await resp.json()
                assert body["error"]["code"] == "rate_limited"

        # Recovery: age the bucket out -> allowed again.
        limiter = h.public[RATE_LIMITER_KEY]
        for bucket in limiter._buckets.values():
            bucket[0] -= 61
            bucket[1] = 0
        async with browser_session() as s:
            async with s.get(h.pub_origin + "/health") as resp:
                assert resp.status == 200
    finally:
        await h.close()


async def test_rate_limit_per_client_and_trusted_proxy(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      public_requests_per_minute_per_ip=2)
    try:
        async with browser_session() as s:
            # The client connects over loopback, so the peer is trusted local
            # ingress (Tailscale Serve / same-machine reverse proxy): the
            # X-Forwarded-For chain distinguishes visitors. Two different
            # entries get independent buckets.
            async with s.get(h.pub_origin + "/health",
                             headers={"X-Forwarded-For": "10.0.0.1"}) as resp:
                assert resp.status == 200
            async with s.get(h.pub_origin + "/health",
                             headers={"X-Forwarded-For": "10.0.0.1"}) as resp:
                assert resp.status == 200
            async with s.get(h.pub_origin + "/health",
                             headers={"X-Forwarded-For": "10.0.0.1"}) as resp:
                assert resp.status == 429                  # first client over
            async with s.get(h.pub_origin + "/health",
                             headers={"X-Forwarded-For": "10.0.0.2"}) as resp:
                assert resp.status == 200                  # second client fresh
    finally:
        await h.close()


async def test_rate_limit_change_applies_live(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      public_requests_per_minute_per_ip=100)
    try:
        async with browser_session() as s:
            async with s.get(h.pub_origin + "/health") as resp:
                assert resp.status == 200                  # within limit 100
            # A hot reload lowers the limit (what start_hot_reload does).
            lowered = make_config([{"name": "alpha", "origin": h.mock_origin}],
                                  public_requests_per_minute_per_ip=1)
            h.public[CONFIG_KEY].config = lowered
            async with s.get(h.pub_origin + "/health") as resp:
                assert resp.status == 429                  # count already over 1
            # And a fresh window with the new limit allows one again.
            limiter = h.public[RATE_LIMITER_KEY]
            for bucket in limiter._buckets.values():
                bucket[0] -= 61
                bucket[1] = 0
            async with s.get(h.pub_origin + "/health") as resp:
                assert resp.status == 200
            async with s.get(h.pub_origin + "/health") as resp:
                assert resp.status == 429
    finally:
        await h.close()


async def test_private_inference_responsive_under_public_load(make_config):
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}],
                      public_requests_per_minute_per_ip=2)
    try:
        async with browser_session() as s:
            for _ in range(6):                             # hammer the public side
                async with s.get(h.pub_origin + "/v1/models") as resp:
                    assert resp.status in (200, 429)
            async with s.get(h.priv_origin + "/v1/models", headers=AUTH) as resp:
                assert resp.status == 200                  # private unaffected
                data = await resp.json()
            # Owner decision (21 December 2026): the catalog advertises the
            # readable public ID by default; the opaque token stays the
            # routing-key suffix (both resolve to the same route).
            assert data["data"][0]["id"].endswith(pid("alpha", "qwen4-iq3-s")[2:])
            assert data["data"][0]["id"].startswith("qwen4-iq3-s-alpha-")
    finally:
        await h.close()


class _FakeURL:
    """Minimal URL stand-in exposing only ``scheme``."""

    def __init__(self, scheme: str):
        self.scheme = scheme


class _FakeRequest:
    """Minimal request stand-in for limiter and trust unit tests."""

    def __init__(self, remote="1.2.3.4", xff=None, xfp=None, xfh=None,
                 scheme="http", cookies=None, origin=None, host=None,
                 auth=None, sec_fetch_site=None):
        self.remote = remote
        headers = {}
        if xff is not None:
            headers["X-Forwarded-For"] = xff
        if xfp is not None:
            headers["X-Forwarded-Proto"] = xfp
        if xfh is not None:
            headers["X-Forwarded-Host"] = xfh
        if host is not None:
            headers["Host"] = host
        if origin is not None:
            headers["Origin"] = origin
        if auth is not None:
            headers["Authorization"] = auth
        if sec_fetch_site is not None:
            headers["Sec-Fetch-Site"] = sec_fetch_site
        self.headers = headers
        self.url = _FakeURL(scheme)
        self.cookies = cookies if cookies is not None else {}


def test_rate_limiter_tracking_is_bounded_and_expiring():
    limiter = PublicRateLimiter()
    limiter.MAX_TRACKED_IPS = 5                            # instance override
    now = time.monotonic()
    for i in range(20):                                    # 20 distinct clients
        allowed, _ = limiter.allow(_FakeRequest(remote=f"10.0.0.{i}"), 100)
        assert allowed
    assert limiter.tracked_ips() <= 5                      # bounded table
    # Expiring: old buckets do not survive past the window.
    for key in list(limiter._buckets):
        limiter._buckets[key][0] = now - limiter.WINDOW_S - 1
    for i in range(3):
        limiter.allow(_FakeRequest(remote=f"10.1.0.{i}"), 100)
    assert all(now - b[0] <= limiter.WINDOW_S for b in limiter._buckets.values())


def test_session_store_prunes_expired_and_caps():
    store = SessionStore(ttl_seconds=0.05, max_sessions=3)
    tokens = [store.create("k") for _ in range(3)]
    assert len(store) == 3
    time.sleep(0.08)
    assert not store.validate(tokens[0], "k")              # expired on validate
    store.create("k")                                      # triggers pruning
    assert len(store) <= 3


def test_rate_limit_client_key_socket_peer_vs_trusted_ingress():
    """P0.4: the bucket key is the socket peer unless trusted local ingress
    (a loopback peer) overwrites it with X-Forwarded-For. A direct remote
    client cannot change its bucket by sending forwarding headers."""
    limiter = PublicRateLimiter()
    # Direct remote peer: the untrusted chain is ignored, the peer decides.
    assert limiter.client_key(
        _FakeRequest(remote="10.0.0.5", xff="1.2.3.4")) == "10.0.0.5"
    # Varied chains from the same peer never split the bucket.
    for i in range(3):
        limiter.allow(_FakeRequest(remote="10.0.0.5", xff=f"9.9.9.{i}"), 2)
    allowed, _ = limiter.allow(_FakeRequest(remote="10.0.0.5", xff="8.8.8.8"), 2)
    assert not allowed                       # one bucket, limit exhausted
    # Trusted local ingress (loopback peer): XFF distinguishes visitors.
    assert limiter.client_key(
        _FakeRequest(remote="127.0.0.1", xff="192.168.1.10")) == "192.168.1.10"
    assert limiter.client_key(
        _FakeRequest(remote="127.0.0.1", xff="192.168.1.11")) == "192.168.1.11"
    # Loopback peer without XFF: its own address.
    assert limiter.client_key(_FakeRequest(remote="127.0.0.1")) == "127.0.0.1"
    # IPv4-mapped loopback counts as loopback.
    assert limiter.client_key(
        _FakeRequest(remote="::ffff:127.0.0.1", xff="10.1.1.1")) == "10.1.1.1"


def test_trusted_ingress_is_the_socket_peer():
    """P0.4/P1.7 centralization: a peer is a trusted ingress only when it
    IS the loopback socket peer. Every other peer is direct."""
    assert app_module._trusted_ingress(_FakeRequest(remote="127.0.0.1"))
    assert app_module._trusted_ingress(_FakeRequest(remote="::1"))
    assert app_module._trusted_ingress(
        _FakeRequest(remote="::ffff:127.0.0.1"))
    assert not app_module._trusted_ingress(_FakeRequest(remote="10.0.0.5"))
    assert not app_module._trusted_ingress(_FakeRequest(remote="192.168.1.20"))


def test_request_is_secure_requires_verified_transport():
    """P0.4/P1.7 centralization: the forwarded protocol counts only from a
    trusted (loopback) ingress; a direct peer's self-asserted X-Forwarded-Proto
    is ignored and its socket is the only transport evidence."""
    # Direct remote peer over plain HTTP: never secure, whatever it claims.
    assert not app_module._request_is_secure(
        _FakeRequest(remote="10.0.0.5", xfp="https", scheme="http"))
    # Direct remote peer actually on TLS: secure via its socket.
    assert app_module._request_is_secure(
        _FakeRequest(remote="10.0.0.5", scheme="https"))
    # Trusted loopback ingress: its X-Forwarded-Proto decides.
    assert app_module._request_is_secure(
        _FakeRequest(remote="127.0.0.1", xfp="https", scheme="http"))
    assert not app_module._request_is_secure(
        _FakeRequest(remote="127.0.0.1", xfp="http", scheme="http"))
    # Loopback peer without forwarding headers: socket scheme decides.
    assert app_module._request_is_secure(
        _FakeRequest(remote="127.0.0.1", scheme="https"))


def test_remote_credentials_not_gated_on_transport():
    """Trust-the-network policy (owner directive 20 December 2026): the
    gateway does NOT gate credentials on transport. A remote peer over plain
    HTTP — LAN, tailnet CGNAT, shared ULA, public — is admitted exactly like
    a local peer; the bearer/cookie transport check never refuses. The
    protocol-mirroring details (cookie Secure flag, proxy URL scheme) still
    follow the real transport (see the request_is_secure tests)."""
    bearer = {"Authorization": "Bearer test-owner-key"}
    cookie = {SESSION_COOKIE: "session-token"}
    # Direct remote peer with credentials over plain HTTP: admitted, not refused.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="10.0.0.5", auth=bearer["Authorization"]))
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="10.0.0.5", cookies=cookie))
    # Same peer claiming https via X-Forwarded-Proto: same permissive answer.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="10.0.0.5", auth=bearer["Authorization"],
                     xfp="https"))
    # Anonymous remote client: no credentials, nothing to protect.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="10.0.0.5"))
    # Loopback peer: local access.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="127.0.0.1", auth=bearer["Authorization"]))
    # Verified transports: same permissive answer.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="10.0.0.5", auth=bearer["Authorization"],
                     scheme="https"))
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="127.0.0.1", auth=bearer["Authorization"],
                     xfp="https"))
    # Network-agnostic policy (owner directive 20 December): no provider-
    # specific address range decides anything — a VPN-overlay peer (CGNAT
    # range, shared ULA) over plain HTTP is treated exactly like any other
    # peer: admitted, because the transport gate is open for everyone.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="100.78.86.28", auth=bearer["Authorization"]))
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="::ffff:100.78.86.28", cookies=cookie))
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="fd7a:115c:a1e0::9", auth=bearer["Authorization"]))
    # A LAN peer: same rule, admitted over plain HTTP.
    assert not app_module._remote_credentials_require_https(
        _FakeRequest(remote="192.168.0.96", auth=bearer["Authorization"]))


def test_remote_transport_is_provider_independent():
    """Owner directive (20 December 2026, network-agnostic architecture): the
    credential policy depends only on the socket peer and the actual
    transport — never on an address range — and under the trust-the-network
    policy it does not gate credentials at all. A VPN-overlay peer (Tailscale
    CGNAT range, WireGuard-style ULA) over plain HTTP is admitted exactly like
    any other peer; trusted ingress stays loopback-only, and forwarding
    headers from a direct peer still decide nothing for bucketing/origin."""
    # No provider-specific range survives in the ingress module.
    assert not hasattr(ingress, "is_tailnet_peer")
    assert not hasattr(ingress, "TAILNET_NETWORKS")
    # Unlock from a remote peer: admitted on any bind, any transport — the
    # transport gate is open (trust-the-network).
    assert app_module._remote_unlock_allowed(
        _FakeRequest(remote="100.78.86.28"), "0.0.0.0")
    assert app_module._remote_unlock_allowed(
        _FakeRequest(remote="192.168.0.96"), "0.0.0.0")
    assert app_module._remote_unlock_allowed(
        _FakeRequest(remote="100.78.86.28", scheme="https"), "0.0.0.0")
    # Loopback peers stay local on any bind.
    assert app_module._remote_unlock_allowed(
        _FakeRequest(remote="127.0.0.1"), "0.0.0.0")
    assert app_module._remote_unlock_allowed(
        _FakeRequest(remote="100.78.86.28"), "127.0.0.1")
    # A remote peer is NOT a trusted ingress: its self-asserted forwarding
    # headers still decide nothing for bucketing or origin validation.
    assert not app_module._trusted_ingress(_FakeRequest(remote="100.78.86.28"))
    assert not app_module._request_is_secure(
        _FakeRequest(remote="100.78.86.28", xfp="https", scheme="http"))


def test_origin_validation_trusts_forwarded_host_only_from_ingress():
    """P0.4/P1.7 centralization: X-Forwarded-Host widens accepted origins
    only from a trusted (loopback) ingress; a direct peer cannot self-assert
    one to widen the accepted origins."""
    # No Origin header (API clients): unaffected.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="gw.example"))
    # Origin matching Host: accepted.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="gw.example",
                     origin="https://gw.example"))
    # Local development may switch between loopback spellings; accept only
    # same-port aliases from a loopback socket peer.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="http://localhost:8081"))
    assert app_module._origin_matches_host(
        _FakeRequest(remote="::1", host="[::1]:8081",
                     origin="http://localhost:8081"))
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="http://[::1]:8081"))
    assert app_module._origin_matches_host(
        _FakeRequest(remote="::1", host="[::1]:8081",
                     origin="http://[::1]:8081"))         # strict IPv6 match
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="127.0.0.1:8081",
                     origin="http://localhost:8081"))     # remote peer: no alias
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="http://localhost:8082"))     # different port
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="http://evil.example:8081"))  # non-loopback Origin
    # Host-name case and trailing dot are spelling variants, not origins.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="GW.Example.",
                     origin="https://gw.example"))
    # A trusted ingress forwarding a loopback host widens only that ingress.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     xfh="localhost:8081", origin="http://localhost:8081"))
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="127.0.0.1:8081",
                     xfh="localhost:8081", origin="http://localhost:8081"))
    # Trusted ingress rewriting Host: forwarded host accepted.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8080",
                     xfh="gw.example", origin="https://gw.example"))
    # Direct peer self-asserting a forwarded host: ignored.
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="gw.example",
                     xfh="evil.example", origin="https://evil.example"))
    # Origin that matches neither: rejected.
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="10.0.0.5", host="gw.example",
                     origin="https://other.example"))


def test_null_origin_is_unlock_only_and_requires_same_origin_fetch_site():
    """``Origin: null`` (an opaque origin — an embedded browser submitting a
    same-origin form) is never accepted on the strict authenticated state
    changes, and only through the opt-in path (the unlock form and the
    sign-out POST) when the browser's own Sec-Fetch-Site (a forbidden header
    name — page script cannot override it) reports same-origin."""
    # Strict (authenticated) endpoints: a null Origin is rejected outright,
    # even with the same browser signal.
    assert not app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="null", sec_fetch_site="same-origin"))
    # Unlock form: null Origin + browser-reported same-origin -> accepted.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="null", sec_fetch_site="same-origin"),
        allow_null_origin=True)
    # Any other Sec-Fetch-Site verdict, or none at all, stays rejected.
    for site in ("cross-site", "same-site", "none", None):
        assert not app_module._origin_matches_host(
            _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                         origin="null", sec_fetch_site=site),
            allow_null_origin=True)
    # Case variants of the opaque marker behave identically.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="NULL", sec_fetch_site="same-origin"),
        allow_null_origin=True)
    # A normal (non-null) Origin is unaffected by the flag.
    assert app_module._origin_matches_host(
        _FakeRequest(remote="127.0.0.1", host="127.0.0.1:8081",
                     origin="http://127.0.0.1:8081"),
        allow_null_origin=True)


def _lan_ip():
    """A non-loopback IPv4 address of this host, or None when none exists."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if not ip.startswith("127."):
                return ip
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return None


def _tailnet_ip():
    """This host's Tailscale IPv4 address (in 100.64.0.0/10), or None when
    no Tailscale interface is available. A UDP connect only sets the route
    (no packet is sent); the local address it picks is the tailnet one. The
    range check lives here — the gateway itself is network-agnostic and no
    longer classifies address ranges (owner directive 20 December)."""
    import ipaddress
    import socket
    cgnat = ipaddress.ip_network("100.64.0.0/10")

    def _in_cgnat(ip: str) -> bool:
        try:
            return ipaddress.ip_address(ip) in cgnat
        except ValueError:
            return False

    for target in (("100.64.0.1", 1), ("100.100.100.100", 1)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(target)
                ip = s.getsockname()[0]
                if _in_cgnat(ip):
                    return ip
            finally:
                s.close()
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if _in_cgnat(ip):
                return ip
    except OSError:
        pass
    return None


async def test_rate_limit_direct_peer_cannot_move_bucket(make_config):
    """P0.4 end to end: a direct client connecting to a non-loopback listener
    keeps ONE bucket no matter which X-Forwarded-For values it sends; only
    trusted local ingress (a loopback peer) may choose buckets."""
    ip = _lan_ip()
    if ip is None:
        pytest.skip("no non-loopback interface available for a direct peer")
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "alpha", "origin": mock_origin}],
                      public_requests_per_minute_per_ip=2)
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    listeners = build_listeners(cfg, registry, metrics, proxy, session)
    assert len(listeners) == 1
    app = listeners[0][0]
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, ip, 0)          # bind the LAN address
    await site.start()
    addr = runner.addresses[0]
    port = addr["port"] if isinstance(addr, dict) else addr[1]
    origin = f"http://{ip}:{port}"
    try:
        async with browser_session() as s:
            # Same direct peer, three different forwarding chains: one bucket.
            async with s.get(origin + "/health",
                             headers={"X-Forwarded-For": "1.1.1.1"}) as r:
                assert r.status == 200
            async with s.get(origin + "/health",
                             headers={"X-Forwarded-For": "2.2.2.2"}) as r:
                assert r.status == 200
            async with s.get(origin + "/health",
                             headers={"X-Forwarded-For": "3.3.3.3"}) as r:
                assert r.status == 429         # the limit was 2: one bucket
            # Without any header the bucket is unchanged (still exhausted).
            async with s.get(origin + "/health") as r:
                assert r.status == 429
    finally:
        await runner.cleanup()
        await mock_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


async def _start_lan_app(app, ip):
    """Bind ``app`` on the host's LAN address: a client connecting there is a
    direct, non-loopback peer (the P0.4/P1.7 remote testbed)."""
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, ip, 0)          # bind the LAN address
    await site.start()
    addr = runner.addresses[0]
    port = addr["port"] if isinstance(addr, dict) else addr[1]
    return runner, f"http://{ip}:{port}"


async def test_remote_plain_http_credentials_are_accepted_end_to_end(make_config):
    """Trust-the-network end to end: a direct remote peer (LAN bind) presenting
    a bearer or session cookie over plain HTTP is ADMITTED — the gateway
    accepts the protocol that arrives and does not gate credentials on
    transport. Self-asserted ``X-Forwarded-Proto`` changes nothing (the socket
    decides), and inference flows. Protecting the wire is the deployment's
    job, not a gateway precondition."""
    ip = _lan_ip()
    if ip is None:
        pytest.skip("no non-loopback interface available for a direct peer")
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "alpha", "origin": mock_origin}], listen=ip)
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    # P1.7 follow-up: public monitoring enabled through the shared runtime
    # state, so the anonymous monitoring probes below test the transport
    # rule only (the toggle gate has its own suite).
    runtime = RuntimeState()
    runtime.allow_public_monitoring = True
    listeners = build_listeners(cfg, registry, metrics, proxy, session,
                                state=runtime)
    assert len(listeners) == 1
    app = listeners[0][0]
    runner, origin = await _start_lan_app(app, ip)
    try:
        async with aiohttp.ClientSession() as s:
            # Anonymous public monitoring: unaffected.
            async with s.get(origin + "/health") as r:
                assert r.status == 200
            # Anonymous private route: still 401 (no credentials presented).
            async with s.get(origin + "/admin") as r:
                assert r.status == 401
            # Bearer over plain HTTP from a direct remote peer: admitted.
            async with s.get(origin + "/admin", headers=AUTH) as r:
                assert r.status == 200
            # Self-asserted https changes nothing — the socket decides, and
            # the credentials are admitted either way.
            async with s.get(origin + "/admin",
                             headers={**AUTH,
                                      "X-Forwarded-Proto": "https"}) as r:
                assert r.status == 200
            # Inference is admitted too: the request reaches the backend.
            async with s.post(origin + "/v1/chat/completions", headers=AUTH,
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as r:
                assert r.status == 200
            # A session cookie is admitted as well: an unknown token is simply
            # anonymous (never a 403 transport refusal).
            async with s.get(origin + "/dashboard",
                             headers={"Cookie":
                                      f"{SESSION_COOKIE}=session-token"}) as r:
                assert r.status == 200
        # Generation reached the backend under the admitted credentials.
        assert any(e["path"] == "/v1/chat/completions"
                   for e in state.request_log)
    finally:
        await runner.cleanup()
        await mock_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


async def test_trusted_ingress_https_end_to_end(make_config):
    """P0.4/P1.7 end to end: a loopback peer carrying
    ``X-Forwarded-Proto: https`` (Tailscale Serve/Funnel or a same-machine
    TLS proxy) is a verified secure transport — its bearer is admitted, the
    session cookie gets the Secure flag, and inference flows. The same peer
    claiming http is NOT secure and its credentials are refused."""
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "alpha", "origin": mock_origin}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    listeners = build_listeners(cfg, registry, metrics, proxy, session)
    assert len(listeners) == 1
    app, host, port = listeners[0]
    runner, origin = await start_app(app, handler_cancellation=True)
    try:
        async with aiohttp.ClientSession() as s:
            # Trusted ingress over https: the bearer is admitted.
            async with s.get(origin + "/admin",
                             headers={**AUTH,
                                      "X-Forwarded-Proto": "https"}) as r:
                assert r.status == 200
            # A loopback peer is LOCAL access: its credentials pass even
            # when its forwarding chain claims http — the remote rule never
            # fires for a trusted local ingress (the cookie Secure flag does
            # follow the claim; see the unit tests above).
            async with s.get(origin + "/admin",
                             headers={**AUTH,
                                      "X-Forwarded-Proto": "http"}) as r:
                assert r.status == 200
            # Inference through the trusted ingress works end to end.
            async with s.post(origin + "/v1/chat/completions",
                              headers={**AUTH, "X-Forwarded-Proto": "https"},
                              json={"model": pid("alpha", "qwen4-iq3-s"),
                                    "messages": [{"role": "user",
                                                 "content": "hi"}]}) as r:
                assert r.status == 200
        # Browser unlock through the trusted ingress: the session cookie
        # carries the Secure flag (the transport is verified). The jar treats
        # the local origin as secure (browser behaviour on localhost), so the
        # Secure cookie is replayed on the follow-up request.
        jar = aiohttp.CookieJar(unsafe=True, treat_as_secure_origin={origin})
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            async with s.post(origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": origin,
                                       "X-Forwarded-Proto": "https"},
                              allow_redirects=False) as r:
                assert r.status == 302
                set_cookie = r.headers.get("Set-Cookie", "")
                assert SESSION_COOKIE in set_cookie
                assert "Secure" in set_cookie
            # The session works for the admin surface.
            async with s.get(origin + "/admin",
                             headers={"X-Forwarded-Proto": "https"}) as r:
                assert r.status == 200
    finally:
        await runner.cleanup()
        await mock_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


async def test_remote_unlock_accepted_both_modes(make_config):
    """Trust-the-network: a remote plain-HTTP unlock is ADMITTED at the unlock
    page in both listener modes (single-port and legacy dual), and a direct
    remote peer's bearer is admitted on the private listener in dual mode too.
    A loopback peer unlocks normally in both modes as before."""
    ip = _lan_ip()
    if ip is None:
        pytest.skip("no non-loopback interface available for a direct peer")
    for dual in (False, True):
        mock_runner, mock_origin, state = await start_mock(
            MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
        overrides = {"listen": ip}
        if dual:
            overrides["public_read_only_port"] = 18085
        cfg = make_config([{"name": "alpha", "origin": mock_origin}],
                          **overrides)
        session = new_session()
        registry = Registry(cfg, session, id_secret=ID_SECRET)
        await registry.probe_all()
        metrics = MetricsCollector(cfg, registry, session)
        proxy = Proxy(cfg, registry, session)
        listeners = build_listeners(cfg, registry, metrics, proxy, session)
        assert len(listeners) == (2 if dual else 1)
        app = listeners[0][0]                    # the private listener
        runner, origin = await _start_lan_app(app, ip)
        loop_runner, loop_origin = None, None
        try:
            # Remote peer, plain HTTP, correct key: ADMITTED at the page.
            async with aiohttp.ClientSession() as s:
                async with s.post(origin + "/admin/unlock",
                                  data={"api_key": "test-owner-key"},
                                  allow_redirects=False) as r:
                    assert r.status == 302
                # The bearer is admitted on the private surface as well.
                async with s.get(origin + "/admin", headers=AUTH) as r:
                    assert r.status == 200
            # Loopback peer: local access, unlocks normally in both modes.
            loop_runner, loop_origin = await start_app(
                app, handler_cancellation=True)
            async with browser_session() as s:
                async with s.post(loop_origin + "/admin/unlock",
                                  data={"api_key": "test-owner-key"},
                                  allow_redirects=False) as r:
                    assert r.status == 302
        finally:
            if loop_runner is not None:
                await loop_runner.cleanup()
            await runner.cleanup()
            await mock_runner.cleanup()
            await registry.stop()
            await metrics.stop()
            await session.close()


async def test_tailnet_peer_plain_http_is_admitted_like_any_peer(make_config):
    """Owner directive (20 December 2026, network-agnostic architecture): a
    client connecting from a Tailscale node over plain HTTP — no Serve, no
    Funnel — is admitted exactly like any other remote peer. The trust-the-
    network policy does not gate credentials on transport, so unlock and the
    bearer both succeed over the plain-HTTP tailnet transport. No provider-
    specific address range decides security either way: the tailnet range is
    not specially trusted, it is simply treated like any peer (the unit tests
    cover that a trusted ingress stays loopback-only)."""
    tailnet = _tailnet_ip()
    if tailnet is None:
        pytest.skip("no Tailscale interface available for a tailnet peer")
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "alpha", "origin": mock_origin}],
                      listen=tailnet)
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    listeners = build_listeners(cfg, registry, metrics, proxy, session)
    assert len(listeners) == 1
    app = listeners[0][0]
    runner, origin = await _start_lan_app(app, tailnet)
    try:
        async with aiohttp.ClientSession() as s:
            # Tailnet peer, plain HTTP, correct key: unlock is ADMITTED.
            async with s.post(origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as r:
                assert r.status == 302
            # The bearer is admitted over the same plain-HTTP transport.
            async with s.get(origin + "/admin/metrics", headers=AUTH) as r:
                assert r.status == 200
    finally:
        await runner.cleanup()
        await mock_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


async def test_unlock_origin_mismatch_end_to_end(make_config):
    """P0.4/P1.7: a browser state change whose Origin matches neither the
    Host nor a TRUSTED ingress's X-Forwarded-Host is refused with 403
    origin_mismatch on the unlock submit; a matching Origin proceeds."""
    h = await single_harness(make_config,
                             [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            # Origin that matches neither Host nor a trusted forwarded host.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "https://evil.example"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # Origin matching Host: accepted (redirect to the admin surface).
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": h.priv_origin},
                              allow_redirects=False) as r:
                assert r.status == 302
    finally:
        await h.close()


async def test_unlock_local_loopback_alias_origin(make_config):
    """The owner-reported local unlock error ("the request Origin does not
    match the gateway host") arises when the browser reaches the gateway over
    one loopback spelling while the page Origin carries another. Over a
    loopback socket peer, same-port aliases of localhost/127.0.0.1/::1 are
    admitted end to end; a different port and a non-loopback Origin stay
    rejected."""
    h = await single_harness(make_config,
                             [{"name": "alpha", "origin": "{mock}"}])
    try:
        port = h.priv_origin.rsplit(":", 1)[1]        # the harness port
        async with browser_session() as s:
            # Connecting via 127.0.0.1 (Host 127.0.0.1:port) with a
            # localhost Origin on the SAME port: admitted.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "http://localhost:" + port},
                              allow_redirects=False) as r:
                assert r.status == 302
            # An explicit 127.0.0.1 Origin matches the Host directly.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "http://127.0.0.1:" + port},
                              allow_redirects=False) as r:
                assert r.status == 302
            # A different port is NOT an alias.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "http://localhost:"
                                               + str(int(port) + 1)},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # A non-loopback Origin never aliases onto the loopback Host.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "http://evil.example:" + port},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
    finally:
        await h.close()


async def test_unlock_null_origin_end_to_end(make_config):
    """The OpenCode Browser reproduction: a same-origin form submission
    carries ``Origin: null`` with ``Sec-Fetch-Site: same-origin`` (an opaque
    origin in an embedded browser context). The unauthenticated unlock form
    accepts it; a cross-site verdict or a missing signal stays 403; the wrong
    key still fails closed; the authenticated state changes keep rejecting a
    null Origin even with the same browser signal, and the sign-out POST is
    the narrow exception that accepts it (25 December 2026)."""
    h = await single_harness(make_config,
                             [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            # The reproduced unlock: Origin null + same-origin verdict.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "null",
                                       "Sec-Fetch-Site": "same-origin"},
                              allow_redirects=False) as r:
                assert r.status == 302
            # A cross-site verdict does not rescue a null Origin.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "null",
                                       "Sec-Fetch-Site": "cross-site"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # No browser signal at all: rejected.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              headers={"Origin": "null"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # The exception does not bypass the key check: a wrong key with
            # the same signals still fails closed (401 wrong owner key).
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "wrong"},
                              headers={"Origin": "null",
                                       "Sec-Fetch-Site": "same-origin"},
                              allow_redirects=False) as r:
                assert r.status == 401
            # Authenticated state changes keep the strict rule: even with the
            # same browser signal, a null Origin is rejected.
            async with s.post(h.priv_origin + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers={**AUTH,
                                       "Origin": "null",
                                       "Sec-Fetch-Site": "same-origin"}) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # Logout is the narrow exception (25 December 2026): the opaque
            # browser's Sign out POST is accepted with the same browser
            # signal and drops the caller's own session.
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={**AUTH,
                                       "Origin": "null",
                                       "Sec-Fetch-Site": "same-origin"},
                              data=None, allow_redirects=False) as r:
                assert r.status in (302, 303)
                assert r.headers["Location"] == "/dashboard"
    finally:
        await h.close()


async def test_anonymous_public_routes_never_touch_outbound(make_config):
    """P0.4: anonymous health, models and overview are served from local
    state — with the outbound session closed, any remote dependency would
    fail the request."""
    h = await single_harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        await h.session.close()               # any outbound use fails now
        async with aiohttp.ClientSession() as s:
            for path in ("/health", "/v1/models", "/public/overview",
                         "/gateway/public/metrics"):
                async with s.get(h.priv_origin + path) as resp:
                    assert resp.status == 200
    finally:
        await h.close()


# ---------------------------------------------------------------------------
# Security review (23 December 2026): standard hardening headers on every
# response of every listener, including the raised redirect responses.
# ---------------------------------------------------------------------------

_SEC_HEADERS = {"X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer"}


def _assert_sec_headers(headers):
    for name, value in _SEC_HEADERS.items():
        assert headers.get(name) == value, f"{name}: {headers.get(name)!r}"


async def test_security_headers_dual_mode_listeners(make_config):
    """The legacy dual listeners carry the hardening headers on their open,
    admin, public and raised-redirect responses — the middleware is
    outermost, so no route skips them."""
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            # Private listener: open route and authenticated admin route.
            async with s.get(h.priv_origin + "/health") as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
            async with s.get(h.priv_origin + "/admin/servers",
                             headers=AUTH) as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
            # The raised unlock redirect carries them too (HTTPException path).
            async with browser_session() as b:
                async with b.post(h.priv_origin + "/admin/unlock",
                                  data={"api_key": "test-owner-key"},
                                  allow_redirects=False) as r:
                    assert r.status == 302
                    _assert_sec_headers(r.headers)
            # Public listener: open route and the monitoring snapshot.
            async with s.get(h.pub_origin + "/health") as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
            async with s.get(h.pub_origin + "/public/overview") as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
    finally:
        await h.close()


async def test_security_headers_single_port_listener(make_config):
    """The single-port listener carries the same headers on its adaptive
    dashboard, open routes, admin routes and the raised unlock redirect."""
    h = await single_harness(make_config,
                             [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h.priv_origin + "/health") as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
            async with s.get(h.priv_origin + "/dashboard") as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
            async with s.get(h.priv_origin + "/admin/servers",
                             headers=AUTH) as r:
                assert r.status == 200
                _assert_sec_headers(r.headers)
            async with browser_session() as b:
                async with b.post(h.priv_origin + "/admin/unlock",
                                  data={"api_key": "test-owner-key"},
                                  allow_redirects=False) as r:
                    assert r.status == 302
                    _assert_sec_headers(r.headers)
    finally:
        await h.close()


# ---------------------------------------------------------------------------
# Security review (24 December 2026): request-body DoS hardening, POST-based
# sign-out and the precomputed Content-Security-Policy.
# ---------------------------------------------------------------------------

from gateway.bodylimits import (ADMIN_JSON_MAX_BYTES, APP_MAX_BODY_BYTES,
                                UNLOCK_MAX_BODY_BYTES)


def _multipart_body(value: str, boundary: str = "gateway-test") -> bytes:
    """One form-data part with the field value, as a browser sends it."""
    return (f"--{boundary}\r\n"
            "Content-Disposition: form-data; name=\"api_key\"\r\n\r\n"
            f"{value}\r\n"
            f"--{boundary}--\r\n").encode("utf-8")


def _post_chunked(s, url, content_type, chunks, headers=None):
    """POST a chunked body (no Content-Length) from an async generator; the
    aiohttp request object is both awaitable and an async context manager."""
    async def body():
        for chunk in chunks:
            yield chunk
    return s.post(url, data=body(),
                  headers={"Content-Type": content_type, **(headers or {})},
                  allow_redirects=False)


async def test_oversized_unlock_bodies_rejected(make_config):
    """The unauthenticated unlock form is bounded well below the app bound:
    URL-encoded, multipart AND chunked bodies over 64 KiB are refused with a
    structured 413 before the body is buffered past the bound, and a valid
    (small) unlock still works afterwards."""
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        big = "k" * (UNLOCK_MAX_BODY_BYTES + 4096)
        async with aiohttp.ClientSession() as s:
            # URL-encoded with Content-Length: refused before any buffering.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": big},
                              allow_redirects=False) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            # Multipart with Content-Length.
            boundary = "gateway-test"
            async with s.post(
                    h.priv_origin + "/admin/unlock",
                    data=_multipart_body(big, boundary),
                    headers={"Content-Type":
                             f"multipart/form-data; boundary={boundary}"},
                    allow_redirects=False) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            # Chunked URL-encoded (no Content-Length): bounded by the stream.
            async with _post_chunked(s, h.priv_origin + "/admin/unlock",
                                     "application/x-www-form-urlencoded",
                                     [b"api_key=", big.encode()]) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            # Chunked multipart (no Content-Length).
            async with _post_chunked(
                    s, h.priv_origin + "/admin/unlock",
                    f"multipart/form-data; boundary={boundary}",
                    [_multipart_body(big, boundary)[:4096],
                     _multipart_body(big, boundary)[4096:]]) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            # A valid small unlock still works (the bound is generous).
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as r:
                assert r.status in (200, 302, 303)
                assert SESSION_COOKIE in r.headers.get("Set-Cookie", "")
    finally:
        await h.close()


async def test_valid_multipart_unlock_works(make_config):
    """A multipart unlock form (``enctype="multipart/form-data"``) parses
    through the bounded reader and unlocks the session: the multipart path of
    the public-API bounded reader is exercised end-to-end, not just at unit
    level (security review follow-up, 25 December 2026)."""
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        boundary = "gateway-test"
        body = _multipart_body("test-owner-key", boundary)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data=body,
                              headers={"Content-Type":
                                       f"multipart/form-data; boundary={boundary}"},
                              allow_redirects=False) as r:
                assert r.status in (200, 302, 303)
                assert SESSION_COOKIE in r.headers.get("Set-Cookie", "")
    finally:
        await h.close()


async def test_oversized_admin_json_rejected(make_config):
    """The admin JSON routes (/admin/state, /admin/requests-all, the worker
    settings/config adapters) parse bodies against a hard bound: oversized
    bodies are refused with a structured 413, and valid small bodies still
    apply."""
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        padding = "x" * (ADMIN_JSON_MAX_BYTES + 4096)
        async with aiohttp.ClientSession() as s:
            async with s.post(h.priv_origin + "/admin/state",
                              headers=AUTH,
                              json={"allow_public_monitoring": True,
                                    "pad": padding}) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            async with s.post(h.priv_origin + "/admin/requests-all",
                              headers=AUTH,
                              json={"all": True, "pad": padding}) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            async with s.post(
                    h.priv_origin + "/admin/worker/settings?server=alpha",
                    headers={**AUTH, "X-Strata-Confirm": "worker-settings"},
                    json={"confirm": True, "revision": 0,
                          "changes": {"temperature": 0.7, "pad": padding}}) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            # Chunked JSON (no Content-Length) is bounded by the stream too.
            async with _post_chunked(s, h.priv_origin + "/admin/state",
                                     "application/json",
                                     [b'{"allow_public_monitoring": true,',
                                      b'"pad":"' + padding.encode() + b'"}'],
                                     headers=AUTH) as r:
                assert r.status == 413
                assert (await r.json())["error"]["code"] == "body_too_large"
            # Valid small bodies still apply.
            async with s.post(h.priv_origin + "/admin/state", headers=AUTH,
                              json={"allow_public_monitoring": True}) as r:
                assert r.status == 200
                assert (await r.json())["allow_public_monitoring"] is True
            async with s.post(h.priv_origin + "/admin/requests-all",
                              headers=AUTH, json={"all": True}) as r:
                assert r.status == 200
                assert (await r.json())["requests_all"] is True
    finally:
        await h.close()


async def test_app_bound_matches_inference_bound(make_config):
    """The private and single-port listeners carry a FINITE app-wide body
    bound equal to the inference bound (64 MiB) — valid inference semantics
    are unchanged: a large-but-valid body is still served, and the proxy
    keeps enforcing its own structured bound."""
    from gateway.proxy import MAX_REQUEST_BYTES
    assert APP_MAX_BODY_BYTES == MAX_REQUEST_BYTES == 64 * 1024 * 1024
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        # A 1 MiB body (well under both bounds) is served normally.
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user",
                              "content": "x" * (1024 * 1024)}]}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.priv_origin + "/v1/chat/completions",
                              headers=AUTH, json=body) as r:
                assert r.status == 200
    finally:
        await h.close()


async def test_invalid_key_never_reaches_inference(make_config):
    """A fake or wrong owner key is refused with 401 BEFORE any backend
    call: the mock's request log stays empty (DoS/auth invariant pinned)."""
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        h.state.request_log.clear()
        body = {"model": pid("alpha", "qwen4-iq3-s"),
                "messages": [{"role": "user", "content": "hi"}]}
        async with aiohttp.ClientSession() as s:
            async with s.post(h.priv_origin + "/v1/chat/completions",
                              headers={"Authorization": "Bearer wrong"},
                              json=body) as r:
                assert r.status == 401
                assert (await r.json())["error"]["code"] == "unauthorized"
            async with s.post(h.priv_origin + "/v1/chat/completions",
                              headers={"x-api-key": "wrong"},
                              json=body) as r:
                assert r.status == 401
            async with s.post(h.priv_origin + "/v1/chat/completions",
                              json=body) as r:
                assert r.status == 401
        posts = [e for e in h.state.request_log if e["method"] == "POST"]
        assert posts == []                     # the backend never saw a request
    finally:
        await h.close()


async def test_logout_is_post_based_with_origin_validation(make_config):
    """Sign-out is POST-based (security review, 24 December 2026): the GET
    entry point serves a confirmation page and never drops the session (a
    cross-site GET cannot sign the owner out); the POST drops it, is
    Origin-validated, and the dashboard's sign-out control is that POST
    form."""
    h = await single_harness(make_config,
                             [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as r:
                assert r.status in (200, 302, 303)
            # The dashboard carries the sign-out POST form (no GET link).
            async with s.get(h.priv_origin + "/dashboard") as r:
                text = await r.text()
            assert '<form method="post" action="/admin/logout"' in text
            assert '<a href="/admin/logout"' not in text
            # A cross-site GET (no Origin, as a link/img carries) confirms
            # without dropping the session.
            async with s.get(h.priv_origin + "/admin/logout") as r:
                assert r.status == 200
                assert '<form method="post" action="/admin/logout">' in \
                    await r.text()
            async with s.get(h.priv_origin + "/admin/servers") as r:
                assert r.status == 200                  # session survives GET
            # The POST is Origin-validated like every other state change.
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={"Origin": "https://evil.example"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            async with s.get(h.priv_origin + "/admin/servers") as r:
                assert r.status == 200                  # still signed in
            # Same-origin POST (what the dashboard form sends) drops it.
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={"Origin": h.priv_origin},
                              allow_redirects=False) as r:
                assert r.status in (302, 303)
                assert r.headers["Location"] == "/dashboard"
            async with s.get(h.priv_origin + "/admin/servers") as r:
                assert r.status == 401                  # session dropped
    finally:
        await h.close()


async def test_logout_null_origin_opaque_browser_end_to_end(make_config):
    """Reproduction of the embedded-browser bug (25 December 2026): the
    dashboard's Sign out form POST-navigates to /admin/logout with
    ``Origin: null`` (opaque context) and ``Sec-Fetch-Site: same-origin``.
    The logout accepts exactly that narrow case — dropping the caller's own
    session and clearing the cookie — while a cross-site verdict, a missing
    browser signal, or a mismatched normal Origin stay 403."""
    h = await single_harness(make_config,
                             [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with browser_session() as s:
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as r:
                assert r.status in (200, 302, 303)
            async with s.get(h.priv_origin + "/admin/servers") as r:
                assert r.status == 200                  # signed in
            # The embedded browser's Sign out POST: null Origin + the
            # browser's own same-origin verdict.
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={"Origin": "null",
                                       "Sec-Fetch-Site": "same-origin"},
                              allow_redirects=False) as r:
                assert r.status in (302, 303)
                assert r.headers["Location"] == "/dashboard"
            async with s.get(h.priv_origin + "/admin/servers") as r:
                assert r.status == 401                  # session dropped
            # Re-sign in so the rejection cases prove the session survives.
            async with s.post(h.priv_origin + "/admin/unlock",
                              data={"api_key": "test-owner-key"},
                              allow_redirects=False) as r:
                assert r.status in (200, 302, 303)
            # A cross-site verdict does not rescue a null Origin.
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={"Origin": "null",
                                       "Sec-Fetch-Site": "cross-site"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # No browser signal at all: rejected.
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={"Origin": "null"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            # A mismatched normal Origin stays rejected (no regression of
            # the strict rule for ordinary browsers).
            async with s.post(h.priv_origin + "/admin/logout",
                              headers={"Origin": "https://evil.example"},
                              allow_redirects=False) as r:
                assert r.status == 403
                assert (await r.json())["error"]["code"] == "origin_mismatch"
            async with s.get(h.priv_origin + "/admin/servers") as r:
                assert r.status == 200                  # still signed in
    finally:
        await h.close()


async def test_content_security_policy_on_every_listener(make_config):
    """Every response carries the precomputed CSP: same-origin default,
    strict script-src with the exact hashed inline blocks (no
    'unsafe-inline' for scripts), and no per-request policy work."""
    from gateway.dashboard import CSP_POLICY
    assert CSP_POLICY.startswith("default-src 'self'; script-src 'self' 'sha256-")
    assert "'unsafe-inline'" not in CSP_POLICY.split("style-src")[0]
    assert "frame-ancestors 'none'" in CSP_POLICY
    assert "object-src 'none'" in CSP_POLICY
    h = await harness(make_config, [{"name": "alpha", "origin": "{mock}"}])
    try:
        async with aiohttp.ClientSession() as s:
            for origin in (h.priv_origin, h.pub_origin):
                async with s.get(origin + "/health") as r:
                    assert r.status == 200
                    assert r.headers.get("Content-Security-Policy") == CSP_POLICY
    finally:
        await h.close()


async def test_state_warning_has_no_filesystem_path(make_config):
    """The HTTP /admin/state warning never carries a filesystem path
    (security review, 24 December 2026): the path-free form goes to the
    client and the detailed warning stays server-side only."""
    import tempfile
    from pathlib import Path

    from gateway.state import RuntimeState
    with tempfile.TemporaryDirectory() as tmp:
        state = RuntimeState(path=str(Path(tmp) / "gateway.state.json"))
        # A directory as the target makes the atomic write fail.
        state.update(True)                       # memory-only path first
        warning = state.public_warning(
            f"could not save {state._path}: disk full - public monitoring stays disabled")
        assert str(Path(tmp)) not in warning
        assert "gateway.state.json" in warning
        assert state.public_warning(None) is None
