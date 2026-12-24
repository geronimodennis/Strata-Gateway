"""Application wiring: the listeners, auth, hot reload, lifecycle.

P1.7 single-port mode (default): when ``public_read_only_port`` is omitted,
exactly ONE listener binds ``port``. Access is decided server-side per request:

- Anonymous clients get public monitoring ONLY while the owner has enabled
  ``allow_public_monitoring`` (P1.7 follow-up, gateway/state.py): the public
  dashboard page, ``/public/overview`` and ``/gateway/public/metrics`` —
  rate-limited per client IP (P0.4 parity). When disabled, those paths answer
  the disabled notice page (browsers) or 401 (API clients); ``/health``,
  model discovery, inference and sign-in stay independent of the toggle.
  Protected routes answer 401 (API clients) or the unlock page (browsers).
  No private data is served without credentials.
- ``Authorization: Bearer <api_key>`` (API clients, unchanged) or a valid
  session cookie (browsers unlocked once via ``/admin/unlock``) grants the
  full surface: detailed telemetry, history, backend details, admin config
  and inference. Authenticated requests bypass the public rate limit and
  the monitoring toggle.
- ``GET /dashboard`` (and ``/``) is one endpoint for everyone: the page
  renders public or admin depending on the server-side auth state — one
  Monitor implementation, no second public page (P1.7 follow-up). Sign-out
  returns to public monitoring mode and never changes the toggle. Credentials
  are not gated on transport (owner directive, 20 December 2026,
  trust-the-network): the gateway accepts the protocol that actually arrives
  and protecting the wire is the deployment's responsibility; the session
  cookie's ``Secure`` flag and the proxy's image-file URL scheme still mirror
  the real transport.
- Runtime preferences (P1.7 follow-up, 21 December 2026): the gateway-wide
  ``allow_public_monitoring`` toggle is persisted in ``gateway.state.json``
  beside the active config — the owner's ``gateway.json`` is never written.
  One ``RuntimeState`` instance per process is shared by every listener,
  loaded once at startup (missing/invalid/corrupted/unreadable fails closed
  to disabled) and written only on an authenticated-owner change
  (``POST /admin/state``, Origin-validated, atomic, strict boolean).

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
  configuration changes come only from the filesystem via the reloader —
  ``POST /admin/state`` writes runtime preferences only (the P1.7
  follow-up toggle in gateway.state.json), never gateway.json. Listener
  fields (``listen``, ``port``, ``public_read_only_port``) are
  restart-required and never half-applied; adding or removing
  ``public_read_only_port`` therefore switches mode only on restart.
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

from .bodylimits import (APP_MAX_BODY_BYTES, BodyTimeout, BodyTooLarge,
                         read_bounded_form, read_bounded_json)
from .config import DEFAULT_PAGE_TITLE, GatewayConfig
from .dashboard import (CSP_POLICY, DASHBOARD_HTML, DISABLED_HTML,
                        LOGOUT_HTML, UNLOCK_HTML, GATEWAY_SETTINGS_SECTION)
from .metrics import MetricsCollector, _asdict, public_live
from .proxy import GatewayError, Proxy, error_response, new_session
from .registry import Registry, public_label
from .reload import DEBOUNCE_SECONDS, ConfigReloader
from .state import STATE_FILENAME, RuntimeState, state_path_for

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
#: P1.7 follow-up (21 December 2026): the gateway-wide runtime preferences
#: (gateway.state.json). ONE instance per process is shared by every
#: listener, so all browser sessions and visitors see the same state.
STATE_KEY = web.AppKey("runtime_state", RuntimeState)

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
        # ONE identity rule shared with the proxy's stream slots
        # (gateway.ingress.client_identity, security review 24 December
        # 2026): a trusted local ingress distinguishes visitors by its
        # first X-Forwarded-For entry; a direct remote client is keyed on
        # its socket peer and a self-asserted chain never moves it.
        return _client_identity(request.remote or "",
                                request.headers.get("X-Forwarded-For"))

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
    (P1.18 SDK parity — the Anthropic SDK sends ``x-api-key``; native
    ``terminal/serve/server.py::_authorized``): ``Authorization: Bearer
    <api_key>`` or ``x-api-key: <api_key>``. The bearer token is the
    credential when the Authorization header carries the Bearer scheme (as
    natively); otherwise — no Authorization header, or a non-Bearer scheme —
    the ``x-api-key`` header is the credential, which is exactly the native
    fallback. A request carrying both a Bearer Authorization and an
    ``x-api-key`` is judged on the bearer token alone, so a wrong bearer is
    never rescued by a valid ``x-api-key``.

    - ``"valid"``   — the selected channel's token matches the live owner
      key (constant-time comparison).
    - ``"invalid"`` — an explicit credential that cannot be used: a wrong
      bearer token, or a non-Bearer Authorization with no matching
      ``x-api-key``. Invalid explicit authorization must answer 401 and
      never silently downgrade to anonymous or session access.
    - ``"missing"`` — no Authorization and no ``x-api-key`` header at all.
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


def _host_port(value: str) -> tuple[str, int | None]:
    """Normalize a Host header or an Origin netloc for same-origin checks.

    Returns ``(host, port)``: the host lowercased with any trailing dot
    removed, and the port exactly as written (``None`` when the value carries
    none).  No scheme-based default port is filled in: a TLS-terminating
    ingress makes the arrival scheme uninformative, and browsers omit default
    ports in BOTH the Host header and the Origin, so a portless value matches
    only another portless value.  This preserves the original netloc-
    comparison semantics (scheme-agnostic) while gaining tolerance of case,
    trailing dots and userinfo.  The caller's loopback-alias exception handles
    local development switching between ``localhost``/``127.0.0.1``/``::1``.
    """
    text = str(value or "").strip()
    if "://" not in text:
        text = "//" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "").rstrip(".").casefold()
    try:
        return host, parsed.port
    except ValueError:            # malformed or out-of-range port
        return host, None


def _is_loopback_host(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"}


def _security_headers(headers) -> None:
    """Standard hardening headers on every response (security review,
    23 December 2026; CSP 24 December 2026). ``setdefault`` never
    overwrites an explicit handler value.

    - ``X-Content-Type-Options: nosniff`` — the browser must trust the
      declared Content-Type and never sniff a different one.
    - ``X-Frame-Options: DENY`` — the admin surface stays out of frames
      (clickjacking); the dashboard is a standalone page and is never
      framed legitimately. (The session cookie's ``SameSite=Lax`` already
      keeps a cross-site frame anonymous; DENY removes the surface entirely.)
    - ``Referrer-Policy: no-referrer`` — no external resource is loaded, so
      the gateway URL never leaks as a referrer.
    - ``Content-Security-Policy`` — a STATIC, PRECOMPUTED policy (the
      gateway.dashboard module builds it once at import from the pages'
      inline script hashes): same-origin plus the exact hashed script
      blocks, no eval, no external scripts, no inline handlers. One
      ``setdefault`` on a module constant — no per-request work. Styles
      keep ``unsafe-inline``: the dashboard paints progress bars with
      inline style attributes, and a style value is never a script vector.
    """
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("Content-Security-Policy", CSP_POLICY)


def _security_headers_middleware():
    """Apply :func:`_security_headers` to every response of a listener —
    including the responses raised as ``HTTPException`` redirects (unlock and
    logout), which the handler-wrapping middlewares propagate. Outermost in
    every middleware list so it sees the final response of every route."""

    @web.middleware
    async def middleware(request: web.Request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            _security_headers(exc.headers)
            raise
        _security_headers(response.headers)
        return response

    return middleware


def _origin_matches_host(request: web.Request,
                         allow_null_origin: bool = False) -> bool:
    """Validate Origin on browser state changes (DESIGN). Non-browser clients
    (curl, API tools) send no Origin header and are unaffected. A TLS-
    terminating ingress may rewrite Host, so ``X-Forwarded-Host`` is accepted
    too — but only from a trusted (loopback) ingress: a direct peer cannot
    self-assert a forwarded host to widen the accepted origins (P0.4/P1.7
    centralization). As a narrow local-development compatibility exception,
    ``localhost``/``127.0.0.1``/``::1`` are accepted as aliases of each other
    on an identical port when the socket peer is loopback; remote and
    forwarded mismatches stay rejected.

    ``Origin: null`` (an opaque origin — an embedded/sandboxed browser
    context submitting a same-origin form) is NOT accepted globally. Only the
    unauthenticated unlock form may opt in via ``allow_null_origin``, and
    only when the browser's own ``Sec-Fetch-Site`` — a forbidden header name
    that page script cannot override — reports ``same-origin``. Authenticated
    state changes keep the strict rule, so an opaque origin never weakens the
    session cookie's CSRF protection."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    if origin.strip().casefold() == "null":
        # Opaque origin: trust only the browser's own same-origin verdict,
        # plus a syntactically valid Host (the same-origin verdict already
        # derives the Host from the request target, so no loopback restriction
        # is imposed — a tailnet or machine-name Host stays valid).
        if not allow_null_origin:
            return False
        site = request.headers.get("Sec-Fetch-Site", "").strip().casefold()
        return (site == "same-origin"
                and bool(_host_port(request.headers.get("Host", ""))[0]))
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    origin_host, origin_port = _host_port(origin)
    hosts = {_host_port(request.headers.get("Host", ""))}
    if _trusted_ingress(request):
        forwarded = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        if forwarded:
            hosts.add(_host_port(forwarded))
    if (origin_host, origin_port) in hosts:
        return True
    # Narrow local-development compatibility: localhost/127.0.0.1/::1 are
    # accepted as aliases only when both sides are loopback and the port is
    # identical. This does not widen a remote or forwarded origin.
    if (_trusted_ingress(request) and _is_loopback_host(origin_host)
            and origin_port is not None
            and any(_is_loopback_host(host) and port == origin_port
                    for host, port in hosts)):
        return True
    return False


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


