"""Application wiring: the listeners, auth, hot reload, lifecycle.

P1.7 single-port mode (default): when ``public_read_only_port`` is omitted,
exactly ONE listener binds ``port``. Access is decided server-side per request:

- Anonymous clients get public monitoring only: the dashboard page, health,
  the sanitized model list and the sanitized overview — rate-limited per
  client IP (P0.4 parity). Protected routes answer 401 (API clients) or the
  unlock page (browsers). No private data is served without credentials.
- ``Authorization: Bearer <api_key>`` (API clients, unchanged) or a valid
  session cookie (browsers unlocked once via ``/admin/unlock``) grants the
  full surface: detailed telemetry, history, backend details, admin config
  and inference. Authenticated requests bypass the public rate limit.
- ``GET /dashboard`` (and ``/``) is one endpoint for everyone: the page
  renders public or admin depending on the server-side auth state. Sign-out
  returns to public monitoring mode. Remote credential transmission requires
  HTTPS — directly or through a trusted TLS-terminating ingress; loopback
  clients are exempt (network-agnostic: owner directive 20 December).

Legacy dual-listener mode (explicit ``public_read_only_port``): the private
listener (``port``) serves admin + generation; the public one is read-only
and anonymous — it never accepts unlock or generation requests, and its
payloads exclude keys, addresses, raw errors, prompts and versions. Legacy
deployments keep exactly this behaviour; single-port access is never widened
onto them by default.

- The top-level ``api_key`` unlocks the gateway for both inference and admin
  access. Missing or wrong key -> 401 before any backend call. ``/health``
  stays open.
- Browser access (P0.3): a fresh browser reaching a protected HTML route gets
  the unlock page (no data, no credentials in the page). Submitting the owner
  key starts a server-side session behind an HttpOnly cookie — the key never
  reaches browser storage. Sessions expire, can be signed out, and are bound
  to the key they were created with, so rotation revokes them. Bearer auth is
  untouched for API clients. The legacy public listener has no unlock route.
- Public rate limiting (P0.4): ``public_requests_per_minute_per_ip`` is
  enforced per client IP with bounded, expiring tracking; over the limit ->
  429 with Retry-After. The limit is read per request from the live config.
- One shared outbound session serves discovery, metrics and proxying.
- Configuration hot reload: the owner key is read per request from the live
  config, so rotating ``api_key`` invalidates the previous key immediately;
  ``GET /admin/config`` (owner key only) exposes reload status for the
  dashboard and CLI, and the embedded dashboard at ``GET /admin`` shows the
  persistent warning banner. No config-management write endpoints exist:
  changes come only from the filesystem via the reloader. Listener fields
  (``listen``, ``port``, ``public_read_only_port``) are restart-required and
  never half-applied; adding or removing ``public_read_only_port`` therefore
  switches mode only on restart.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import math
import os
import secrets
import time
from html import escape as _html_escape
from urllib.parse import urlparse

from aiohttp import web

from .config import DEFAULT_PAGE_TITLE, GatewayConfig
from .dashboard import DASHBOARD_HTML, PUBLIC_HTML, UNLOCK_HTML
from .metrics import MetricsCollector
from .proxy import GatewayError, Proxy, error_response, new_session
from .registry import Registry
from .reload import DEBOUNCE_SECONDS, ConfigReloader

log = logging.getLogger("gateway.app")

PUBLIC_MAX_BODY_BYTES = 1024 * 1024  # the public listener serves no request bodies


class LiveConfig:
    """Mutable holder for the live configuration.

    aiohttp 3.14 deprecates changing application state once the app has
    started (``web.AppRunner.setup`` freezes it), so hot reload swaps the
    holder's field instead of replacing ``app[CONFIG_KEY]``. Every reader
    still performs one lookup against the live object, so owner-key rotation
    and rate-limit changes apply per request as before.
    """

    __slots__ = ("config",)

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config


CONFIG_KEY = web.AppKey("config", LiveConfig)
PROXY_KEY = web.AppKey("proxy", Proxy)
RELOADER_KEY = web.AppKey("reloader", ConfigReloader)

SESSION_COOKIE = "strata_gateway_session"
SESSION_TTL_S = 12 * 3600          # 12 hours; expiry enforced per request

#: Single-port adaptive routing: set by the listener middleware for every
#: request; handlers read it to decide public vs admin rendering.
GATEWAY_AUTHED_KEY = web.RequestKey("gateway_authed", bool)


class SessionStore:
    """Server-side browser sessions: token -> (owner key at creation, expiry).

    The owner key never reaches browser storage: the browser holds only an
    opaque HttpOnly cookie. Sessions are bound to the key they were created
    with, so rotating the owner key revokes them — the next request fails the
    key comparison and the browser is sent back to the unlock page. Bounded:
    expired entries are pruned on creation and the table is capped, so idle
    memory stays negligible.
    """

    def __init__(self, ttl_seconds: float = SESSION_TTL_S, max_sessions: int = 1024):
        self._ttl = ttl_seconds
        self._max = max_sessions
        self._sessions: dict[str, tuple[str, float]] = {}

    def create(self, api_key: str) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[token] = (api_key, time.time() + self._ttl)
        self._prune()
        return token

    def validate(self, token: str, api_key: str) -> bool:
        entry = self._sessions.get(token)
        if entry is None:
            return False
        key, expires = entry
        if expires <= time.time():
            del self._sessions[token]
            return False
        return hmac.compare_digest(key, api_key)

    def drop(self, token: str) -> None:
        self._sessions.pop(token, None)

    def _prune(self) -> None:
        now = time.time()
        for token in [t for t, (_, e) in self._sessions.items() if e <= now]:
            del self._sessions[token]
        overflow = len(self._sessions) - self._max
        if overflow > 0:
            for token, _ in sorted(self._sessions.items(),
                                   key=lambda kv: kv[1][1])[:overflow]:
                del self._sessions[token]

    def __len__(self) -> int:
        return len(self._sessions)


class PublicRateLimiter:
    """Fixed-window per-IP request limiter for anonymous public traffic (P0.4).

    Bounded and expiring: each IP gets one bucket; buckets older than the
    window are evicted and the table is capped at MAX_TRACKED_IPS, so idle
    memory stays negligible. The limit is read per request from the live
    config, so changing ``public_requests_per_minute_per_ip`` applies
    immediately on hot reload.

    Client key (DESIGN: "derive client IP from the socket unless a
    configured trusted ingress overwrites forwarding headers"): the bucket
    is keyed on the socket peer. A loopback peer is trusted local ingress —
    a TLS-terminating ingress or a same-machine reverse proxy dials the
    listener locally and sets ``X-Forwarded-For`` to the real visitor — so
    its first XFF entry selects the bucket and distinguishes visitors. A
    remote direct client cannot move its bucket by sending forwarding
    headers: its untrusted chain is ignored and the socket peer decides.
    """

    WINDOW_S = 60.0
    MAX_TRACKED_IPS = 4096

    def __init__(self) -> None:
        self._buckets: dict[str, list] = {}    # ip -> [window_start, count]

    def client_key(self, request: web.Request) -> str:
        peer = request.remote or "unknown"
        if not _trusted_ingress(request):
            return peer                        # direct remote client: socket peer
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first                   # trusted local ingress: visitor
        return peer

    def allow(self, request: web.Request, limit: int) -> tuple[bool, float]:
        """True when within the limit; otherwise (False, seconds to reset)."""
        key = self.client_key(request)
        now = time.monotonic()
        bucket = self._buckets.get(key)
        if bucket is None or now - bucket[0] >= self.WINDOW_S:
            bucket = [now, 0]
            self._buckets[key] = bucket
            self._evict(now)
        bucket[1] += 1
        if bucket[1] <= limit:
            return True, 0.0
        return False, max(self.WINDOW_S - (now - bucket[0]), 0.1)

    def _evict(self, now: float) -> None:
        stale = [k for k, b in self._buckets.items() if now - b[0] >= self.WINDOW_S]
        for k in stale:
            del self._buckets[k]
        overflow = len(self._buckets) - self.MAX_TRACKED_IPS
        if overflow > 0:
            for k, _ in sorted(self._buckets.items(),
                               key=lambda kv: kv[1][0])[:overflow]:
                del self._buckets[k]

    def tracked_ips(self) -> int:
        return len(self._buckets)


SESSIONS_KEY = web.AppKey("sessions", SessionStore)
RATE_LIMITER_KEY = web.AppKey("rate_limiter", PublicRateLimiter)


def _owner_key_ok(request: web.Request, api_key: str) -> bool:
    return _bearer_state(request, api_key) == "valid"


def _bearer_state(request: web.Request, api_key: str) -> str:
    """Classify the Authorization credential (DESIGN access contract).

    Two credential channels, exactly as the native worker accepts them
    (P1.18 SDK parity — the Anthropic SDK sends ``x-api-key``):
    ``Authorization: Bearer <api_key>`` or ``x-api-key: <api_key>``. The
    Authorization header wins when present (as natively); ``x-api-key`` is
    read only when no Authorization header is sent.

    - ``"valid"``   — one of the two matching the live owner key.
    - ``"invalid"`` — an explicit credential that cannot be used: a wrong
      key or an unsupported scheme. Invalid explicit authorization must
      answer 401 and never silently downgrade to anonymous or session
      access.
    - ``"missing"`` — no credential header at all.
    """
    header = request.headers.get("Authorization")
    if header is not None and header.lower().startswith("bearer "):
        token = header[len("Bearer "):].strip()
    else:
        token = request.headers.get("x-api-key", "").strip()
    if token and hmac.compare_digest(token, api_key):
        return "valid"
    if header is None and request.headers.get("x-api-key") is None:
        return "missing"
    return "invalid"


def _no_store(response):
    """Cache-Control: no-store on private responses and auth-dependent HTML
    (DESIGN). Never overwrites an explicit handler value."""
    if isinstance(response, web.Response):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def _origin_matches_host(request: web.Request) -> bool:
    """Validate Origin on browser state changes (DESIGN). Non-browser clients
    (curl, API tools) send no Origin header and are unaffected. A TLS-
    terminating ingress may rewrite Host, so ``X-Forwarded-Host`` is accepted
    too — but only from a trusted (loopback) ingress: a direct peer cannot
    self-assert a forwarded host to widen the accepted origins (P0.4/P1.7
    centralization)."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    hosts = {request.headers.get("Host", "")}
    if _trusted_ingress(request):
        forwarded = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        if forwarded:
            hosts.add(forwarded)
    return parsed.netloc in hosts


def _wants_html(request: web.Request) -> bool:
    """True for browser navigations (Accept: text/html). API clients (curl,
    OpenCode) send no Accept or a non-HTML one and get structured 401 JSON."""
    return "text/html" in request.headers.get("Accept", "")


def _unlock_html(error: str = "", page_title: str = DEFAULT_PAGE_TITLE) -> str:
    """The browser unlock page. ``page_title`` (config ``pageTitle``) fills
    the browser-tab title and the page header; {{PAGE_TITLE}} is substituted
    last so a title containing another placeholder is never rescanned."""
    error_html = f'<div class="error">{error}</div>' if error else ""
    return (UNLOCK_HTML
            .replace("{{ERROR}}", error_html)
            .replace("{{PAGE_TITLE}}", _html_escape(page_title)))


# P1.7: page notes per mode. The dual (legacy) texts reproduce the previous
# output byte-for-byte; single-port texts describe the shared endpoint.
_DASHBOARD_NOTE_DUAL = "Private admin listener"
_DASHBOARD_NOTE_SINGLE = "Gateway dashboard"
_PUBLIC_HEADER_DUAL = "Public read-only listener &mdash; no credentials required."
_PUBLIC_HEADER_SINGLE = ("Public monitoring &mdash; no credentials required."
                         ' <a href="/admin/unlock">Unlock admin access</a>')


def _dashboard_html(single_port: bool,
                    page_title: str = DEFAULT_PAGE_TITLE) -> str:
    note = _DASHBOARD_NOTE_SINGLE if single_port else _DASHBOARD_NOTE_DUAL
    return (DASHBOARD_HTML
            .replace("{{MODE_NOTE}}", note)
            .replace("{{PAGE_TITLE}}", _html_escape(page_title)))


def _public_html(single_port: bool,
                 page_title: str = DEFAULT_PAGE_TITLE) -> str:
    header = _PUBLIC_HEADER_SINGLE if single_port else _PUBLIC_HEADER_DUAL
    return (PUBLIC_HTML
            .replace("{{HEADER}}", header)
            .replace("{{PAGE_TITLE}}", _html_escape(page_title)))


# P0.4/P1.7 centralization: the trust rule lives in gateway.ingress so the
# proxy applies exactly the same rule (image-file URL rewriting, P1.18).
# Trust-the-network credential policy (owner directive, 20 December 2026):
# the gateway accepts the protocol that actually arrives and does NOT gate
# credentials on transport; request_is_secure still mirrors the real
# transport for the cookie Secure flag and the proxy URL scheme.
from .ingress import request_is_secure as _request_is_secure
from .ingress import trusted_ingress as _trusted_ingress_of_peer


def _trusted_ingress(request: web.Request) -> bool:
    """Explicit proxy trust (P0.4/P1.7 centralization): the socket peer is a
    trusted local ingress — loopback only (see gateway.ingress)."""
    return _trusted_ingress_of_peer(request.remote or "")


def _remote_unlock_allowed(request: web.Request, listen: str) -> bool:
    """May this peer start a session?

    Trust-the-network policy (owner directive, 20 December 2026): any peer
    may unlock — the gateway accepts the protocol that actually arrives
    (HTTP over a plain-HTTP transport, HTTPS over a TLS-protected one) and
    does NOT gate unlocking on transport. Loopback, LAN, VPN-overlay and
    public peers are treated alike; protecting the wire is the deployment's
    responsibility, not a gateway precondition. The ``listen`` bind and the
    socket peer no longer decide anything here. Kept as the unlock handler's
    explicit policy hook; under this policy it never refuses."""
    return True


def _remote_credentials_require_https(request: web.Request) -> bool:
    """Does this request's credentials require a protected transport?

    Trust-the-network policy (owner directive, 20 December 2026): the
    gateway accepts the protocol that actually arrives and does NOT gate
    credentials on transport. A remote peer over plain HTTP is admitted
    exactly like a local peer; protecting the wire (WireGuard, LAN, TLS,
    ...) is the deployment's responsibility, not a gateway precondition.
    The protocol-mirroring details — the session cookie's ``Secure`` flag
    and the proxy's image-file URL scheme — still follow the real transport
    via :func:`~gateway.ingress.request_is_secure`. No provider-specific
    address range is trusted either. Kept as the middleware's explicit
    policy hook; under this policy it never refuses."""
    return False


def _owner_auth_middleware():
    """Require the owner key on every private route except /health.

    Credentials over an unverified remote transport are refused first (P0.4/
    P1.7 centralization, network-agnostic): a non-loopback peer whose
    transport is not HTTPS and that presents a bearer or session cookie gets
    403 remote_credentials_require_https before any credential is evaluated.

    Two accepted credentials (P0.3):
    - ``Authorization: Bearer <api_key>`` — API clients, unchanged. The key is
      read per request from the live config, so a rotated ``api_key`` takes
      effect immediately and sessions bound to the old key stop validating.
    - a valid session cookie — browsers, unlocked once via ``/admin/unlock``.

    An unauthenticated browser navigation gets the unlock page (no data);
    everything else gets structured 401 JSON. No data is served without one
    of the two.
    """

    @web.middleware
    async def middleware(request: web.Request, handler):
        path = request.path
        if path in ("/health", "/admin/unlock", "/admin/logout"):
            return _no_store(await handler(request))  # liveness, unlock, sign-out
        if _remote_credentials_require_https(request):
            # Trust-the-network policy (owner directive 20 December): the
            # transport gate is open, so this hook never refuses; kept wired
            # so the credential-transport policy stays explicit and reversible.
            return _no_store(error_response(GatewayError(
                403, "remote_credentials_require_https",
                "remote credentials require HTTPS "
                "(or a trusted TLS-terminating ingress)")))
        cfg = request.app[CONFIG_KEY].config
        api_key = cfg.api_key
        if _owner_key_ok(request, api_key):
            return _no_store(await handler(request))
        token = request.cookies.get(SESSION_COOKIE)
        if token and request.app[SESSIONS_KEY].validate(token, api_key):
            return _no_store(await handler(request))
        if _wants_html(request):
            return web.Response(text=_unlock_html(page_title=cfg.page_title),
                                content_type="text/html")
        return error_response(GatewayError(
            401, "unauthorized",
            "missing or invalid gateway key "
            "(send 'Authorization: Bearer <api_key>' from gateway.json, "
            "or open the dashboard in a browser to unlock)"))

    return middleware


def _admin_handlers(registry: Registry, metrics: MetricsCollector,
                    proxy: Proxy, single_port: bool) -> dict:
    """Admin route handlers shared by the private (legacy dual) listener and
    the single-port listener (P1.7). ``single_port`` only changes the
    dashboard note and the post-unlock / post-logout redirect targets; the
    credentials themselves are enforced by the listener middleware and are
    identical in both modes."""

    async def admin_servers(request: web.Request) -> web.Response:
        # Server-side upstream isolation (owner directive, 20 December 2026):
        # the raw origin never reaches any client — the opaque revision token
        # (P1.5) is the only worker identity the browser sees. The display
        # name is the safe one (a configured name that carries infrastructure
        # itself is replaced with the opaque worker label), and last_error
        # carries its infrastructure references sanitized server-side (the
        # identified worker's references become its safe display name; raw
        # exceptions stay in the server-side logs).
        snapshot = registry.snapshot()
        return web.json_response({
            "published_at": snapshot.published_at,
            "active_streams": proxy.active_streams(),
            "servers": [{
                "name": registry.safe_display_name(info.name),
                "label": registry.public_server_label(info.name),
                # P1.5 privacy: the opaque worker-revision token lets the
                # dashboard persist worker identity without the raw origin.
                "rev": registry.public_server_revision(info.name),
                "state": info.state.value,
                # P1.8: the monitoring channel's own outcome — a failed
                # /status never masks inference availability, and inference
                # availability never masks a failed monitoring channel.
                "monitoring": info.monitoring,
                "last_probe": info.last_probe,
                "last_success": info.last_success,
                "consecutive_failures": info.consecutive_failures,
                "last_error": (registry.sanitize_error(info.last_error, info.name)
                               if info.last_error else info.last_error),
                "busy_detail": info.busy_detail,
                "models": [{"public_id": r.public_id, "model_id": r.model_id,
                            "context": r.context, "output_limit": r.output_limit}
                           for r in info.routes],
            } for info in snapshot.servers],
        })

    async def admin_metrics(request: web.Request) -> web.Response:
        # The row key is the safe display name — it joins the /admin/servers
        # names in the dashboard, so both surfaces carry the same identity.
        rows = metrics.admin_view()
        for row in rows:
            row["server"] = registry.safe_display_name(row["server"])
        return web.json_response({"servers": rows})

    async def admin_requests_all(request: web.Request) -> web.Response:
        """POST /admin/requests-all — toggle the shared monitoring sample
        between the default last-12 request rows and the worker's retained
        window (L06/M09). One shared flag applies to every viewer: the next
        poll cycle switches the upstream fetch, never a per-viewer refetch."""
        if not _origin_matches_host(request):
            return _no_store(error_response(GatewayError(
                403, "origin_mismatch",
                "the request Origin does not match the gateway host")))
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - a non-JSON body toggles off
            body = {}
        on = bool(body.get("all")) if isinstance(body, dict) else False
        metrics.set_requests_all(on)
        return _no_store(web.json_response({"requests_all": on}))

    async def admin_config(request: web.Request) -> web.Response:
        """Configuration reload status. Owner credentials only; anonymous
        clients never see config errors, paths or contents.

        Server-side upstream isolation: the internal filesystem path of
        gateway.json stays out of the HTTP payload, and reload problem
        messages carry any echoed config value masked (the raw diagnostics
        remain in the server-side logs and the local CLI)."""
        reloader = request.app.get(RELOADER_KEY)
        if reloader is None:
            return web.json_response({
                "status": "valid",
                "last_success": None,
                "last_failure": None,
                "last_apply_failure": None,
                "previous_active": False,
                "restart_required": [],
                "problems": [],
                "reloads": 0,
                "failures": 0,
                "apply_failures": 0,
            })
        data = reloader.status().as_dict()
        data.pop("config_path", None)
        # Server-aware sanitization: an infrastructure reference in a reload
        # problem becomes the identified worker's safe display name, or
        # [redacted] when it cannot be attributed.
        data["problems"] = [dict(p, message=registry.sanitize_error(p["message"]))
                            for p in data.get("problems", [])]
        return web.json_response(data)

    async def admin_dashboard(request: web.Request) -> web.Response:
        cfg = request.app[CONFIG_KEY].config
        return web.Response(text=_dashboard_html(single_port,
                                                page_title=cfg.page_title),
                            content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def unlock_form(request: web.Request) -> web.Response:
        """GET /admin/unlock — the browser unlock page: no data, no key, no
        credentials in browser storage (the page only posts the key once).
        Already-authenticated clients are redirected to the admin surface
        (DESIGN route matrix)."""
        if single_port and request.get(GATEWAY_AUTHED_KEY):
            raise web.HTTPFound("/admin")
        cfg = request.app[CONFIG_KEY].config
        return web.Response(text=_unlock_html(page_title=cfg.page_title),
                            content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def unlock_submit(request: web.Request) -> web.Response:
        """POST /admin/unlock — validate the key against the live config and
        start a server-side session behind an HttpOnly cookie. Remote
        plain-HTTP unlock requires HTTPS in both listener modes (P1.7 + P0.4
        centralization: the same credential-transport rule the middleware
        enforces); loopback peers and trusted TLS ingress pass."""
        if not _origin_matches_host(request):
            return _no_store(error_response(GatewayError(
                403, "origin_mismatch",
                "the request Origin does not match the gateway host")))
        data = await request.post()
        key = str(data.get("api_key", "")).strip()
        cfg = request.app[CONFIG_KEY].config
        if not key or not hmac.compare_digest(key, cfg.api_key):
            return web.Response(text=_unlock_html(error="wrong owner key",
                                                  page_title=cfg.page_title),
                                status=401, content_type="text/html",
                                headers={"Cache-Control": "no-store"})
        if not _remote_unlock_allowed(request, cfg.listen):
            return web.Response(
                text=_unlock_html(error="remote access requires HTTPS "
                                        "(or a trusted TLS-terminating ingress)",
                                  page_title=cfg.page_title),
                status=401, content_type="text/html",
                headers={"Cache-Control": "no-store"})
        token = request.app[SESSIONS_KEY].create(cfg.api_key)
        target = "/dashboard" if single_port else "/admin"
        response = web.HTTPFound(target)
        response.set_cookie(SESSION_COOKIE, token, max_age=int(SESSION_TTL_S),
                            httponly=True, samesite="Lax", path="/",
                            secure=_request_is_secure(request))
        raise response        # aiohttp 3.14: raise HTTPException, don't return

    async def logout(request: web.Request) -> web.Response:
        """GET/POST /admin/logout — drop the session and clear the cookie.
        Single-port mode returns to public monitoring (P1.7)."""
        if request.method == "POST" and not _origin_matches_host(request):
            return _no_store(error_response(GatewayError(
                403, "origin_mismatch",
                "the request Origin does not match the gateway host")))
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            request.app[SESSIONS_KEY].drop(token)
        target = "/dashboard" if single_port else "/admin/unlock"
        response = web.HTTPFound(target)
        response.del_cookie(SESSION_COOKIE, path="/")
        raise response        # aiohttp 3.14: raise HTTPException, don't return

    async def gateway_status(request: web.Request) -> web.Response:
        """GET /gateway/status (plan route table): administrator-only
        readiness, errors, active requests and timing samples — an adapter
        over the shared registry, telemetry and proxy state (DESIGN).

        Server-side upstream isolation: no origin field; safe display names
        and sanitized last_error diagnostics."""
        snapshot = registry.snapshot()
        rows = {row["server"]: row for row in metrics.admin_view()}
        servers = []
        for info in snapshot.servers:
            row = rows.get(info.name)      # telemetry rows are keyed internally
            display = registry.safe_display_name(info.name)
            servers.append({
                "name": display,
                "state": info.state.value,
                "monitoring": info.monitoring,
                "last_error": (registry.sanitize_error(info.last_error, info.name)
                               if info.last_error else info.last_error),
                "decode_tok_s": row["live_decode_tok_s"] if row else None,
                "prefill_tok_s": row["live_prefill_tok_s"] if row else None,
                "metrics_missing": row["metrics_missing"] if row else True,
                "last_updated": row["last_updated"] if row else None,
            })
        return _no_store(web.json_response({
            "status": "ok",
            "uptime_s": round(time.time() - proxy.started_at, 1),
            "active_streams": proxy.active_streams(),
            "servers": servers,
        }))

    return {"servers": admin_servers, "metrics": admin_metrics,
            "requests_all": admin_requests_all,
            "config": admin_config, "dashboard": admin_dashboard,
            "unlock_form": unlock_form, "unlock_submit": unlock_submit,
            "logout": logout, "gateway_status": gateway_status}


def _add_serving_routes(app: web.Application, proxy: Proxy) -> None:
    """P1.17/P1.18: the native model-serving routes beyond the model list.

    Identical in both listener modes — the legacy public listener adds none
    of them (it stays read-only). Access is enforced by the listener
    middleware: the private listener requires the owner key on every route,
    the single-port listener requires bearer credentials for inference (a
    session unlocks monitoring only) and serves the sanitized catalog and
    image files to anonymous clients.

    - ``GET  /v1/models/{id}``          the catalog entry (public ID or alias)
    - ``POST /v1/responses``            OpenAI Responses API dialect
    - ``POST /v1/messages``             Anthropic Messages dialect
    - ``POST /v1/v1/messages``          ... the alias Anthropic clients given
      ``.../v1`` as their base post (native V1_V1_ALIASES)
    - ``POST /v1/messages/count_tokens``  Anthropic token counting
    - ``POST /v1/v1/messages/count_tokens``  ... the same alias
    - ``POST /v1/images/generations``   conditional image generation
    - ``GET  /v1/images/files/{name}``  image file retrieval (name is access)

    Worker lifecycle controls, filesystems and settings are never proxied
    (DESIGN): ``/props``, ``/slots``, ``/settings``, ``/config``,
    ``/load``, ``/unload`` and ``/completion`` stay on the workers.
    """
    app.router.add_get("/v1/models/{model_id}", proxy.model_detail)
    app.router.add_post("/v1/responses", proxy.responses)
    app.router.add_post("/v1/messages", proxy.messages)
    app.router.add_post("/v1/v1/messages", proxy.messages)
    app.router.add_post("/v1/messages/count_tokens", proxy.count_tokens)
    app.router.add_post("/v1/v1/messages/count_tokens", proxy.count_tokens)
    app.router.add_post("/v1/images/generations", proxy.images)
    app.router.add_get("/v1/images/files/{name}", proxy.image_file)


def _mount_worker_settings(app: web.Application, registry: Registry,
                           session) -> None:
    """P1.5 (M07/M08): the two fixed, validated worker settings adapters.

    Present on the combined (single-port) and legacy private listeners only —
    the public listener stays read-only. Owner authentication is enforced by the
    listener middleware; the gateway resolves the worker through the registry and
    creates a separate server-side request with the configured worker key (the
    same revision admission uses, P0.2). Only the fixed upstream paths
    ``/settings`` and ``/config`` are ever fetched, with redirects disabled. A
    settings failure is isolated: it answers on its own route and leaves
    monitoring and inference functional (M07)."""
    from .worker_settings import Problem, WorkerSettings

    settings = WorkerSettings(registry, session)

    def _origin_gate(request: web.Request):
        # Browser state changes require a matching Origin (DESIGN). Non-browser
        # clients send no Origin and pass; _origin_matches_host validates a
        # present Origin and trusts a forwarded host only from local ingress.
        if not _origin_matches_host(request):
            return _no_store(error_response(GatewayError(
                403, "origin_mismatch",
                "the request Origin does not match the gateway host")))
        return None

    async def worker_settings(request: web.Request) -> web.Response:
        blocked = _origin_gate(request) if request.method == "POST" else None
        if blocked is not None:
            return blocked
        try:
            return _no_store(web.json_response(await settings.handle(request, "settings")))
        except Problem as exc:
            return _no_store(web.json_response(exc.as_dict(), status=exc.status))

    async def worker_config(request: web.Request) -> web.Response:
        blocked = _origin_gate(request) if request.method == "POST" else None
        if blocked is not None:
            return blocked
        try:
            return _no_store(web.json_response(await settings.handle(request, "config")))
        except Problem as exc:
            return _no_store(web.json_response(exc.as_dict(), status=exc.status))

    app.router.add_get("/admin/worker/settings", worker_settings)
    app.router.add_post("/admin/worker/settings", worker_settings)
    app.router.add_get("/admin/worker/config", worker_config)
    app.router.add_post("/admin/worker/config", worker_config)


def build_private_app(config: GatewayConfig, registry: Registry,
                      metrics: MetricsCollector, session, proxy: Proxy | None = None
                      ) -> web.Application:
    """The owner-facing listener (legacy dual mode): inference, admin views,
    gateway health."""
    proxy = proxy if proxy is not None else Proxy(config, registry, session)
    app = web.Application(middlewares=[_owner_auth_middleware()],
                          client_max_size=0)  # the proxy enforces its own bound
    app[CONFIG_KEY] = LiveConfig(config)  # field swapped atomically on reload
    app[SESSIONS_KEY] = SessionStore()
    app.router.add_get("/health", proxy.health)
    app.router.add_get("/v1/models", proxy.models)
    app.router.add_post("/v1/chat/completions", proxy.chat_completions)
    _add_serving_routes(app, proxy)
    handlers = _admin_handlers(registry, metrics, proxy, single_port=False)
    _mount_worker_settings(app, registry, session)
    app.router.add_get("/admin/servers", handlers["servers"])
    app.router.add_get("/admin/metrics", handlers["metrics"])
    app.router.add_post("/admin/requests-all", handlers["requests_all"])
    app.router.add_get("/admin/config", handlers["config"])
    app.router.add_get("/admin", handlers["dashboard"])
    app.router.add_get("/gateway/status", handlers["gateway_status"])
    app.router.add_get("/admin/unlock", handlers["unlock_form"])
    app.router.add_post("/admin/unlock", handlers["unlock_submit"])
    app.router.add_get("/admin/logout", handlers["logout"])
    app.router.add_post("/admin/logout", handlers["logout"])
    app[PROXY_KEY] = proxy
    return app


def _public_middleware():
    """Enforce ``public_requests_per_minute_per_ip`` per client IP on every
    public route. The limit is read per request from the live config, so a
    hot reload changes it immediately (P0.4)."""

    @web.middleware
    async def middleware(request: web.Request, handler):
        limit = request.app[CONFIG_KEY].config.public_requests_per_minute_per_ip
        allowed, retry_after = request.app[RATE_LIMITER_KEY].allow(request, limit)
        if not allowed:
            return web.json_response(
                {"error": {"message": f"too many public requests "
                                      f"({limit} per minute per client)",
                           "type": "gateway_error", "code": "rate_limited"}},
                status=429,
                headers={"Retry-After": str(math.ceil(retry_after))})
        return await handler(request)

    return middleware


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
                # Safe display name: a configured name that carries
                # infrastructure itself is replaced with the opaque worker
                # label (owner directive, 20 December 2026).
                "name": registry.safe_display_name(info.name),
                "server": registry.public_server_label(info.name),
                "health": info.state.value,
                "monitoring": info.monitoring,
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

    async def public_dashboard(request: web.Request) -> web.Response:
        """Anonymous read-only page (plan: GET /dashboard). Bundled HTML that
        polls the sanitized /public/overview snapshot: no keys, addresses,
        versions or prompts, and no credentials are ever required. The legacy
        public listener never offers unlock (P1.7 keeps it read-only)."""
        cfg = request.app[CONFIG_KEY].config
        return web.Response(text=_public_html(False, page_title=cfg.page_title),
                            content_type="text/html")

    app = web.Application(middlewares=[_public_middleware()],
                          client_max_size=PUBLIC_MAX_BODY_BYTES)
    app[CONFIG_KEY] = LiveConfig(config)  # field swapped atomically on reload
    app[RATE_LIMITER_KEY] = PublicRateLimiter()
    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/public/overview", overview)
    app.router.add_get("/gateway/public/metrics", overview)  # plan-route alias
    app.router.add_get("/dashboard", public_dashboard)
    app.router.add_get("/", public_dashboard)
    return app


# P1.7: routes an anonymous client may use on the single-port listener.
# Everything else (admin views, config diagnostics, inference) requires
# credentials and is decided server-side, never by frontend visibility.
# P1.18: the model-detail route serves the same sanitized catalog entry as
# /v1/models, and the image-file route needs no credential — the 32-hex
# name is the access, exactly as the native worker serves it.
_SINGLE_OPEN_PATHS = frozenset(("/health", "/v1/models", "/public/overview",
                                "/gateway/public/metrics", "/dashboard", "/"))
_SINGLE_OPEN_PREFIXES = ("/admin/unlock", "/admin/logout",
                         "/v1/models/", "/v1/images/files/")

#: P1.18: every inference route. A browser session unlocks monitoring and
#: admin views only — these require the bearer credential (route matrix),
#: exactly as POST /v1/chat/completions always has.
_INFERENCE_PATHS = frozenset((
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/v1/v1/messages",                    # Anthropic clients given ".../v1" as base
    "/v1/messages/count_tokens",
    "/v1/v1/messages/count_tokens",
    "/v1/images/generations",
))


def _rate_limited_response(limit: int, retry_after: float) -> web.Response:
    return web.json_response(
        {"error": {"message": f"too many public requests "
                              f"({limit} per minute per client)",
                   "type": "gateway_error", "code": "rate_limited"}},
        status=429,
        headers={"Retry-After": str(math.ceil(retry_after))})


def _single_port_middleware():
    """P1.7: one listener, server-side authorization on every route
    (DESIGN route matrix).

    - ``Authorization: Bearer <api_key>` grants the full surface and bypasses
      the public rate limit (parity with the legacy private listener).
    - A valid session cookie grants monitoring and admin views. Inference is
      the exception: every inference route (P1.18: chat completions,
      responses, messages, token counting, images) requires the bearer
      credential (401 without bearer).
    - An explicit but invalid Authorization header answers 401 even when the
      session cookie is valid — never silently downgraded to another
      credential or to anonymous access.
    - Anonymous clients are rate-limited per client IP (P0.4 parity: the
      limit is read per request from the live config) and may only use the
      open public routes; protected routes answer 401 for API clients or the
      unlock page for browser navigations.
    - Private (authenticated) responses carry Cache-Control: no-store.
    """

    @web.middleware
    async def middleware(request: web.Request, handler):
        cfg = request.app[CONFIG_KEY].config
        api_key = cfg.api_key
        if _remote_credentials_require_https(request):
            # Trust-the-network policy (owner directive 20 December): the
            # transport gate is open, so this hook never refuses; kept wired
            # so the credential-transport policy stays explicit and reversible.
            # Anonymous public monitoring carries no credentials and passes.
            return _no_store(error_response(GatewayError(
                403, "remote_credentials_require_https",
                "remote credentials require HTTPS "
                "(or a trusted TLS-terminating ingress)")))
        bearer = _bearer_state(request, api_key)
        bearer_ok = bearer == "valid"
        token = request.cookies.get(SESSION_COOKIE)
        session_ok = bool(token) and request.app[SESSIONS_KEY].validate(token, api_key)
        authed = bearer_ok or session_ok
        request[GATEWAY_AUTHED_KEY] = authed  # used by the adaptive dashboard

        # Invalid explicit authorization: 401, never downgraded (DESIGN).
        if bearer == "invalid":
            return _no_store(error_response(GatewayError(
                401, "unauthorized",
                "invalid gateway key in the Authorization header "
                "(expected 'Authorization: Bearer <api_key>' from gateway.json)")))

        # Inference requires the bearer credential; a browser session alone
        # unlocks monitoring and admin views only (route matrix). P1.18: every
        # native inference route is covered, not just chat completions.
        if session_ok and not bearer_ok and request.method == "POST" \
                and request.path in _INFERENCE_PATHS:
            return _no_store(error_response(GatewayError(
                401, "bearer_required",
                "inference needs 'Authorization: Bearer <api_key>'; a browser "
                "session unlocks monitoring only")))

        if authed:
            return _no_store(await handler(request))

        limit = cfg.public_requests_per_minute_per_ip
        allowed, retry_after = request.app[RATE_LIMITER_KEY].allow(request, limit)
        if not allowed:
            return _rate_limited_response(limit, retry_after)

        path = request.path
        if path in _SINGLE_OPEN_PATHS or path.startswith(_SINGLE_OPEN_PREFIXES):
            return await handler(request)

        if _wants_html(request):
            return web.Response(text=_unlock_html(page_title=cfg.page_title),
                                content_type="text/html")
        return error_response(GatewayError(
            401, "unauthorized",
            "missing or invalid gateway key "
            "(send 'Authorization: Bearer <api_key>' from gateway.json, "
            "or open the dashboard in a browser to unlock)"))

    return middleware


def build_single_port_app(config: GatewayConfig, registry: Registry,
                          metrics: MetricsCollector, session,
                          proxy: Proxy | None = None) -> web.Application:
    """P1.7: the default single listener. One HTTP endpoint serves public
    monitoring (anonymous, rate-limited) and the authenticated admin +
    inference surface (bearer or session). ``GET /dashboard`` (and ``/``) is
    the same endpoint for everyone — the page renders public or admin from
    the server-side auth state; sign-out returns to public monitoring."""
    proxy = proxy if proxy is not None else Proxy(config, registry, session)
    app = web.Application(middlewares=[_single_port_middleware()],
                          client_max_size=0)  # the proxy enforces its own bound
    app[CONFIG_KEY] = LiveConfig(config)  # field swapped atomically on reload
    app[SESSIONS_KEY] = SessionStore()
    app[RATE_LIMITER_KEY] = PublicRateLimiter()
    handlers = _admin_handlers(registry, metrics, proxy, single_port=True)
    _mount_worker_settings(app, registry, session)

    async def health(request: web.Request) -> web.Response:
        return await proxy.health(request)

    async def models(request: web.Request) -> web.Response:
        # Public IDs and verified limits: no keys, addresses or versions.
        return await proxy.models(request)

    async def overview(request: web.Request) -> web.Response:
        snapshot = registry.snapshot()
        servers = []
        for info in snapshot.servers:
            m = metrics.metrics_of(info.name)
            servers.append({
                # Safe display name: a configured name that carries
                # infrastructure itself is replaced with the opaque worker
                # label (owner directive, 20 December 2026).
                "name": registry.safe_display_name(info.name),
                "server": registry.public_server_label(info.name),
                "health": info.state.value,
                "monitoring": info.monitoring,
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

    async def dashboard(request: web.Request) -> web.Response:
        """GET /dashboard and /: the adaptive endpoint (P1.7). Authenticated
        clients receive the full admin dashboard; anonymous clients receive
        the sanitized public page with an unlock link. The decision is made
        here, server-side, from the live credentials."""
        cfg = request.app[CONFIG_KEY].config
        body = (_dashboard_html(True, page_title=cfg.page_title)
                if request.get(GATEWAY_AUTHED_KEY)
                else _public_html(True, page_title=cfg.page_title))
        return web.Response(text=body, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", proxy.chat_completions)
    _add_serving_routes(app, proxy)
    app.router.add_get("/public/overview", overview)
    app.router.add_get("/gateway/public/metrics", overview)  # plan-route alias
    app.router.add_get("/dashboard", dashboard)
    app.router.add_get("/", dashboard)
    app.router.add_get("/admin/servers", handlers["servers"])
    app.router.add_get("/admin/metrics", handlers["metrics"])
    app.router.add_post("/admin/requests-all", handlers["requests_all"])
    app.router.add_get("/admin/config", handlers["config"])
    app.router.add_get("/admin", handlers["dashboard"])
    app.router.add_get("/gateway/status", handlers["gateway_status"])
    app.router.add_get("/admin/unlock", handlers["unlock_form"])
    app.router.add_post("/admin/unlock", handlers["unlock_submit"])
    app.router.add_get("/admin/logout", handlers["logout"])
    app.router.add_post("/admin/logout", handlers["logout"])
    app[PROXY_KEY] = proxy
    return app


def build_listeners(config: GatewayConfig, registry: Registry,
                    metrics: MetricsCollector, proxy: Proxy,
                    session) -> list[tuple[web.Application, str, int]]:
    """The listener set for a config (P1.7): exactly one app in single-port
    mode (``public_read_only_port`` omitted — the default) or two in legacy
    dual mode (explicit ``public_read_only_port``). Returns
    ``[(app, host, port), ...]``; ``run`` binds each entry."""
    if config.public_read_only_port is None:
        single = build_single_port_app(config, registry, metrics, session, proxy)
        return [(single, config.listen, config.port)]
    private = build_private_app(config, registry, metrics, session, proxy)
    public = build_public_app(config, registry, metrics, proxy)
    return [(private, config.listen, config.port),
            (public, config.listen, config.public_read_only_port)]


async def start_hot_reload(config: GatewayConfig, config_path: str, *,
                           registry: Registry, metrics: MetricsCollector,
                           proxy: Proxy, private_app: web.Application | None = None,
                           public_app: web.Application | None = None,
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
        # Transactional: every component must accept the new config before
        # anything is published. On failure the applied components roll back
        # so the previous state stays consistent, and reload_once() records
        # the failure without advancing the success counters. The live app
        # config (owner-key ring) is published last, so a failed reload never
        # leaves the middleware serving a half-applied world.
        old_config = (private_app[CONFIG_KEY].config if private_app is not None
                      else config)
        done: list[str] = []
        try:
            metrics.apply_config(new_config)
            done.append("metrics")
            proxy.apply_config(new_config)
            done.append("proxy")
            await registry.apply_config(new_config)
            done.append("registry")
        except Exception:
            for name in reversed(done):
                try:
                    if name == "metrics":
                        metrics.apply_config(old_config)
                    elif name == "proxy":
                        proxy.apply_config(old_config)
                    else:
                        await registry.apply_config(old_config)
                except Exception as rollback_exc:  # noqa: BLE001
                    log.warning("rollback of %s failed: %r", name, rollback_exc)
            raise
        if private_app is not None:
            private_app[CONFIG_KEY].config = new_config  # owner-key rotation: immediate
        if public_app is not None:
            # The public rate limit is read per request from the live config,
            # so changing public_requests_per_minute_per_ip applies at once.
            public_app[CONFIG_KEY].config = new_config

    reloader = ConfigReloader(config, config_path, on_apply=on_apply,
                              debounce_seconds=debounce_seconds)
    if private_app is not None:
        private_app[RELOADER_KEY] = reloader
    await reloader.start()
    return reloader


async def run(config: GatewayConfig, config_path: str = "") -> None:
    """Start discovery, metrics, the listeners and config hot reload; run until
    stopped. ``handler_cancellation`` lets aiohttp cancel request handlers when
    their client disconnects, so cancellation propagates to the backends.

    P1.7: one listener in single-port mode (the default), two in legacy dual
    mode (explicit ``public_read_only_port``)."""
    session = new_session()
    registry = Registry(config, session)
    metrics = MetricsCollector(config, registry, session)
    proxy = Proxy(config, registry, session)

    await registry.start()
    await metrics.start()

    listeners = build_listeners(config, registry, metrics, proxy, session)
    primary_app = listeners[0][0]
    secondary_app = listeners[1][0] if len(listeners) > 1 else None

    # Wire the config watcher before the runners freeze the apps: the
    # reloader key is set on unfrozen state (aiohttp 3.14 deprecates
    # changing a started application). start() falls back to polling and
    # never raises, so the listeners always come up afterwards.
    reloader = await start_hot_reload(config, config_path, registry=registry,
                                      metrics=metrics, proxy=proxy,
                                      private_app=primary_app,
                                      public_app=secondary_app)

    runners = []
    for app, host, port in listeners:
        runner = web.AppRunner(app, handler_cancellation=True)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        runners.append(runner)
        log.info("gateway listening on http://%s:%s", host, port)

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
