"""Application wiring: the private and public listeners, auth, hot reload,
lifecycle.

Plan constraints implemented here:
- Two listeners. The private one (``port``) serves admin + generation; the
  public one (``public_read_only_port``) is read-only and anonymous: it never
  accepts unlock or generation requests, and its payloads exclude keys,
  addresses, raw errors, prompts and versions.
- The top-level ``api_key`` unlocks the private listener for both inference
  and admin access. Missing or wrong key -> 401 before any backend call.
  ``/health`` stays open on both listeners (process liveness only).
- One shared outbound session serves discovery, metrics and proxying.
- Configuration hot reload: the owner key is read per request from the live
  config, so rotating ``api_key`` invalidates the previous key immediately;
  ``GET /admin/config`` (owner key only) exposes reload status for the
  dashboard and CLI, and the embedded dashboard at ``GET /admin`` shows the
  persistent warning banner. No config-management write endpoints exist:
  changes come only from the filesystem via the reloader.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time

from aiohttp import web

from .config import GatewayConfig
from .dashboard import DASHBOARD_HTML
from .metrics import MetricsCollector
from .proxy import GatewayError, Proxy, error_response, new_session
from .registry import Registry
from .reload import DEBOUNCE_SECONDS, ConfigReloader

log = logging.getLogger("gateway.app")

PUBLIC_MAX_BODY_BYTES = 1024 * 1024  # the public listener serves no request bodies

CONFIG_KEY = web.AppKey("config", GatewayConfig)
PROXY_KEY = web.AppKey("proxy", Proxy)
RELOADER_KEY = web.AppKey("reloader", ConfigReloader)


def _owner_key_ok(request: web.Request, api_key: str) -> bool:
    header = request.headers.get("Authorization", "")
    token = header[len("Bearer "):] if header.startswith("Bearer ") else ""
    return bool(token) and hmac.compare_digest(token, api_key)


def _owner_auth_middleware():
    """Require the owner key on every private route except /health.

    The key is read per request from the live config, so a rotated ``api_key``
    (hot reload) takes effect immediately: the previous key stops working at
    once. Auth is stateless (per-request bearer check) — there are no sessions
    to revoke, and in-flight streams keep running on the config they were
    admitted with.
    """

    @web.middleware
    async def middleware(request: web.Request, handler):
        if request.path == "/health":
            return await handler(request)
        api_key = request.app[CONFIG_KEY].api_key
        if not _owner_key_ok(request, api_key):
            return error_response(GatewayError(
                401, "unauthorized",
                "missing or invalid gateway key "
                "(send 'Authorization: Bearer <api_key>' from gateway.json)"))
        return await handler(request)

    return middleware


def build_private_app(config: GatewayConfig, registry: Registry,
                      metrics: MetricsCollector, session, proxy: Proxy | None = None
                      ) -> web.Application:
    """The owner-facing listener: inference, admin views, gateway health."""
    proxy = proxy if proxy is not None else Proxy(config, registry, session)
    app = web.Application(middlewares=[_owner_auth_middleware()],
                          client_max_size=0)  # the proxy enforces its own bound
    app[CONFIG_KEY] = config        # swapped atomically on hot reload
    app.router.add_get("/health", proxy.health)
    app.router.add_get("/v1/models", proxy.models)
    app.router.add_post("/v1/chat/completions", proxy.chat_completions)

    async def admin_servers(request: web.Request) -> web.Response:
        snapshot = registry.snapshot()
        return web.json_response({
            "published_at": snapshot.published_at,
            "active_streams": proxy.active_streams(),
            "servers": [{
                "name": info.name,
                "origin": info.origin,
                "state": info.state.value,
                "last_probe": info.last_probe,
                "last_success": info.last_success,
                "consecutive_failures": info.consecutive_failures,
                "last_error": info.last_error,
                "busy_detail": info.busy_detail,
                "models": [{"public_id": r.public_id, "model_id": r.model_id,
                            "context": r.context, "output_limit": r.output_limit}
                           for r in info.routes],
            } for info in snapshot.servers],
        })

    async def admin_metrics(request: web.Request) -> web.Response:
        return web.json_response({"servers": metrics.admin_view()})

    async def admin_config(request: web.Request) -> web.Response:
        """Configuration reload status. Owner key only; the public listener
        has no such route, so config errors, paths and contents never reach
        anonymous users."""
        reloader = request.app.get(RELOADER_KEY)
        if reloader is None:
            cfg = request.app[CONFIG_KEY]
            return web.json_response({
                "status": "valid",
                "config_path": cfg.source_path or "",
                "last_success": None,
                "last_failure": None,
                "previous_active": False,
                "restart_required": [],
                "problems": [],
                "reloads": 0,
                "failures": 0,
            })
        return web.json_response(reloader.status().as_dict())

    async def admin_dashboard(request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML, content_type="text/html")

    app.router.add_get("/admin/servers", admin_servers)
    app.router.add_get("/admin/metrics", admin_metrics)
    app.router.add_get("/admin/config", admin_config)
    app.router.add_get("/admin", admin_dashboard)
    app[PROXY_KEY] = proxy
    return app


def build_public_app(config: GatewayConfig, registry: Registry,
                     metrics: MetricsCollector, proxy: Proxy) -> web.Application:
    """The anonymous read-only listener. No generation, no unlock, no secrets."""

    async def health(request: web.Request) -> web.Response:
        return web.json_response({
            "status": "ok",
            "service": "strata-gateway",
            "pid": os.getpid(),
            "uptime_s": round(time.time() - proxy.started_at, 1),
        })

    async def models(request: web.Request) -> web.Response:
        # Public IDs, verified limits: no keys, addresses or versions.
        return await proxy.models(request)

    async def overview(request: web.Request) -> web.Response:
        snapshot = registry.snapshot()
        servers = []
        for info in snapshot.servers:
            m = metrics.metrics_of(info.name)
            servers.append({
                "server": info.name,
                "health": info.state.value,
                "models": [{"id": r.public_id, "context": r.context,
                            "output": r.output_limit} for r in info.routes],
                "decode_tok_s": (round(m.live_decode_tok_s, 1)
                                 if m and m.live_decode_tok_s is not None else None),
                "prefill_tok_s": (round(m.live_prefill_tok_s, 1)
                                  if m and m.live_prefill_tok_s is not None else None),
            })
        return web.json_response({
            "uptime_s": round(time.time() - proxy.started_at, 1),
            "active_streams": proxy.active_streams(),
            "servers": servers,
        })

    app = web.Application(client_max_size=PUBLIC_MAX_BODY_BYTES)
    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/public/overview", overview)
    return app


async def start_hot_reload(config: GatewayConfig, config_path: str, *,
                           registry: Registry, metrics: MetricsCollector,
                           proxy: Proxy, private_app: web.Application | None = None,
                           debounce_seconds: float = DEBOUNCE_SECONDS) -> ConfigReloader | None:
    """Wire the config watcher into the running components and start it.

    Only affected components change on a reload: the owner-key ring (per-request
    lookup in the middleware), the metrics intervals and per-server buffers,
    the proxy's stream limits and the registry's server set (re-probed, with
    removals draining in-flight requests and rejecting new ones). The shared
    outbound session, listeners and background workers are preserved.
    """
    if not config_path:
        return None

    async def on_apply(new_config: GatewayConfig) -> None:
        private_app[CONFIG_KEY] = new_config    # owner-key rotation: immediate
        metrics.apply_config(new_config)
        proxy.apply_config(new_config)
        await registry.apply_config(new_config)

    reloader = ConfigReloader(config, config_path, on_apply=on_apply,
                              debounce_seconds=debounce_seconds)
    if private_app is not None:
        private_app[RELOADER_KEY] = reloader
    await reloader.start()
    return reloader


async def run(config: GatewayConfig, config_path: str = "") -> None:
    """Start discovery, metrics, both listeners and config hot reload; run until
    stopped. ``handler_cancellation`` lets aiohttp cancel request handlers when
    their client disconnects, so cancellation propagates to the backends."""
    session = new_session()
    registry = Registry(config, session)
    metrics = MetricsCollector(config, registry, session)
    proxy = Proxy(config, registry, session)

    await registry.start()
    await metrics.start()

    private = build_private_app(config, registry, metrics, session, proxy)
    public = build_public_app(config, registry, metrics, proxy)

    runners = []
    for app, host, port in ((private, config.listen, config.port),
                            (public, config.listen, config.public_read_only_port)):
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        runners.append(runner)
        log.info("gateway listening on http://%s:%s", host, port)

    reloader = await start_hot_reload(config, config_path, registry=registry,
                                      metrics=metrics, proxy=proxy, private_app=private)

    try:
        await asyncio.Event().wait()
    finally:
        if reloader is not None:
            await reloader.stop()
        for runner in reversed(runners):
            await runner.cleanup()
        await metrics.stop()
        await registry.stop()
        await session.close()
        log.info("gateway stopped")