def _logout_html(page_title: str = DEFAULT_PAGE_TITLE) -> str:
    """The GET sign-out confirmation page (security review, 24 December
    2026): a cross-site GET can no longer drop the session; this page posts
    the same-origin logout form instead. The title is substituted last so a
    configured title containing another placeholder is never rescanned."""
    return LOGOUT_HTML.replace("{{PAGE_TITLE}}", _html_escape(page_title))


# P1.5 layout (22 December 2026): the header carries no verbose session
# descriptions. The status bubble conveys the viewer's mode; the far-right
# action group holds only the authentication control (the Fleet rates and
# Gateway Settings buttons are static template parts). Sign out is a POST
# form (security review, 24 December 2026): the browser's Origin validates
# the state change server-side and a cross-site GET can no longer sign the
# owner out; the native form submission needs no script. Sign in keeps
# /admin/unlock and appears only where sign-in is supported — single-port
# mode; the legacy public-only listener intentionally has no authentication.
def _session_html(single_port: bool, public_mode: bool) -> str:
    """The header's far-right authentication control, button-styled."""
    if public_mode:
        if not single_port:
            return ""            # legacy public listener: no unlock offered
        return '<a href="/admin/unlock" class="btn btn-signin">Sign in</a>'
    return ('<form method="post" action="/admin/logout" class="signout-form">'
            '<button type="submit" class="btn btn-signout">Sign out</button>'
            '</form>')


def _status_bubble_html(public_mode: bool) -> str:
    """The header status bubble, inline with the page title.

    Authenticated: the configuration bubble starts in its reloading state —
    the live script takes over (valid / reloading / invalid / restart).
    Public: "Public monitoring" in the same rounded bubble language with a
    green tint and a read-only tooltip; no private configuration
    information is emitted for anonymous visitors.
    """
    if public_mode:
        return ('<span id="banner" class="bubble bubble-public" role="status"'
                ' title="Read-only monitoring">Public monitoring</span>')
    return ('<span id="banner" class="bubble bubble-config reloading"'
            ' role="status">Loading&hellip;</span>')


def _dashboard_html(single_port: bool,
                    page_title: str = DEFAULT_PAGE_TITLE,
                    public_mode: bool = False) -> str:
    """The dashboard page (P1.7 single-port + the P1.7 follow-up unified
    public monitoring; P1.5 layout, 22 December 2026).

    ``public_mode`` renders the SAME Monitor components for anonymous
    visitors — no second implementation: the status bubble carries the
    public-monitoring indicator instead of the configuration bubble, the
    action group carries Sign in instead of Sign out, and the emitted
    script switches to the public polling branch (``PUBLIC_MODE``).

    Security review (23 December 2026): the owner-only "Allow public
    monitoring" section is server-rendered ONLY here for the authenticated
    dashboard — the public page's Gateway Settings dialog carries the Color
    theme control alone, so the admin control is never shipped to anonymous
    visitors (not even hidden). Authorization itself is enforced server-side
    on every admin route regardless of this markup. The title is substituted
    last so a configured title containing another placeholder is never
    rescanned.
    """
    return (DASHBOARD_HTML
            .replace("{{TITLE_SUFFIX}}",
                     " &mdash; public monitoring" if public_mode else "")
            .replace("{{STATUS_BUBBLE}}", _status_bubble_html(public_mode))
            .replace("{{SESSION}}", _session_html(single_port, public_mode))
            .replace("{{PUBLIC_MODE}}", "true" if public_mode else "false")
            .replace("{{GATEWAY_SETTINGS_SECTION}}",
                     GATEWAY_SETTINGS_SECTION if not public_mode else "")
            .replace("{{PAGE_TITLE}}", _html_escape(page_title)))


def _monitoring_disabled_html(page_title: str = DEFAULT_PAGE_TITLE,
                              single_port: bool = True) -> str:
    """The anonymous page shown when public monitoring is OFF (P1.7
    follow-up): the gateway title plus the notice. The sign-in option
    appears only where sign-in is supported — single-port mode; the legacy
    public listener stays read-only without unlock."""
    signin = ('<p><a href="/admin/unlock">Sign in</a> to open the private '
              'dashboard.</p>' if single_port else "")
    return (DISABLED_HTML
            .replace("{{SIGNIN}}", signin)
            .replace("{{PAGE_TITLE}}", _html_escape(page_title)))


# P0.4/P1.7 centralization: the trust rule lives in gateway.ingress so the
# proxy applies exactly the same rule (image-file URL rewriting, P1.18).
# Trust-the-network credential policy (owner directive, 20 December 2026):
# the gateway accepts the protocol that actually arrives and does NOT gate
# credentials on transport; request_is_secure still mirrors the real
# transport for the cookie Secure flag and the proxy URL scheme.
from .ingress import client_identity as _client_identity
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
                    proxy: Proxy, state: RuntimeState,
                    single_port: bool) -> dict:
    """Admin route handlers shared by the private (legacy dual) listener and
    the single-port listener (P1.7). ``single_port`` only changes the
    dashboard note and the post-unlock / post-logout redirect targets; the
    credentials themselves are enforced by the listener middleware and are
    identical in both modes. ``state`` is the gateway-wide runtime state
    (P1.7 follow-up): the same instance both listeners share."""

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
            # P1.7 follow-up: the gateway-wide runtime preference rides the
            # polled fleet payload so the dashboard toggle stays synchronised
            # across every admin session without an extra request.
            "allow_public_monitoring": state.allow_public_monitoring,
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
                "models": [{"public_id": r.public_id,
                            # Owner decision (21 December 2026): the readable
                            # public ID advertised by the catalog; None only
                            # for synthetic routes (never published here).
                            "readable_id": r.readable_id,
                            "model_id": r.model_id,
                            # P1.13 revision: the client display label — the
                            # approved config label, the native name, or the
                            # safe native id (registry.public_label).
                            "display_name": public_label(r),
                            "context": r.context, "output_limit": r.output_limit}
                           for r in info.routes],
            } for info in snapshot.servers],
        })

    async def admin_metrics(request: web.Request) -> web.Response:
        # The row key is the safe display name — it joins the /admin/servers
        # names in the dashboard, so both surfaces carry the same identity.
        # The cached view rows are shared read-only (metrics.py view cache):
        # the relabel is a per-request shallow copy, never a mutation of the
        # cached structure, so /gateway/status keeps reading raw names.
        rows = metrics.admin_view()
        return web.json_response({"servers": [
            dict(row, server=registry.safe_display_name(row["server"]))
            for row in rows]})

    async def admin_requests_all(request: web.Request) -> web.Response:
        """POST /admin/requests-all — toggle the shared monitoring sample
        between the default last-12 request rows and the worker's retained
        window (L06/M09). One shared flag applies to every viewer: the next
        poll cycle switches the upstream fetch, never a per-viewer refetch.

        The body is read against a hard bound before parsing (DoS
        hardening, security review 24 December 2026)."""
        if not _origin_matches_host(request):
            return _no_store(error_response(GatewayError(
                403, "origin_mismatch",
                "the request Origin does not match the gateway host")))
        try:
            body = await read_bounded_json(request)
        except BodyTooLarge as exc:
            return _no_store(error_response(GatewayError(
                413, "body_too_large", str(exc))))
        except BodyTimeout as exc:
            return _no_store(error_response(GatewayError(
                408, "body_read_timeout", str(exc))))
        except Exception:  # noqa: BLE001 - a non-JSON body toggles off
            body = {}
        on = bool(body.get("all")) if isinstance(body, dict) else False
        metrics.set_requests_all(on)
        return _no_store(web.json_response({"requests_all": on}))

    async def admin_state(request: web.Request) -> web.Response:
        """GET/POST /admin/state — the gateway-level runtime preferences
        (P1.7 follow-up, 21 December 2026).

        GET reports the current value; POST applies an authenticated-owner
        change: a strict boolean body, Origin validation for browser state
        changes (the same rule every other POST carries) and atomic
        persistence into gateway.state.json — gateway.json stays untouched.
        Only the explicitly supported setting is exposed; there is no
        arbitrary file or configuration write. Enabling that fails to
        persist leaves public monitoring disabled; disabling revokes
        immediately and reports a warning when the write failed. The
        response carries the effective value, the saved flag and the
        warning — never a path, a key or a raw traceback.
        """
        if request.method == "POST":
            if not _origin_matches_host(request):
                return _no_store(error_response(GatewayError(
                    403, "origin_mismatch",
                    "the request Origin does not match the gateway host")))
            try:
                body = await read_bounded_json(request)
            except BodyTooLarge as exc:
                return _no_store(error_response(GatewayError(
                    413, "body_too_large", str(exc))))
            except BodyTimeout as exc:
                return _no_store(error_response(GatewayError(
                    408, "body_read_timeout", str(exc))))
            except Exception:  # noqa: BLE001 - a non-JSON body is invalid
                return _no_store(error_response(GatewayError(
                    400, "invalid_body",
                    "expected a JSON object "
                    "{'allow_public_monitoring': true|false}")))
            if (not isinstance(body, dict)
                    or "allow_public_monitoring" not in body):
                return _no_store(error_response(GatewayError(
                    400, "invalid_body",
                    "expected {'allow_public_monitoring': true|false}")))
            value = body["allow_public_monitoring"]
            if not isinstance(value, bool):
                return _no_store(error_response(GatewayError(
                    400, "invalid_body",
                    "'allow_public_monitoring' must be true or false")))
            saved, warning = await state.update_async(value)
            if warning:
                # The detailed warning (with the filesystem path) stays in
                # the server-side log; the HTTP payload carries the path-free
                # form only (security review, 24 December 2026).
                log.warning("runtime state: %s", warning)
            return _no_store(web.json_response({
                "allow_public_monitoring": state.allow_public_monitoring,
                "saved": saved,
                "warning": state.public_warning(warning),
            }))
        return _no_store(web.json_response({
            "allow_public_monitoring": state.allow_public_monitoring,
            "state_file": STATE_FILENAME,
        }))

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
        # The unauthenticated unlock form is the one state change that may
        # carry an opaque ``Origin: null`` (an embedded browser submitting a
        # same-origin form): the CSRF secret here is the owner key in the
        # body, not the session cookie, and the browser's own Sec-Fetch-Site
        # verdict must report same-origin (see _origin_matches_host).
        if not _origin_matches_host(request, allow_null_origin=True):
            return _no_store(error_response(GatewayError(
                403, "origin_mismatch",
                "the request Origin does not match the gateway host")))
        # DoS hardening (security review, 24 December 2026): the unauthenticated
        # form is read against a hard bound BEFORE the body is buffered —
        # URL-encoded, multipart and chunked bodies alike — with a clean read
        # deadline so a slow-drip client cannot hold the handler open. The
        # bound is far below the app-wide bound because the form carries one
        # short password field.
        try:
            data = await read_bounded_form(request)
        except BodyTooLarge as exc:
            return _no_store(error_response(GatewayError(
                413, "body_too_large", str(exc))))
        except BodyTimeout as exc:
            return _no_store(error_response(GatewayError(
                408, "body_read_timeout", str(exc))))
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
        """GET/POST /admin/logout — sign out (security review, 24 December
        2026).

        POST drops the session and clears the cookie, Origin-validated like
        every other browser state change — this is what the dashboard's Sign
        out control posts. GET no longer drops the session: a cross-site GET
        (an ``<img>`` prefetch, a lured link, a warm cache) cannot sign the
        owner out. It serves a small confirmation page whose form posts the
        same-origin logout instead, so the GET entry point stays usable
        without the CSRF logout. Single-port mode returns to public
        monitoring (P1.7)."""
        if request.method == "POST":
            if not _origin_matches_host(request):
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
        cfg = request.app[CONFIG_KEY].config
        return _no_store(web.Response(
            text=_logout_html(page_title=cfg.page_title),
            content_type="text/html",
            headers={"Cache-Control": "no-store"}))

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
            "state": admin_state,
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
                      metrics: MetricsCollector, session, proxy: Proxy | None = None,
                      state: RuntimeState | None = None) -> web.Application:
    """The owner-facing listener (legacy dual mode): inference, admin views,
    gateway health. P1.7 follow-up: the shared runtime state instance gates
    the public listener's monitoring surface and serves /admin/state."""
    proxy = proxy if proxy is not None else Proxy(config, registry, session)
    state = state if state is not None else RuntimeState()
    app = web.Application(middlewares=[_security_headers_middleware(),
                                       _owner_auth_middleware()],
                          client_max_size=APP_MAX_BODY_BYTES)
    app[CONFIG_KEY] = LiveConfig(config)  # field swapped atomically on reload
    app[SESSIONS_KEY] = SessionStore()
    app[STATE_KEY] = state                # the shared runtime state instance
    app.router.add_get("/health", proxy.health)
    app.router.add_get("/v1/models", proxy.models)
    app.router.add_post("/v1/chat/completions", proxy.chat_completions)
    _add_serving_routes(app, proxy)
    handlers = _admin_handlers(registry, metrics, proxy, state,
                               single_port=False)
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
    app.router.add_get("/admin/state", handlers["state"])
    app.router.add_post("/admin/state", handlers["state"])
    app[PROXY_KEY] = proxy
    return app


#: P1.7 follow-up (21 December 2026): the trend-series cap for the public
#: snapshot — smaller than the private ``SERIES_CAP`` so the public payload
#: stays light while the charts still draw (bounded shared history).
PUBLIC_SERIES_CAP = 120

#: P1.7 follow-up: engine fields withheld from the public snapshot — the raw
#: backend model id (the approved display label is published via the catalog
#: instead) and the internal engine version.
_PUBLIC_ENGINE_FIELDS = ("max_context", "kv_resident", "expert_slots",
                         "expert_cache_mib", "mtp_max", "lookup", "images", "gen")
_PUBLIC_ENGINE_LABELS = {
    "kv": ("int4", "int8", "fp16", "f16", "bf16", "q8_0", "q4_0", "auto"),
    "spec": ("on", "off", "auto", "mtp", "lookup", "none"),
    "drafting": ("on", "off", "auto", "mtp", "lookup", "none", "draft", "ngram"),
    "cvec": ("on", "off", "none"),
}


def _public_engine(engine):
    result = {key: engine.get(key) for key in _PUBLIC_ENGINE_FIELDS}
    for key, allowed in _PUBLIC_ENGINE_LABELS.items():
        value = engine.get(key)
        numeric = key in ("spec", "cvec") and type(value) is int
        result[key] = value if numeric or value in allowed else None
    return result


def _public_request_row(timing) -> dict | None:
    """The last-request timing row without its identifier: request ids and
    client identifiers stay private; counts, times and rates are anonymized
    aggregates."""
    if timing is None:
        return None
    row = _asdict(timing)
    row.pop("id", None)
    if row["finish"] not in ("stop", "length", "max_tokens", "cancel",
                             "cancelled", "disconnect", "error", "timeout",
                             "tool_calls", "done", "eos", "aborted"):
        row["finish"] = None
    return row


def _public_overview(registry: Registry, metrics: MetricsCollector,
                     proxy: Proxy) -> dict:
    """The allowlisted public snapshot (P1.7 follow-up, 21 December 2026).

    Built from the SAME shared per-worker samples the private views read —
    one upstream poll per worker feeds every viewer, so anonymous pages
    never trigger extra worker requests. The pre-existing fields are kept
    (compatibility); the monitoring fields mirror the admin payload shapes
    the Monitor renderer already consumes, restricted to the approved
    allowlist: no keys, addresses, raw backend ids, internal versions,
    prompts, outputs, reasoning, tool content, client ids or raw request
    rows. Missing telemetry stays explicit (``metrics_missing``), never
    synthesized.
    """
    snapshot = registry.snapshot()
    servers = []
    for info in snapshot.servers:
        m = metrics.metrics_of(info.name)
        entry = {
            # Safe display name: a configured name that carries
            # infrastructure itself is replaced with the opaque worker
            # label (owner directive, 20 December 2026).
            "name": registry.safe_display_name(info.name),
            "server": registry.public_server_label(info.name),
            # P1.5: the opaque worker-revision token — the public page
            # persists worker identity without the raw origin.
            "rev": registry.public_server_revision(info.name),
            "health": info.state.value,
            "monitoring": info.monitoring,
            "models": [{"id": r.readable_id or r.public_id,
                        # Owner decision (21 December 2026): advertise the
                        # readable public ID by default; the opaque m_ token
                        # stays a valid routing key.
                        # P1.13 revision: the client display label — the
                        # approved config label, the native name, or the
                        # safe native id (registry.public_label), with the
                        # worker display name appended.
                        "name": public_label(r),
                        "context": r.context,
                        "output": r.output_limit} for r in info.routes],
            "decode_tok_s": (round(m.live_decode_tok_s, 1)
                             if m and m.live_decode_tok_s is not None else None),
            "prefill_tok_s": (round(m.live_prefill_tok_s, 1)
                              if m and m.live_prefill_tok_s is not None else None),
        }
        if m is None:
            entry["metrics_missing"] = True
        else:
            # R2 (P0): every public group is an explicit allowlist with
            # declared types over the shared sample. ``live`` carries only
            # the approved fields with matching types (finite numbers, real
            # strings, real ints — invalid or unexpected values are omitted,
            # never passed through raw); ``engine``/``hardware``/``totals``/
            # ``conversation_cache``/``series`` are normalized and typed at
            # ingest (including the strictly validated PCIe bottleneck
            # object), so no arbitrary dict, prompt, output, tool content,
            # credential, address, version, request id or raw error can
            # reach an anonymous client through any of them.
            entry.update({
                "state": m.state,
                "metrics_missing": m.metrics_missing,
                "last_updated": m.last_updated,
                "live_decode_tok_s": m.live_decode_tok_s,
                "live_prefill_tok_s": m.live_prefill_tok_s,
                "live": public_live(m.live),
                "last_request": _public_request_row(m.last_request),
                "engine": _public_engine(m.engine),
                "hardware": dict(m.hardware),
                "totals": dict(m.totals),
                "conversation_cache": {
                    **m.conversation_cache,
                    "last_event": (m.conversation_cache.get("last_event")
                                   if m.conversation_cache.get("last_event") in
                                   ("park", "restore", "evict", "hit", "miss", "restored from disk",
                                    "parked", "restored", "evicted") else None)},
                "restarts": m.restarts,
                "series": {k: list(v)[-PUBLIC_SERIES_CAP:]
                           for k, v in m.series.items()},
            })
        servers.append(entry)
    return {
        "uptime_s": round(time.time() - proxy.started_at, 1),
        "active_streams": proxy.active_streams(),
        "servers": servers,
    }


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
                     metrics: MetricsCollector, proxy: Proxy,
                     state: RuntimeState | None = None) -> web.Application:
    """The anonymous read-only listener. No generation, no unlock, no secrets.

    P1.7 follow-up (21 December 2026): the monitoring surface is gated by
    the gateway-wide runtime state — the SAME ``RuntimeState`` instance the
    private listener holds. When public monitoring is disabled, anonymous
    clients get the disabled notice page (no sign-in here: the legacy
    public listener stays read-only without unlock) and the monitoring
    endpoints answer 401. Model discovery (``/v1/models``) stays open —
    discovery and inference authentication are independent of the toggle.
    """
    state = state if state is not None else RuntimeState()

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

    def _disabled(request: web.Request) -> web.Response:
        cfg = request.app[CONFIG_KEY].config
        return web.Response(
            text=_monitoring_disabled_html(page_title=cfg.page_title,
                                           single_port=False),
            content_type="text/html",
            headers={"Cache-Control": "no-store"})

    async def overview(request: web.Request) -> web.Response:
        if not state.allow_public_monitoring:
            return error_response(GatewayError(
                401, "public_monitoring_disabled",
                "public monitoring is disabled "
                "(the owner can enable it in the dashboard)"))
        # Server-side allowlist over the shared samples: no keys, addresses,
        # versions, prompts or raw request rows; no-store keeps browsers from
        # serving a stale cached snapshot.
        return web.json_response(_public_overview(registry, metrics, proxy),
                                 headers={"Cache-Control": "no-store"})

    async def public_dashboard(request: web.Request) -> web.Response:
        """Anonymous read-only page (plan: GET /dashboard). P1.7 follow-up:
        the unified Monitor page in public mode — the same components,
        layout and rendering logic the authenticated dashboard uses, fed
        by the sanitized /public/overview snapshot only. No keys, addresses,
        versions or prompts, and no credentials are ever required. The
        legacy public listener never offers unlock (P1.7 keeps it
        read-only)."""
        if not state.allow_public_monitoring:
            return _disabled(request)
        cfg = request.app[CONFIG_KEY].config
        return web.Response(
            text=_dashboard_html(False, page_title=cfg.page_title,
                                 public_mode=True),
            content_type="text/html",
            headers={"Cache-Control": "no-store"})

    app = web.Application(middlewares=[_security_headers_middleware(),
                                       _public_middleware()],
                          client_max_size=PUBLIC_MAX_BODY_BYTES)
    app[CONFIG_KEY] = LiveConfig(config)  # field swapped atomically on reload
    app[RATE_LIMITER_KEY] = PublicRateLimiter()
    app[STATE_KEY] = state                # the shared runtime state instance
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

#: P1.7 follow-up (21 December 2026): the monitoring surface an anonymous
#: client may reach ONLY when the owner has enabled public monitoring
#: (gateway/state.py). Model discovery (/v1/models*), gateway liveness
#: (/health) and the image-file route stay open regardless — discovery and
#: inference authentication are independent of the toggle.
_MONITORING_PATHS = frozenset(("/", "/dashboard", "/public/overview",
                               "/gateway/public/metrics"))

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
    - P1.7 follow-up (21 December 2026): anonymous access to the monitoring
      routes additionally requires the gateway-wide ``allow_public_monitoring``
      runtime state (gateway/state.py, shared by every listener). When
      disabled they answer the disabled page (browsers) or 401 (API
      clients); model discovery, inference and sign-in stay independent of
      the toggle.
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

        # P1.7 follow-up (21 December 2026): the public-monitoring toggle.
        # Anonymous visitors reach the monitoring surface only while the
        # owner has enabled it; the runtime state is gateway-wide and shared
        # by every listener. When disabled, monitoring paths answer the
        # disabled page (browsers) or 401 (API clients) — server-side, never
        # by frontend visibility. Model discovery and inference stay
        # independent of the toggle (bearer/session rules above are
        # untouched).
        state = request.app[STATE_KEY]
        path = request.path
        if not state.allow_public_monitoring and path in _MONITORING_PATHS:
            if _wants_html(request):
                return _no_store(web.Response(
                    text=_monitoring_disabled_html(page_title=cfg.page_title),
                    content_type="text/html",
                    headers={"Cache-Control": "no-store"}))
            return _no_store(error_response(GatewayError(
                401, "public_monitoring_disabled",
                "public monitoring is disabled "
                "(the owner can enable it in the dashboard)")))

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
                          proxy: Proxy | None = None,
                          state: RuntimeState | None = None) -> web.Application:
    """P1.7: the default single listener. One HTTP endpoint serves public
    monitoring (anonymous, rate-limited) and the authenticated admin +
    inference surface (bearer or session). ``GET /dashboard`` (and ``/``) is
    the same endpoint for everyone — the page renders public or admin from
    the server-side auth state; sign-out returns to public monitoring.

    P1.7 follow-up (21 December 2026): anonymous monitoring additionally
    requires the gateway-wide ``allow_public_monitoring`` runtime state
    (gateway/state.py) — the middleware gates the monitoring paths, the
    owner changes it through /admin/state, and model discovery and
    inference authentication stay independent of the toggle."""
    proxy = proxy if proxy is not None else Proxy(config, registry, session)
    state = state if state is not None else RuntimeState()
    app = web.Application(middlewares=[_security_headers_middleware(),
                                       _single_port_middleware()],
                          client_max_size=APP_MAX_BODY_BYTES)
    app[CONFIG_KEY] = LiveConfig(config)  # field swapped atomically on reload
    app[SESSIONS_KEY] = SessionStore()
    app[RATE_LIMITER_KEY] = PublicRateLimiter()
    app[STATE_KEY] = state                # the shared runtime state instance
    handlers = _admin_handlers(registry, metrics, proxy, state,
                               single_port=True)
    _mount_worker_settings(app, registry, session)

    async def health(request: web.Request) -> web.Response:
        return await proxy.health(request)

    async def models(request: web.Request) -> web.Response:
        # Public IDs and verified limits: no keys, addresses or versions.
        return await proxy.models(request)

    async def overview(request: web.Request) -> web.Response:
        # Server-side allowlist over the shared samples (no keys, addresses,
        # versions, prompts or raw request rows); no-store keeps browsers
        # from serving a stale cached snapshot.
        return web.json_response(_public_overview(registry, metrics, proxy),
                                 headers={"Cache-Control": "no-store"})

    async def dashboard(request: web.Request) -> web.Response:
        """GET /dashboard and /: the adaptive endpoint (P1.7). Authenticated
        clients receive the full admin dashboard; anonymous clients receive
        the SAME Monitor page in public mode (P1.7 follow-up — one Monitor
        implementation, server-side decision from the live credentials).
        The middleware has already gated the monitoring paths when public
        monitoring is disabled, so an anonymous client reaching here always
        has the toggle enabled."""
        cfg = request.app[CONFIG_KEY].config
        body = _dashboard_html(True, page_title=cfg.page_title,
                               public_mode=not request.get(GATEWAY_AUTHED_KEY))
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
    app.router.add_get("/admin/state", handlers["state"])
    app.router.add_post("/admin/state", handlers["state"])
    app[PROXY_KEY] = proxy
    return app


def build_listeners(config: GatewayConfig, registry: Registry,
                    metrics: MetricsCollector, proxy: Proxy,
                    session, state: RuntimeState | None = None
                    ) -> list[tuple[web.Application, str, int]]:
    """The listener set for a config (P1.7): exactly one app in single-port
    mode (``public_read_only_port`` omitted — the default) or two in legacy
    dual mode (explicit ``public_read_only_port``). Returns
    ``[(app, host, port), ...]``; ``run`` binds each entry. ``state`` is the
    gateway-wide runtime state (P1.7 follow-up) — ONE instance shared by
    every listener, so public and private surfaces never diverge."""
    if config.public_read_only_port is None:
        single = build_single_port_app(config, registry, metrics, session,
                                       proxy, state)
        return [(single, config.listen, config.port)]
    private = build_private_app(config, registry, metrics, session, proxy,
                                state)
    public = build_public_app(config, registry, metrics, proxy, state)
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

    # P1.7 follow-up (21 December 2026): the gateway-wide runtime
    # preferences load ONCE at startup from gateway.state.json beside the
    # active config — a missing, invalid, corrupted or unreadable file
    # fails closed to disabled with a local warning. ONE instance is shared
    # by every listener; the file is never read again per request and the
    # owner's gateway.json is never written.
    state = RuntimeState(state_path_for(config_path or config.source_path))
    state.load()
    log.info("public monitoring %s",
             "enabled" if state.allow_public_monitoring else "disabled")

    await registry.start()
    await metrics.start()

    listeners = build_listeners(config, registry, metrics, proxy, session,
                                state)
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
