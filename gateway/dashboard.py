"""Embedded dashboards: HTML pages, no external assets or scripts.

Private listener (``GET /admin``, behind the owner key) — polls the admin
endpoints every second (M09: one shared upstream monitoring sample per worker
per second) and renders the P1.5 monitor layout (MONITOR-REQUIREMENTS.md
L01–L08, M01–M10) against the native Strata Monitor as the visual and
calculation reference:

- L01: gateway title, session indicator and Sign out; a full-width
  configuration banner that distinguishes configuration validity, last
  reload, dashboard refresh and worker sample time (a valid configuration
  never implies fresh telemetry).
- L02/M01: one equal-width card per worker (name and phase at top, model
  below, prominent current tok/s next to Details, then health and model
  count); the chosen card is marked Selected; an idle worker shows no current
  generation rate. The active gateway stream count and a collapsed Fleet
  rates overview sit beneath the cards.
- L03: the selected worker and its sample timestamp on the left, Monitor /
  About / Settings / Overview controls on the right, and a retained-request
  checkbox underneath. Monitor is the default tab; Overview clears the
  selection and detail pane; each worker's unsaved settings edits survive
  switching away and back. P1.5 navigation state (owner directive, 20
  December): the selected server (stable opaque label + opaque worker
  revision token — never the raw origin), the active tab and the
  Request-diagnostics / Sample-History / Fleet-rates disclosures persist across refreshes and hard reloads via this tab's
  sessionStorage — per-tab independent, restored before the first render, and
  cleared on removal/replacement, logout and confirmed session expiry; only
  navigation state is stored (no keys, raw origins, telemetry or unsaved
  settings).
- L04/M02: a full-width Model state card with six labeled color indicators
  (Idle and Unloaded neutral, Reading blue, Generating green, Queued amber,
  Error red), phase text, a right-aligned queue count and a horizontal
  progress bar; queue depth is distinguished from active work; unknown totals
  show indeterminate progress; no private reasoning text is shown.
- L05/M03: metric cards (Model, Speed, GPU load, VRAM, GPU temperature, Power,
  then CPU, System RAM, Disk read, PCIe receive) with real history sparklines,
  units, session averages, min/max for the displayed window and explicit
  unavailable states; zero is a valid reading; missing samples make gaps in
  the traces.
- L06/M04–M05: an open-bottom segmented context gauge (cached purple, reading
  blue, answer green, free charcoal) with a centered percent and
  used/capacity, experts/RAM/temperature bars beneath it, and the recent
  requests table (newest first, sticky header, default 12 rows, expansion to
  the retained window, scroll and focus preserved through refresh).
- L07/M07: Conversation cache and Session totals summary cards with collapsed
  Request diagnostics and Sample history beneath; expansion survives polling.
- L08/M10: dark responsive layout, reading-order reflow, no page-wide
  horizontal scrolling, keyboard-accessible controls, labels readable without
  color.

M06 About shows engine version, model, context, KV cache and residency,
experts, speculation, vision, GPU, CPU, RAM and copyable gateway connection
details that use the gateway's routable model ID and external URL. M07/M08
Settings separate shared defaults (subsequent requests) from persisted
configuration (next model start), distinguish unavailable/read-only/inherited
values, confirm before writing, reject stale revisions and never restart a
model as part of a save (worker_settings.py).

Public monitoring (P1.7 follow-up, owner decision 21 December 2026) — the
SAME Monitor page renders for anonymous visitors when the owner has
enabled ``allow_public_monitoring`` (gateway/state.py, persisted in
gateway.state.json): one Monitor implementation, no second page. The
public branch (``PUBLIC_MODE``) polls only the sanitized ``/public/overview``
snapshot — the server-side allowlist over the shared samples — and adapts
it onto the admin payload shapes the renderer already consumes; fields the
snapshot omits render their missing-state markers. No keys, addresses,
versions, prompts or credentials ever appear, and the public page never
redirects: a 401 means monitoring is disabled, the displayed information
clears on the next tick, the monitoring status containers and controls are
removed (including the fleet rates modal) and the bubble says so. When
disabled, anonymous visitors get the static ``DISABLED_HTML`` notice
(gateway.app) instead.

Single-port mode (P1.7): with ``public_read_only_port`` omitted there is one
listener. ``GET /dashboard`` (and ``/``) is the same endpoint for everyone —
anonymous clients get the public monitoring branch above (with an unlock
link, and only while the owner allows it), and authenticated clients
(bearer or a valid session) get the full admin dashboard. The choice is
made server-side per request; the pages carry ``{{STATUS_BUBBLE}}`` /
``{{SESSION}}`` / ``{{TITLE_SUFFIX}}`` / ``{{PUBLIC_MODE}}`` / ``{{PAGE_TITLE}}``
slots filled by gateway.app (the page title comes from the ``pageTitle``
config field). P1.5 layout (22 December 2026): the header carries the page
title, the status bubble (configuration for owners, public monitoring for
anonymous visitors) and the docked action group (Sign out / Sign in); the
status row below the divider holds the timestamp bubble and the
active-gateway-streams bubble. The Fleet rates button and the Gateway
Settings button open native modal dialogs: the fleet rates table, and —
owner directive (23 December 2026) — the Color theme segmented control
([System][Light][Dark], replacing the header dropdown) plus the gateway-
level "Allow public monitoring" checkbox (owner-only; the state is read
from the polled fleet payload, never from browser storage). Public mode
opens the same dialog with the theme control only — the admin setting is
never exposed to anonymous visitors.

Authentication (P0.3): the private page itself carries no credentials. A
browser that reaches the private listener without a session is shown the
unlock page (``/admin/unlock``); submitting the owner key starts a
server-side session behind an HttpOnly cookie — the key never reaches browser
storage. Sessions expire (12 h), can be signed out via the "Sign out"
button, and are bound to the key they were created with. API clients keep
using the
bearer header. Public listeners never expose an unlock or admin route, and
the pages never show API keys or the raw configuration.
"""

import base64
import hashlib
import re
from pathlib import Path

_logo = Path(__file__).with_name("strata-gateway-logo.svg")
if not _logo.exists():  # source checkout
    _logo = _logo.parent.parent / "assets" / _logo.name
_LOGO = _logo.read_text(encoding="utf-8")
# Fit the visible layers and arch to the heading's cap height.
_HEADER_LOGO = _LOGO.replace('viewBox="0 0 512 512"', 'viewBox="88 194 336 126"')
_THEME_JS = """
  // The theme preference is browser-local ("strata-gateway.theme"): "system"
  // (the default) follows the OS colour scheme live; an explicit choice
  // persists, every same-origin tab syncs via the storage event, and a
  // bfcache restore re-reads it. ``control`` is an optional adapter —
  // { reflect(pref), onPick(handler) } — supplied by the Gateway Settings
  // dialog's segmented theme toggle (owner directive, 23 December 2026);
  // pages without a control (the unlock page, the disabled notice) only
  // apply the saved preference. The control interface keeps the persisted
  // behaviour identical for any control shape.
  function wireTheme(control) {
    var key = "strata-gateway.theme", current = "system", localOnly = false;
    var query = null;
    try { query = window.matchMedia("(prefers-color-scheme: dark)"); }
    catch (err) {}
    function apply(pref) {
      if (pref !== "light" && pref !== "dark" && pref !== "system") { return; }
      current = pref;
      if (control) { control.reflect(pref); }
      var dark = pref === "dark" || (pref === "system" && (!query || query.matches));
      document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
    }
    function sync() {
      if (localOnly) { return; }
      var saved;
      try { saved = window.localStorage.getItem(key); } catch (err) { return; }
      apply(saved === null ? "system" : saved);
    }
    apply(current);
    sync();
    if (control) {
      control.onPick(function (pref) {
        if (["light","dark","system"].indexOf(pref) < 0) { return; }
        try { window.localStorage.setItem("strata-gateway.theme", pref); localOnly = false; }
        catch (err) { localOnly = true; }
        apply(pref);
      });
    }
    window.addEventListener("storage", function (ev) {
      if (ev.key === key || ev.key === null) { sync(); }
    });
    window.addEventListener("pageshow", function (ev) { if (ev.persisted) { sync(); } });
    if (query) {
      var onSystem = function () { if (current === "system") { apply(current); } };
      if (query.addEventListener) { query.addEventListener("change", onSystem); }
      else if (query.addListener) { query.addListener(onSystem); }
    }
  }
"""

UNLOCK_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{PAGE_TITLE}} &mdash; unlock</title>
<script>\n(function () {\n""" + _THEME_JS + """  wireTheme();\n})();\n</script>
<style>
  :root { --bg: #14161a; --surface: #1d2026; --line: #2a2e36;
          --ink: #d7dae0; --muted: #8a919e; --blue: #8ab4f8; }
  [data-theme="light"] { --bg: #eef0f4; --surface: #ffffff; --line: #c3c9d4;
          --ink: #171a20; --muted: #4c5566; --blue: #155fc0; }
  body { font-family: Consolas, Cascadia Mono, monospace; background: var(--bg);
         color: var(--ink); margin: 4rem auto; max-width: 26rem; padding: 0 1rem; }
  h1 { font-size: 1.15rem; margin-bottom: 0.2rem; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .error { background: #2d1517; border: 1px solid #c62828; border-radius: 4px;
           padding: 0.5rem 0.8rem; margin: 1rem 0; font-size: 0.85rem;
           color: #ef9a9a; }
  [data-theme="light"] .error { background: #fbeaec; border-color: #c62828;
           color: #a01e30; }
  input { width: 100%; padding: 0.55rem; margin: 1rem 0; background: var(--surface);
          color: var(--ink); border: 1px solid var(--line); border-radius: 4px;
          font-family: inherit; box-sizing: border-box; }
  input:focus { outline: 1px solid var(--blue); }
  button { padding: 0.5rem 1.4rem; background: var(--surface); color: var(--ink);
           border: 1px solid var(--line); border-radius: 4px; cursor: pointer;
           font-family: inherit; }
  button:hover { border-color: var(--muted); }
  footer { margin-top: 1.4rem; }
  header { display: flex; align-items: center; justify-content: space-between;
           gap: 1rem; overflow-wrap: anywhere; }
  header a { display: grid; place-items: center; flex: none;
             width: 44px; height: 44px; color: var(--blue); border-radius: 6px; }
  header a:hover { background: var(--surface); }
  header svg { display: block; width: 24px; height: 24px; }
  header a:focus-visible { outline: 2px solid var(--blue); border-radius: 6px; }
</style>
</head>
<body>
<header><h1>{{PAGE_TITLE}}</h1>
  <a href="/" title="Home" aria-label="Home">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
         stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M2 11 12 2l10 9M5 9v12h5v-7h4v7h5V9"/>
    </svg>
  </a>
</header>
<div class="muted">Private admin listener &mdash; enter the owner key from gateway.json.</div>
{{ERROR}}
<form method="post" action="/admin/unlock">
  <input type="password" name="api_key" placeholder="Owner key" autofocus required>
  <button type="submit">Unlock</button>
</form>
<footer class="muted">The key is validated once and kept in an HttpOnly session
cookie &mdash; never in browser storage. API clients keep using the bearer
header. Sessions expire after 12 hours.</footer>
</body>
</html>
"""

# Security review (24 December 2026): sign-out is POST-based. GET /admin/logout
# no longer drops the session (a cross-site GET cannot sign the owner out); it
# serves this confirmation page whose form posts the same-origin logout. The
# theme script block is byte-identical to the unlock page's, so the CSP
# script-hash set gains no extra entry.
LOGOUT_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{PAGE_TITLE}} &mdash; sign out</title>
<script>\n(function () {\n""" + _THEME_JS + """  wireTheme();\n})();\n</script>
<style>
  :root { --bg: #14161a; --surface: #1d2026; --line: #2a2e36;
          --ink: #d7dae0; --muted: #8a919e; --red: #ff5a6e; }
  [data-theme="light"] { --bg: #eef0f4; --surface: #ffffff; --line: #c3c9d4;
          --ink: #171a20; --muted: #4c5566; --red: #c2263a; }
  body { font-family: Consolas, Cascadia Mono, monospace; background: var(--bg);
         color: var(--ink); margin: 4rem auto; max-width: 26rem; padding: 0 1rem; }
  h1 { font-size: 1.15rem; margin-bottom: 0.2rem; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  form { margin-top: 1.4rem; }
  button { padding: 0.5rem 1.4rem; background: var(--surface); color: var(--ink);
           border: 1px solid #8a3b45; border-radius: 4px; cursor: pointer;
           font-family: inherit; }
  button:hover { background: #2d1517; border-color: var(--red); }
  [data-theme="light"] button:hover { background: #fbeaec; }
  footer { margin-top: 1.4rem; }
</style>
</head>
<body>
<h1>{{PAGE_TITLE}}</h1>
<div class="muted">Sign out of the gateway session on this browser.</div>
<form method="post" action="/admin/logout">
  <button type="submit">Sign out</button>
</form>
<footer class="muted">Signing out drops the session cookie; the owner key is
never stored in the browser. Public monitoring is unaffected.</footer>
</body>
</html>
"""

#: The owner-only "Allow public monitoring" section inside the Gateway
#: Settings dialog (security review, 23 December 2026). Server-rendered
#: ONLY on the authenticated dashboard: anonymous visitors never receive
#: the admin control at all — not even hidden — so the public page's
#: dialog carries the Color theme segmented control alone.
#: :func:`gateway.app._dashboard_html` substitutes this into
#: DASHBOARD_HTML's ``{{GATEWAY_SETTINGS_SECTION}}`` placeholder for the
#: private dashboard and the empty string for the public one. The section
#: starts hidden; ``renderGatewayToggle`` reveals it in admin mode only.
GATEWAY_SETTINGS_SECTION = """        <section id="gateway-settings" class="settings-group"
                 aria-label="Gateway settings" hidden>
          <label class="toggle-row">
            <input type="checkbox" id="allow-public-monitoring">
            <span>Allow public monitoring</span>
          </label>
          <div class="muted toggle-desc">Allow anyone to view read-only performance metrics, worker availability and approved model and worker names. Applies gateway-wide to every visitor and survives restarts.</div>
          <div class="msg" id="gateway-msg" hidden></div>
        </section>"""

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{PAGE_TITLE}}{{TITLE_SUFFIX}}</title>
<script>
  (function () {
    // P1.5 theme (light/dark/system, 22 December 2026): apply the saved
    // preference before the first paint so the page never flashes. The
    // default follows the OS ("system"); unavailable storage or matchMedia
    // falls back to dark — the existing theme. Browser-local only.
    var theme = "dark";
    try {
      var saved = window.localStorage.getItem("strata-gateway.theme");
      if (saved === "light" || saved === "dark") { theme = saved; }
      else if (window.matchMedia
               && window.matchMedia("(prefers-color-scheme: light)").matches) {
        theme = "light";
      }
    } catch (err) { }
    document.documentElement.setAttribute("data-theme", theme);
  })();
</script>
<style>
  :root {
    --bg: #14161a; --surface: #1a1e24; --surface-2: #22262d; --line: #2a2e36;
    --line-soft: #22262d; --ink: #e8eaee; --muted: #8a919e;
    --mint: #34d399; --mint-dark: #1f7a5a; --blue: #3aa9ff; --amber: #f5b53d;
    --ctx-cache: #a78bfa; --ctx-reading: #3aa9ff; --ctx-answer: #34d399;
    --red: #ff5a6e; --charcoal: #3a4048;
    /* Skeleton shimmer highlight (owner directive, 26 December 2026); the
       light palette overrides it below so the sweep stays visible on both. */
    --sk-glint: rgba(255, 255, 255, 0.09);
    /* P1.5 follow-up: readable sans-serif for general UI, monospace reserved
       for identifiers and technical values (native Strata's type hierarchy). */
    --font: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue",
            Arial, sans-serif;
    --font-mono: ui-monospace, "Cascadia Code", Consolas, "Courier New",
                 monospace;
  }
  /* P1.5 theme (light/dark/system, 22 December 2026): dark tokens above are
     the default and fallback; the saved preference (or the OS via the head
     script) selects the theme. The light palette keeps WCAG AA contrast for
     every text pairing (muted text, mint, blue, amber, red on light
     surfaces). */
  [data-theme="light"] {
    --bg: #eef0f4; --surface: #ffffff; --surface-2: #e4e7ee; --line: #c3c9d4;
    --line-soft: #d6dae2; --ink: #171a20; --muted: #4c5566;
    --mint: #0c7a55; --mint-dark: #0c7a55; --blue: #155fc0; --amber: #8a5d00;
    --ctx-cache: #6d28d9; --ctx-reading: #155fc0; --ctx-answer: #0c7a55;
    --red: #c2263a; --charcoal: #5c6470;
    --sk-glint: rgba(23, 26, 32, 0.07);
  }
  * { box-sizing: border-box; }
  html, body { max-width: 100%; overflow-x: hidden; }
  body { font-family: var(--font); background: var(--bg);
         color: var(--ink); margin: 0; padding: 1rem clamp(12px, 2vw, 24px);
         font-size: 14px; }
  /* P1.5 bounded layout (owner directive, 20 Dec): native Strata's
     .monitor/.about container — fluid up to 1920 CSS px and centred.
     Beyond the maximum the extra viewport space becomes outer margin,
     never stretched portlets. */
  main { max-width: min(100%, 1920px); margin: 0 auto; }
  a { color: var(--blue); }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .num { text-align: right; font-variant-numeric: tabular-nums; }

  /* Logo, page title, status bubble, Fleet rates and the Gateway Settings
     button wrap together on the left. Only the authentication action is
     pushed to the right. */
  .topbar { display: flex; flex-wrap: wrap; gap: 0.5rem 0.8rem;
            align-items: center; overflow-wrap: anywhere;
            border-bottom: 1px solid var(--line); padding-bottom: 0.7rem; }
  .brand { display: flex; align-items: center; gap: 0.45em; min-width: 0;
           max-width: 100%; font-size: 1.375rem; font-weight: 700; }
  .brand h1 { margin: 0; font: inherit; line-height: 1.25; min-width: 0; }
  .brand svg { display: block; flex: none; width: auto; aspect-ratio: 336 / 126;
               height: 0.73em; height: 1cap; }
  .topbar-actions { display: flex; align-items: center; gap: 0.4rem;
                    margin-left: auto; }

  /* Compact rounded status bubbles: a colored dot plus readable text,
     content-sized, thin border, subtle tint. The dot never carries meaning
     alone — every state also has text (accessibility). */
  .bubble { display: inline-flex; align-items: center; gap: 0.45rem;
            padding: 0.25rem 0.65rem; border-radius: 6px; min-width: 0;
            max-width: 100%; white-space: normal; overflow-wrap: anywhere;
            border: 1px solid transparent; font-size: 0.85rem;
            font-variant-numeric: tabular-nums; }
  .bubble-config.valid::before, .bubble-config.reloading::before,
  .bubble-config.invalid::before, .bubble-config.restart::before,
  .bubble-public::before, .bubble-streams.active::before,
  .bubble-alert::before { content: ""; flex: none; width: 8px; height: 8px;
                          border-radius: 50%; }
  .bubble-config.valid { background: #12291a; border-color: #2e7d32; }
  .bubble-config.valid::before { background: var(--mint); }
  .bubble-config.invalid { background: #2d1517; border-color: #c62828; }
  .bubble-config.invalid::before { background: var(--red); }
  .bubble-config.reloading, .bubble-config.restart { background: #2d2a12;
                                                    border-color: #f9a825; }
  .bubble-config.reloading::before, .bubble-config.restart::before {
    background: var(--amber); }
  .bubble-public { background: #10231d; border-color: var(--mint-dark);
                   color: var(--mint); }
  .bubble-public::before { background: var(--mint); }
  .bubble-alert { background: #2d1517; border-color: #c62828; }
  .bubble-alert::before { background: var(--red); }

  /* Status row below the header divider: two content-sized bubbles —
     the timestamp/uptime bubble and the active-gateway-streams bubble.
     Neutral until streams are active, then the configuration-valid colour
     scheme with a green indicator. Tabular numbers keep updates still. */
  .statusrow { display: flex; flex-wrap: wrap; gap: 0.5rem;
               align-items: center; margin: 0.5rem 0 0.9rem; }
  .bubble-meta { background: var(--surface); border-color: var(--line);
                 color: var(--muted); }
  .bubble-streams { background: var(--surface); border-color: var(--line);
                    color: var(--muted); }
  .bubble-streams.active { background: #12291a; border-color: #2e7d32;
                          color: var(--mint); }
  .bubble-streams.active::before { background: var(--mint); }

  /* Configuration diagnostics expand below the header (never truncate the
     bubble; long messages wrap safely). */
  .cfg-details { margin: 0.5rem 0 0; padding: 0.5rem 0.8rem;
                 border: 1px solid var(--line); border-radius: 6px;
                 background: var(--surface); color: var(--muted);
                 font-size: 0.85rem; white-space: pre-wrap;
                 overflow-wrap: anywhere; }

  /* Gateway Settings dialog (owner directive, 23 December 2026): the
     "Allow public monitoring" group keeps its toggle row inside the modal;
     the Color theme segmented control replaces the old header dropdown. */
  .settings-group { margin-top: 0.2rem; }
  .settings-group-label { display: block; font-weight: 700; font-size: 0.9rem;
                          margin-bottom: 0.45rem; }
  .toggle-row { display: flex; align-items: center; gap: 0.5rem;
                font-weight: 600; cursor: pointer; }
  .toggle-desc { margin-top: 0.4rem; }

  /* cards — native Strata proportions: roomy padding, 10px radius, dark
     theme preserved. */
  .card { background: var(--surface); border: 1px solid var(--line);
          border-radius: 10px; padding: 0.8rem 1rem; min-width: 0; }
  .card-title { font-weight: 700; font-size: 0.95rem; margin-bottom: 0.5rem; }

  /* L02 worker cards — responsive auto-fit (owner directive): the column
     count follows the available width; each card keeps its own maximum so a
     single worker never stretches across the bounded container. */
  .cards { display: grid;
           grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
           gap: 0.8rem; }
  .worker-card { position: relative; cursor: default; max-width: 760px; }
  .worker-card.selected { border-color: var(--mint);
                          box-shadow: 0 0 0 1px var(--mint); }
  .wc-selected { position: absolute; top: 0.5rem; right: 0.7rem; color: var(--mint);
                 font-size: 0.72rem; font-weight: 700; }
  .wc-top { display: flex; align-items: center; gap: 0.5rem; margin-bottom: 0.3rem; }
  .wc-name { font-weight: 700; }
  .wc-model { color: var(--muted); font-size: 0.82rem; margin-bottom: 0.5rem;
              word-break: break-all; }
  .wc-rate-row { display: flex; align-items: center; justify-content: space-between;
                 gap: 0.6rem; margin-bottom: 0.5rem; }
  .wc-rate { font-size: 1.35rem; font-weight: 700; color: var(--ink); }
  .wc-rate.none { color: var(--muted); font-size: 1rem; }
  .wc-meta { color: var(--muted); font-size: 0.8rem; }
  /* Loading skeletons (owner directive, 26 December 2026): placeholder
     blocks cover the fleet and detail zones while the first payload is in
     flight; the first fully successful tick replaces them atomically with
     real content. The bars borrow the theme's own surface tokens, so both
     palettes render correctly without extra rules; the sweep highlight is
     purely decorative (the cards are aria-hidden) and stops under
     prefers-reduced-motion, leaving a static highlight — never motion-only.
     Each zone announces itself once through its sr-only status text. */
  .sr-only { position: absolute; width: 1px; height: 1px; padding: 0;
             margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0);
             white-space: nowrap; border: 0; }
  .sk-card { display: block; }
  .sk-bar { position: relative; overflow: hidden; height: 0.8rem;
            border-radius: 4px; background: var(--surface-2);
            margin-bottom: 0.55rem; }
  .sk-bar:last-child { margin-bottom: 0; }
  .sk-bar.sk-title { height: 1rem; width: 42%; }
  .sk-bar.sk-wide { width: 72%; }
  .sk-bar.sk-rate { height: 1.3rem; width: 30%; }
  .sk-bar.sk-meta { width: 55%; }
  .sk-bar.sk-short { width: 35%; }
  .sk-bar::after { content: ""; position: absolute; inset: 0;
    background: linear-gradient(90deg, transparent, var(--sk-glint),
                transparent);
    transform: translateX(-100%);
    animation: sk-sweep 1.5s ease-in-out infinite; }
  @keyframes sk-sweep { to { transform: translateX(100%); } }
  @media (prefers-reduced-motion: reduce) {
    .sk-bar::after { animation: none; transform: none; opacity: 0.5; }
  }
  /* Security review (24 December 2026): an unreachable worker shows the
     exact uppercase OFFLINE label in red over its card — the server-side
     health state is the source of truth. A small circular red status dot
     sits before the label, matching the status bubbles' indicator style
     (empty-content ::before circle in a palette colour); the dot is
     decorative, so the accessible name stays the exact label text.
     var(--red) keeps WCAG AA contrast in both the dark and light palettes. */
  .wc-offline { color: var(--red); font-weight: 700; }
  .wc-offline::before { content: ""; display: inline-block; width: 7px;
                        height: 7px; border-radius: 50%; background: var(--red);
                        margin-right: 0.35rem; vertical-align: middle; }
  /* Header action controls (P1.5 layout): the Fleet rates button matches
     the Monitor/About/Settings/Overview tab styling; Sign out and Sign in
     are button-styled controls with subtle red / blue outlines and hover
     tints — never bright or destructive-looking. Same height as .tab.
     Sign out is a POST form (security review, 24 December 2026): the form
     is layout-invisible and the button carries the styling. */
  .signout-form { display: inline; margin: 0; }
  a.btn, button.btn { display: inline-flex; align-items: center; height: 1.9rem;
          padding: 0 0.9rem; border-radius: 6px; border: 1px solid var(--line);
          background: var(--surface-2); color: var(--ink); font-size: 0.85rem;
          font-family: inherit; text-decoration: none; cursor: pointer;
          appearance: none; }
  a.btn:hover, button.btn:hover { border-color: var(--muted); }
  .btn-signout { border-color: #8a3b45; color: #ff9aa6; }
  .btn-signout:hover { background: #2d1517; border-color: var(--red); }
  .btn-signin { border-color: #2b5c8f; color: #9cd0ff; }
  .btn-signin:hover { background: #12233a; border-color: var(--blue); }
  /* Color theme segmented control (owner directive, 23 December 2026):
     replaces the header dropdown — [System][Light][Dark] inside the
     Gateway Settings dialog. Exactly one segment is pressed at a time
     (aria-pressed mirrors the saved preference); the active segment
     carries the selected scheme. */
  .theme-segmented { display: inline-flex; border: 1px solid var(--line);
                     border-radius: 6px; overflow: hidden;
                     background: var(--surface-2); }
  .seg { height: 1.9rem; padding: 0 0.9rem; border: none; border-radius: 0;
         background: transparent; color: var(--ink); font-family: inherit;
         font-size: 0.85rem; cursor: pointer; }
  .seg + .seg { border-left: 1px solid var(--line); }
  .seg:hover { color: var(--blue); }
  .seg.active { background: #12291a; color: var(--mint); }
  .seg:focus-visible { outline: 2px solid var(--blue); outline-offset: -2px; }

  /* Fleet rates modal (P1.5 layout): a native dialog centred over a dimmed
     backdrop; the card is the only clickable surface, so a click outside it
     (the backdrop) closes the dialog. Internal scrolling, responsive width,
     bounded height; the page behind does not scroll while it is open. */
  dialog.rates-modal { padding: 0; border: none; background: transparent;
                       color: var(--ink); }
  dialog.rates-modal:not([open]) { display: none; }
  dialog.rates-modal[open] { position: fixed; inset: 0; margin: auto;
                             height: fit-content; width: min(92vw, 760px);
                             max-width: min(92vw, 760px); max-height: 85vh; }
  dialog.rates-modal::backdrop { background: rgba(8, 10, 14, 0.66); }
  .modal-card { display: flex; flex-direction: column; min-width: 0;
                background: var(--surface); border: 1px solid var(--line);
                border-radius: 10px; box-shadow: 0 12px 40px rgba(0, 0, 0, 0.45);
                max-height: 85vh; }
  .modal-head { display: flex; align-items: center; justify-content: space-between;
                gap: 0.6rem; padding: 0.7rem 1rem;
                border-bottom: 1px solid var(--line); }
  .modal-title { font-weight: 700; font-size: 0.95rem; }
  .modal-close { width: 1.8rem; height: 1.8rem; display: inline-flex;
                 align-items: center; justify-content: center; padding: 0;
                 background: var(--surface-2); border: 1px solid var(--line);
                 border-radius: 6px; color: var(--muted); cursor: pointer;
                 font-size: 1.05rem; line-height: 1; }
  .modal-close:hover { border-color: var(--muted); color: var(--ink); }
  .modal-scroll { overflow: auto; }
  /* Gateway Settings dialog body: stacked groups with breathing room; the
     fleet rates table keeps its own fixed-layout rules below. */
  .modal-body { padding: 0.9rem 1rem; display: flex; flex-direction: column;
                gap: 1.1rem; }
  .modal-scroll table { table-layout: fixed; min-width: 660px; }
  .modal-scroll :is(th,td) { overflow-wrap: anywhere; }
  .modal-scroll th:first-child { width: 24%; }
  .modal-scroll :is(th,td):is(:nth-child(3),:nth-child(4)) {
    text-align: right; font-variant-numeric: tabular-nums;
  }
  body.modal-open { overflow: hidden; }
  details summary { cursor: pointer; color: var(--blue); font-size: 0.85rem;
                    padding: 0.3rem 0; }

  /* tables */
  table { border-collapse: collapse; width: 100%; }
  th, td { text-align: left; padding: 0.3rem 0.6rem; border-bottom: 1px solid var(--line);
           font-size: 0.85rem; }
  th { color: var(--muted); font-weight: 600; }
  .table-wrap { overflow-x: auto; }

  /* L03 detail head + tabs */
  .detail-head { display: flex; flex-wrap: wrap; gap: 0.6rem 1rem;
                 align-items: center; justify-content: space-between;
                 background: var(--surface); border: 1px solid var(--line);
                 border-radius: 10px; padding: 0.7rem 1rem; margin: 1rem 0 0.5rem; }
  .detail-who { font-size: 0.95rem; }
  .detail-tabs { display: flex; gap: 0.4rem; flex-wrap: wrap; }
  .tab { padding: 0.35rem 0.9rem; background: var(--surface-2); color: var(--ink);
         border: 1px solid var(--line); border-radius: 6px; cursor: pointer;
         font-family: inherit; font-size: 0.85rem; }
  .tab:hover { border-color: var(--muted); }
  .tab.active { border-color: var(--mint); color: var(--mint); }
  .tab:focus-visible, button:focus-visible, input:focus-visible,
  select:focus-visible, a.btn:focus-visible,
  summary:focus-visible { outline: 2px solid var(--blue); outline-offset: 1px; }
  .retain-line { display: flex; align-items: center; gap: 0.4rem; margin: 0.3rem 0 0.8rem;
                 color: var(--muted); font-size: 0.85rem; }
  button { padding: 0.2rem 0.7rem; background: var(--surface-2); color: var(--ink);
           border: 1px solid var(--line); border-radius: 6px; cursor: pointer;
           font-family: inherit; font-size: 0.82rem; }
  button:hover { border-color: var(--muted); }

  /* L04/M02 model state */
  .state-card { margin-bottom: 0.9rem; }
  .state-badges { display: flex; flex-wrap: wrap; gap: 0.4rem; margin-bottom: 0.6rem; }
  .st-badge { display: inline-flex; align-items: center; gap: 6px; padding: 2px 10px;
              border-radius: 999px; font-size: 0.78rem; opacity: 0.38;
              border: 1px solid var(--line); }
  .st-badge.on { opacity: 1; }
  .st-badge .dot { width: 7px; height: 7px; border-radius: 50%;
                   background: currentColor; display: inline-block; }
  .st-badge--neutral { color: var(--muted); }
  .st-badge--info { color: var(--blue); }
  .st-badge--mint { color: var(--mint); }
  .st-badge--warn { color: var(--amber); }
  .st-badge--danger { color: var(--red); }
  .state-row { display: flex; flex-wrap: wrap; gap: 0.4rem 1rem; align-items: baseline; }
  .state-label { font-weight: 700; }
  .state-detail { color: var(--muted); font-size: 0.85rem; }
  .queue-count { margin-left: auto; text-align: right; font-size: 0.85rem;
                 color: var(--muted); }
  .st-progress { height: 8px; border-radius: 999px; background: var(--surface-2);
                border: 1px solid var(--line-soft); overflow: hidden; margin-top: 0.5rem; }
  .st-progress__bar { height: 100%; border-radius: inherit; background: var(--mint);
                      transition: width 400ms ease; }
  .st-progress[data-tone="info"] .st-progress__bar { background: var(--blue); }
  .st-progress[data-tone="warn"] .st-progress__bar { background: var(--amber); }
  .st-progress[data-tone="danger"] .st-progress__bar { background: var(--red); }
  .st-progress.indeterminate .st-progress__bar { width: 35%;
      animation: indet 1.4s ease-in-out infinite; background: var(--muted); }
  @keyframes indet { 0% { margin-left: -35%; } 100% { margin-left: 100%; } }

  /* L05/M03 metric cards — native Strata's .metrics grid (owner directive):
     auto-fit with a 280px mobile-safe floor, so the column count is chosen by
     the available width (six columns at the 1920px bound), incomplete rows
     align with the preceding ones, and no portlet stretches past its track.
     Prominent tabular values, units adjacent to their values and hidden when
     the value is missing; one en dash for every missing metric. */
  .metrics { display: grid;
             grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr));
             gap: 0.8rem; margin-bottom: 0.9rem; }
  .metric-card { display: flex; flex-direction: column; gap: 0.35rem;
                  min-width: 0; }
  /* Decode and Prefill each need a normal metric-card track; the combined
     Speed portlet therefore occupies two tracks on the desktop grid. */
  .metric-card[data-metric="speed"] { grid-column: span 2; }
  .metric-label { display: flex; align-items: center; gap: 8px;
                  color: var(--muted); font-size: 0.8rem; font-weight: 500;
                  min-width: 0; }
  .st-icon { width: 16px; height: 16px; flex: none; color: inherit; }
  .metric-value { font-size: 1.45rem; font-weight: 800; color: var(--ink);
                  font-variant-numeric: tabular-nums; line-height: 1.15;
                  letter-spacing: -0.01em; white-space: nowrap; overflow: hidden;
                  text-overflow: ellipsis; }
  .metric-value small { font-size: 0.8rem; font-weight: 500; color: var(--muted);
                        margin-left: 4px; }
  .metric-value .none { color: var(--muted); }
  .metric-sub { color: var(--muted); font-size: 0.76rem; min-height: 1em;
                font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  /* Model portlet: the name stays on one line (tooltip carries the full
     name); native-style facts grid, labels left and values right. */
  .model-name { font-family: var(--font-mono); font-size: 0.95rem;
                font-weight: 700; }
  .model-facts { display: grid; gap: 3px; margin-top: 0.35rem;
                 font-size: 0.76rem; }
  .mf-row { display: flex; justify-content: space-between; gap: 0.8rem; }
  .mf-k { color: var(--muted); }
  .mf-v { text-align: right; font-variant-numeric: tabular-nums; }
  .model-nofacts { color: var(--muted); font-size: 0.76rem; margin-top: 0.35rem; }
  .spark-wrap { margin-top: 0.3rem; }
  .spark { display: block; width: 100%; height: 32px; }
  .spark--mint { color: var(--mint); }
  .spark--blue { color: var(--blue); }
  .spark--amber { color: var(--amber); }
  .spark--danger { color: var(--red); }
  /* Speed portlet: Decode and Prefill stay in one card, but each has its own
     column, value, range and sparkline (native Strata layout). */
  .speed-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
               gap: 0; }
  .speed-col { display: flex; flex-direction: column; gap: 4px; min-width: 0;
               padding-right: 12px; }
  .speed-col + .speed-col { border-left: 1px solid var(--line);
                            padding-left: 16px; padding-right: 0; }
  .speed-col .metric-value { font-size: clamp(20px, 2.2vw, 1.75rem); }
  .speed-col .metric-sub { min-height: 1em; }
  .speed-label { color: var(--ink); font-size: 0.78rem; font-weight: 650; }
  .speed-spark { margin-top: 8px; }
  .speed-spark .spark { height: 58px; }
  .speed-range { color: var(--muted); font-size: 0.7rem; margin-top: -2px;
                 min-height: 1em; }

  /* L06 context gauge + requests */
  .ctx-row { display: grid; grid-template-columns: minmax(230px, 28%) minmax(0, 1fr);
             gap: 0.8rem; margin-bottom: 0.9rem; align-items: start; }
  .ctx-card { text-align: center; }
  .ctx-gauge { position: relative; width: 150px; margin: 0.3rem auto; }
  .ctx-gauge svg { width: 100%; height: auto; display: block; }
  .ctx-label { position: absolute; inset: 0; display: flex; flex-direction: column;
               align-items: center; justify-content: center; pointer-events: none; }
  .ctx-pct { font-size: 1.3rem; font-weight: 700; }
  .ctx-pct.warn { color: var(--amber); }
  .ctx-pct.danger { color: var(--red); }
  .ctx-sub { color: var(--muted); font-size: 0.75rem; }
  .ctx-legend { display: flex; flex-wrap: wrap; gap: 0.4rem 0.8rem; justify-content: center;
                margin-top: 0.5rem; font-size: 0.75rem; color: var(--muted); }
  .ctx-legend .sw { display: inline-block; width: 10px; height: 10px;
                    border-radius: 2px; margin-right: 4px; vertical-align: -1px; }
  .sw--cache { background: var(--ctx-cache); }
  .sw--reading { background: var(--ctx-reading); }
  .sw--answer { background: var(--ctx-answer); }
  .sw--charcoal { background: var(--charcoal); }
  /* The gauge arcs read the SAME variables as the legend swatches, from a
     stylesheet rule: custom-property substitution inside an SVG stroke
     presentation attribute is still unspecified — W3C SVG issue #1031,
     open since November 2025 — and Chromium implements it only partially,
     so such an attribute can silently render black. Each circle keeps a
     literal dark-theme hex in its stroke attribute purely as the no-CSS
     fallback; these rules override it and re-theme per theme exactly like
     the swatches above. */
  .ctx-gauge circle[data-seg="cached"] { stroke: var(--ctx-cache); }
  .ctx-gauge circle[data-seg="read"] { stroke: var(--ctx-reading); }
  .ctx-gauge circle[data-seg="answer"] { stroke: var(--ctx-answer); }
  .ctx-gauge circle[data-seg="free"] { stroke: var(--charcoal); }
  .ctx-legend .is-now { color: var(--ink); font-weight: 700; }
  .ctx-overflow { color: var(--red); font-size: 0.78rem; margin-top: 0.4rem; }
  .ctx-bars { margin-top: 0.7rem; text-align: left; }
  .ctx-bar { margin-bottom: 0.5rem; }
  .ctx-bar .bar-label { display: flex; justify-content: space-between;
                        font-size: 0.75rem; color: var(--muted); margin-bottom: 2px; }
  .bar-track { height: 7px; border-radius: 999px; background: var(--surface-2);
               border: 1px solid var(--line-soft); overflow: hidden; }
  .bar-fill { height: 100%; border-radius: inherit; background: var(--mint); }
  .bar-fill[data-tone="danger"] { background: var(--red); }
  .bar-fill[data-tone="warn"] { background: var(--amber); }

  .req-card { min-width: 0; padding-top: 0.5rem; }
  .req-head { display: grid; grid-template-columns: minmax(0, 1fr) auto;
              align-items: center; gap: 0.8rem; min-height: 2rem; }
  .req-head .card-title { display: flex; align-items: center; gap: 8px;
                          margin-bottom: 0; align-self: center; }
  .req-head .diag-actions { margin-top: 0; align-items: center;
                            align-self: center; justify-self: end; }
  .req-scroll { max-height: 23rem; overflow-y: auto; overflow-x: auto;
                 border: 1px solid var(--line-soft); border-radius: 6px; }
  .req-table { min-width: 980px; }
  .req-table thead th { position: sticky; top: 0; background: var(--surface);
                         z-index: 1; }
  .req-table th, .req-table td { white-space: nowrap; }
  .req-table .caller { color: var(--muted); }
  .req-foot { display: flex; justify-content: space-between; align-items: center;
              gap: 0.6rem; margin-top: 0.5rem; }
  .empty { padding: 0.8rem 0.2rem; }
  /* P1.5 status parity (owner directive): native Strata's rounded status
     badges (components.css .st-badge) — Done and Max tokens neutral, Stopped,
     Closed and Timeout warning, Error error, each with the small coloured
     dot. Tints and text tones are the native dark-theme tokens verbatim. */
  .req-status { display: inline-flex; align-items: center; gap: 6px;
                height: 24px; padding: 0 10px; border-radius: 999px;
                font-size: 0.72rem; font-weight: 700; white-space: nowrap;
                background: var(--surface-2); color: var(--muted);
                border: 1px solid var(--line); }
  .req-status::before { content: ""; width: 6px; height: 6px;
                        border-radius: 50%; background: currentColor; }
  .req-status--warn { background: rgba(245, 181, 61, 0.12); color: #f8c96a;
                      border-color: transparent; }
  .req-status--danger { background: rgba(255, 90, 110, 0.12); color: #ff8a98;
                        border-color: transparent; }
  /* Timestamps and AM/PM stay on one line; headings stay on one line too. */
  .req-table th { white-space: nowrap; }
  .req-table td:first-child { white-space: nowrap; }

  /* L07 summaries */
  .summary-row { display: grid; grid-template-columns: 1fr 1fr; gap: 0.8rem;
                 margin-bottom: 0.9rem; }
  .summary-card dl { margin: 0; display: grid; grid-template-columns: auto 1fr;
                     gap: 0.25rem 0.8rem; font-size: 0.83rem; }
  .summary-card dt { color: var(--muted); }
  .summary-card dd { margin: 0; font-variant-numeric: tabular-nums; }
  details.diag { margin-bottom: 0.5rem; }
  details.diag .inner { padding: 0.5rem 0.2rem; }
  .diag-actions { display: flex; flex-wrap: wrap; gap: 0.7rem;
                  margin-top: 0.8rem; }
  .diag-button { display: inline-flex; align-items: center; gap: 0.45rem;
                 padding: 0.35rem 0.6rem; border: 1px solid var(--line);
                 border-radius: 6px; background: var(--surface-2);
                 color: var(--blue); font: inherit; font-size: 0.8rem;
                 cursor: pointer; min-height: 2rem; box-sizing: border-box; }
  .diag-button:hover { border-color: var(--blue); }
  .diag-button:focus-visible { outline: 2px solid var(--blue);
                               outline-offset: 2px; }
  dialog.diag-modal[open] { width: min(92vw, 760px); max-width: min(92vw, 760px); }
  .diag-modal .modal-card { overflow: hidden; }
  .diag-modal .modal-body { padding: 0.8rem 1rem; min-height: 0;
                            max-height: calc(85vh - 4.5rem); overflow: auto; }
  .diag-modal .table-wrap { min-height: 0; overflow: auto; }

  /* M07 settings */
  .settings-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0.8rem; }
  .settings-group { min-width: 0; }
  .settings-note { font-size: 0.78rem; margin-bottom: 0.6rem; }
  .field-row { display: grid; grid-template-columns: minmax(9rem, 1fr) minmax(6rem, 1fr) auto;
               gap: 0.4rem 0.6rem; align-items: center; margin-bottom: 0.5rem; }
  .field-row label { font-size: 0.82rem; }
  .field-row .help { grid-column: 1 / -1; color: var(--muted); font-size: 0.72rem;
                     margin-top: -0.2rem; }
  .field-row input, .field-row select { width: 100%; padding: 0.3rem 0.5rem;
      background: var(--surface-2); color: var(--ink); border: 1px solid var(--line);
      border-radius: 5px; font-family: inherit; font-size: 0.82rem; }
  .field-row input[readonly] { color: var(--muted); }
  .inherit-tag { color: var(--muted); font-size: 0.72rem; }
  .settings-foot { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.7rem;
                   align-items: center; }
  .confirm-panel { border: 1px solid var(--amber); border-radius: 8px;
                   padding: 0.6rem 0.8rem; margin-top: 0.6rem; font-size: 0.82rem; }
  .confirm-panel table { margin: 0.4rem 0; }
  /* Confirmation dialog shown before any settings write: a native modal
     kept INSIDE the settings pane (the delegated #detail listeners and the
     cache.root lookups keep working). It reuses the dialog.rates-modal
     frame, so the focus trap, Escape/backdrop close, theme tokens,
     responsive width and reduced-motion rules come from the header modals;
     only the content width and the body typography differ. */
  dialog.settings-write[open] { width: min(92vw, 560px);
                                max-width: min(92vw, 560px); }
  .settings-write .modal-scroll { padding: 0.85rem 1rem; }
  .settings-write .confirm-note { color: var(--muted); font-size: 0.76rem;
                                  margin-bottom: 0.4rem; }
  .settings-write .confirm-changes { margin: 0.3rem 0 0.5rem;
                                     padding-left: 1.1rem; }
  .settings-write .confirm-changes li { margin-bottom: 0.15rem; }
  .field-row input:disabled, .field-row select:disabled { color: var(--muted);
                              opacity: 0.85; background: var(--surface); }
  .msg { font-size: 0.8rem; margin-top: 0.5rem; }
  .msg.ok { color: var(--mint); }
  .msg.err { color: var(--red); }

  /* Light-theme overrides for the fixed dark tints (bubbles, sign-in/out,
     request-status tints, modal backdrop and shadow). The dark values above
     stay verbatim as the default theme. */
  [data-theme="light"] .bubble-config.valid { background: #e3f4e9;
                                             border-color: #2e7d32; }
  [data-theme="light"] .bubble-config.invalid { background: #fbeaec;
                                               border-color: #c62828; }
  [data-theme="light"] .bubble-config.reloading,
  [data-theme="light"] .bubble-config.restart { background: #fdf3dd;
                                               border-color: #b97e00; }
  [data-theme="light"] .bubble-public { background: #e0f2ec;
                                       border-color: #0c7a55; }
  [data-theme="light"] .bubble-alert { background: #fbeaec;
                                      border-color: #c62828; }
  [data-theme="light"] .bubble-streams.active { background: #e3f4e9;
                                               border-color: #2e7d32; }
  [data-theme="light"] .btn-signout { border-color: #c98a92; color: #a33240; }
  [data-theme="light"] .btn-signout:hover { background: #fbeaec;
                                           border-color: #c2263a; }
  [data-theme="light"] .btn-signin { border-color: #8fb3dd; color: #155fc0; }
  [data-theme="light"] .btn-signin:hover { background: #e3eefb;
                                          border-color: #155fc0; }
  [data-theme="light"] .req-status--warn { background: rgba(138, 93, 0, 0.12);
                                          color: #7a5200; }
  [data-theme="light"] .req-status--danger { background: rgba(194, 38, 58, 0.10);
                                            color: #a01e30; }
  [data-theme="light"] dialog.rates-modal::backdrop { background: rgba(40, 44, 52, 0.45); }
  [data-theme="light"] .modal-card { box-shadow: 0 12px 40px rgba(30, 34, 42, 0.25); }
  [data-theme="light"] .seg.active { background: #e3f4e9; color: #1b7a43; }

  /* L08 responsive reflow (reading order preserved by DOM order). The metric
     and worker grids are auto-fit (owner directive): the column count follows
     the width, so 50% browser zoom or a 390px phone reflows without forcing
     a fixed column count or shrinking typography. Only the proportional
     splits — context gauge beside the request table, the two summary cards
     and the settings groups — need an explicit narrow-screen collapse. */
  @media (max-width: 800px) {
    .ctx-row { grid-template-columns: minmax(0, 1fr); }
    .summary-row { grid-template-columns: minmax(0, 1fr); }
    .settings-grid { grid-template-columns: minmax(0, 1fr); }
    .metric-card[data-metric="speed"] { grid-column: span 1; }
  }
  @media (max-width: 560px) {
    .detail-head { flex-direction: column; align-items: stretch; }
  }
</style>
</head>
<body>
<main>
  <header class="topbar">
    <div class="brand">
      <span aria-hidden="true">""" + _HEADER_LOGO + """</span>
      <h1>{{PAGE_TITLE}}</h1>
    </div>
    {{STATUS_BUBBLE}}
    <button type="button" id="fleet-rates-btn" class="tab">Fleet rates</button>
    <button type="button" id="gateway-settings-btn" class="tab"
            aria-haspopup="dialog">Gateway Settings</button>
    <span class="topbar-actions">
      {{SESSION}}
    </span>
  </header>
  <div id="cfg-details" class="cfg-details" hidden></div>
  <div class="statusrow" id="statusrow">
    <span id="meta" class="bubble bubble-meta"></span>
    <span id="streams" class="bubble bubble-streams"></span>
  </div>
  <section id="fleet" aria-label="Fleet overview">
    <div id="servers"></div>
  </section>
  <section id="detail-section" aria-label="Selected worker">
    <div id="detail"></div>
  </section>
  <dialog id="rates-modal" class="rates-modal" aria-labelledby="rates-modal-title">
    <div class="modal-card">
      <div class="modal-head">
        <span class="modal-title" id="rates-modal-title">Fleet rates</span>
        <button type="button" id="rates-close" class="modal-close"
                aria-label="Close fleet rates">&#215;</button>
      </div>
      <div class="modal-scroll table-wrap">
        <table>
          <thead><tr><th>Worker</th><th>Phase</th><th>Decode</th>
            <th>Prefill</th><th>Sample</th></tr></thead>
          <tbody id="rates-body"></tbody>
        </table>
      </div>
    </div>
  </dialog>
  <dialog id="settings-modal" class="rates-modal"
          aria-labelledby="settings-modal-title">
    <div class="modal-card">
      <div class="modal-head">
        <span class="modal-title" id="settings-modal-title">Gateway Settings</span>
        <button type="button" id="settings-close" class="modal-close"
                aria-label="Close gateway settings">&#215;</button>
      </div>
      <div class="modal-scroll modal-body">
        <div class="settings-group">
          <span class="settings-group-label" id="theme-group-label">Color theme</span>
          <div id="theme-segmented" class="theme-segmented" role="radiogroup"
               aria-labelledby="theme-group-label">
            <button type="button" class="seg" data-theme-pref="system"
                    aria-pressed="false">System</button>
            <button type="button" class="seg" data-theme-pref="light"
                    aria-pressed="false">Light</button>
            <button type="button" class="seg" data-theme-pref="dark"
                    aria-pressed="false">Dark</button>
          </div>
        </div>
{{GATEWAY_SETTINGS_SECTION}}
      </div>
    </div>
  </dialog>
</main>
<script>
(function () {
  "use strict";
  // P1.7 follow-up (21 December 2026): the server-rendered mode flag. True
  // for anonymous visitors — the SAME Monitor components render from the
  // sanitized /public/overview snapshot instead of the admin endpoints,
  // and the page never redirects (a 401 means the owner disabled public
  // monitoring). False for the authenticated dashboard.
  var PUBLIC_MODE = {{PUBLIC_MODE}};
  // ---- escaping ---------------------------------------------------------
  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  // P1.16: attribute-context escaping for data-server values. A server name
  // may contain quotes, ampersands or angle brackets; escaping here keeps the
  // rendered markup valid for any name (regression-tested).
  function attr(value) {
    return esc(value).replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // ---- formatting -------------------------------------------------------
  // P1.5 follow-up: every missing metric value renders as a single en dash
  // (U+2013), matching native Strata; a valid zero keeps its value and its
  // unit. Units are hidden whenever their value is missing. fnum is the
  // native formatter: locale thousands grouping at the requested precision.
  var DASH = "\u2013";

  // Security review (24 December 2026): the exact uppercase label for an
  // unreachable worker. The small circular red status dot before it is a
  // decorative CSS ::before (never in the accessibility tree), so the
  // accessible name is this text; the card also carries an explicit
  // aria-label naming the status.
  var OFFLINE_LABEL = "OFFLINE";

  function num(value, digits) {
    return (value === null || value === undefined)
      ? "N/A" : Number(value).toFixed(digits);
  }

  function fnum(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) { return DASH; }
    var d = digits === undefined ? 0 : digits;
    return Number(value).toLocaleString(undefined,
      { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function fmt(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) { return null; }
    return Number(value).toFixed(digits === undefined ? 0 : digits);
  }

  function kfmt(n) {
    if (n === null || n === undefined || !isFinite(n)) { return DASH; }
    if (n >= 1000) { return fnum(n / 1000, n >= 10000 ? 0 : 1) + "k"; }
    return fnum(n, 0);
  }

  // Native Strata's ctxfmt: an exact 1024 multiple renders as "256K".
  function ctxfmt(n) {
    if (n === null || n === undefined || !isFinite(n) || !n) { return kfmt(n); }
    return n % 1024 === 0 ? fnum(n / 1024) + "K" : kfmt(n);
  }

  function gb(bytes, digits) {
    if (bytes === null || bytes === undefined || !isFinite(bytes)) { return null; }
    return (bytes / 1073741824).toFixed(digits === undefined ? 1 : digits);
  }

  // The same binary-GB basis (1024^3, as Windows shows it) as a number, so
  // callers format it with fnum and keep the raw byte measurement for
  // ratios and sparkline maxima (P1.5 review: VRAM and RAM displayed raw
  // bytes with a GB suffix — 22,655,533,056.0 GB instead of 21.1 GB).
  function gbNum(bytes) {
    if (bytes === null || bytes === undefined || !isFinite(bytes)) { return null; }
    return bytes / 1073741824;
  }

  // ---- silent-update primitives (P1.5 follow-up) -------------------------
  // Routine polling never rebuilds a mounted section. It patches text,
  // classes, attributes and chart paths in place through these guarded
  // setters, so DOM identity, input focus, caret position, text selection,
  // scroll offsets, expanded sections and unsaved drafts all survive
  // untouched. Listeners are attached once to stable containers (wireEvents)
  // and never re-registered.
  function $(id) { return document.getElementById(id); }

  function setText(el, text) {
    if (el && el.textContent !== text) { el.textContent = text; }
  }

  function setHTML(el, html) {
    if (el && el.innerHTML !== html) { el.innerHTML = html; }
  }

  function setAttr(el, name, value) {
    if (!el) { return; }
    if (value === null || value === undefined) {
      if (el.removeAttribute && el.hasAttribute(name)) { el.removeAttribute(name); }
      return;
    }
    if (el.getAttribute(name) !== value) { el.setAttribute(name, value); }
  }

  // SVG elements expose a getter-only className in real browsers, so the
  // class always changes through the attribute — which reflects className
  // in both element namespaces (P1.5 review: direct assignment threw).
  function setCls(el, cls) {
    if (!el) { return; }
    if (el.getAttribute) {
      if (el.getAttribute("class") !== cls) { el.setAttribute("class", cls); }
      return;
    }
    if (el.className !== cls) { el.className = cls; }
  }

  function setHidden(el, hidden) {
    if (el && !!el.hidden !== !!hidden) { el.hidden = !!hidden; }
  }

  function setWidth(el, pct) {
    if (!el || !el.style) { return; }
    var w = pct === null || pct === undefined
      ? "0%" : Math.max(0, Math.min(100, pct)).toFixed(1) + "%";
    if (el.style.width !== w) { el.style.width = w; }
  }

  // P1.5 review: per-component failure isolation. Every independent
  // component update runs under this guard: one failure is recorded, marked
  // on its own card (tooltip + data attribute) and logged once per distinct
  // error. It never interrupts sibling components, never replaces the last
  // valid value, and never masquerades as a failed poll. The next successful
  // update clears the marker automatically.
  var componentFail = Object.create(null);   // component -> current error
  var componentLogged = Object.create(null); // component -> logged message

  function guard(name, marker, fn) {
    try {
      fn();
      if (componentFail[name] !== undefined) {
        delete componentFail[name];
        if (marker) {
          setAttr(marker, "data-render-failed", null);
          setAttr(marker, "title", null);
        }
      }
    } catch (err) {
      var msg = (err && err.message) || String(err);
      componentFail[name] = msg;
      if (componentLogged[name] !== msg) {
        componentLogged[name] = msg;
        if (typeof console !== "undefined" && console.error) {
          console.error("dashboard: '" + name + "' render failed: " + msg);
        }
      }
      if (marker) {
        setAttr(marker, "data-render-failed", name);
        setAttr(marker, "title", "Render failed - showing the last good value");
      }
    }
  }

  function failedComponents() {
    var out = [];
    for (var key in componentFail) { out.push(key); }
    return out;
  }

  // Inline metric icons (no external assets): small stroke glyphs beside the
  // native Strata portlet labels.
  var ICONS = {
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 8h.01M11 12h1v4h1"/>',
    gauge: '<path d="M4 14a8 8 0 1 1 16 0"/><path d="M12 14l4-4"/>',
    gpu: '<rect x="5" y="7" width="14" height="10" rx="2"/>'
      + '<path d="M9 7V4M15 7V4M8 17v3M16 17v3"/>',
    layers: '<path d="M12 3 3 8l9 5 9-5-9-5z"/><path d="M3 13l9 5 9-5"/>',
    thermo: '<path d="M10 5a2 2 0 0 1 4 0v9a4 4 0 1 1-4 0z"/>'
      + '<path d="M12 9v6"/>',
    bolt: '<path d="M13 2 4 14h6l-1 8 9-12h-6z"/>',
    link: '<path d="M9 15l6-6"/><path d="M7 12l-2 2a3 3 0 1 0 4 4l2-2"/>'
      + '<path d="M17 12l2-2a3 3 0 1 0-4-4l-2 2"/>',
    cpu: '<rect x="7" y="7" width="10" height="10" rx="1"/>'
      + '<path d="M10 2v3M14 2v3M10 19v3M14 19v3M2 10h3M2 14h3'
      + 'M19 10h3M19 14h3"/>',
    disk: '<rect x="3" y="5" width="18" height="14" rx="2"/>'
      + '<circle cx="12" cy="12" r="4"/><path d="M12 12h.01"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    diagnostics: '<path d="M4 5h16v12H7l-3 3V5z"/>'
      + '<path d="M8 9h8M8 13h5"/>',
    history: '<path d="M4 7v5h5"/><path d="M4.5 12a7.5 7.5 0 1 0 2-5"/>'
      + '<path d="M12 8v4l2.5 1.5"/>',
    memory: '<rect x="4" y="8" width="16" height="8" rx="1"/>'
      + '<path d="M8 16v3M12 16v3M16 16v3"/>'
  };

  function icon(name) {
    return '<svg class="st-icon" viewBox="0 0 24 24" fill="none" '
      + 'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
      + 'stroke-linejoin="round" aria-hidden="true">' + (ICONS[name] || "")
      + "</svg>";
  }

  function stamp(seconds) {
    if (!seconds) { return "never"; }
    return new Date(seconds * 1000).toLocaleString();
  }

  function clock(seconds) {
    if (!seconds) { return "\u2013"; }
    return new Date(seconds * 1000).toLocaleTimeString();
  }

  function ago(seconds) {
    if (!seconds) { return "never"; }
    var s = Math.max(0, Math.round(Date.now() / 1000 - seconds));
    if (s < 60) { return s + "s ago"; }
    if (s < 3600) { return Math.floor(s / 60) + "m ago"; }
    return Math.floor(s / 3600) + "h ago";
  }

  function cap(text) {
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
  }
  // No credentials in browser storage: the HttpOnly session cookie rides
  // along automatically. A 401 means the session expired (or the owner key
  // was rotated, revoking this session) — go back to the unlock page.
  // ``credentials: "include"`` attaches the gateway's own cookie on every
  // request: every URL fetched here is same-host, and "same-origin" never
  // matches an opaque document origin (an embedded browser context whose
  // form submissions carry ``Origin: null``) — there the polls 401'd and a
  // successful unlock bounced straight back to /admin/unlock. SameSite=Lax
  // and the server-side Origin checks still carry the CSRF protection, so
  // a cross-site caller rides nothing either way.
  // R3: an optional ``init`` carries the cycle's AbortSignal (hung-request
  // bound / page-exit cleanup), and a non-2xx response attaches the server's
  // Retry-After to the error so the poll loop can back off as asked.
  function fetchJson(url, init) {
    var opts = { credentials: "include" };
    if (init && init.signal) { opts.signal = init.signal; }
    return fetch(url, opts)
      .then(function (resp) {
        if (resp.status === 401) {
          window.location.replace("/admin/unlock");
          throw new Error("unauthorized");
        }
        if (!resp.ok) {
          var err = new Error("HTTP " + resp.status);
          var ra = resp.headers && resp.headers.get
            ? resp.headers.get("Retry-After") : null;
          if (ra !== null && ra !== undefined) { err.retryAfter = ra; }
          throw err;
        }
        return resp.json();
      });
  }

  function postJson(url, body) {
    return fetch(url, {
      method: "POST", credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(function (resp) {
      if (resp.status === 401) {
        window.location.replace("/admin/unlock");
        throw new Error("unauthorized");
      }
      return resp.json().catch(function () { return {}; });
    });
  }

  // L01: the configuration status bubble (P1.5 layout, 22 December 2026).
  // The bubble stays compact and content-sized beside the page title: a
  // coloured dot plus readable status text — no "[CONFIG]" prefix, and the
  // dot never carries meaning alone. Diagnostic information is never
  // truncated: reload problems, the retained-configuration note and the
  // restart-required fields expand into the diagnostics panel below the
  // header. Dashboard refresh and worker sample time live on the meta
  // bubble, so a valid configuration never implies fresh telemetry.
  function renderConfig(cfg) {
    var bubble = $("banner");
    var details = $("cfg-details");
    var lines = [];
    var state, text;
    if (cfg.status === "invalid") {
      state = "invalid";
      text = "Configuration invalid · Last valid configuration retained";
      lines.push("[ERROR] Reload failed — invalid configuration.");
      (cfg.problems || []).forEach(function (p) {
        // The backend's message already carries the property path for
        // validation errors; prefix it only when it does not (parse errors
        // carry no path, only line/column).
        var where = p.path && p.message.indexOf(p.path) !== 0
          ? p.path + ": " : "";
        var pos = p.line ? " (line " + p.line + ", column " + p.column + ")" : "";
        lines.push("[ERROR] " + where + p.message + pos);
      });
      if (cfg.previous_active) {
        lines.push("[INFO] Previous configuration remains active.");
      }
    } else if (cfg.status === "apply_failed") {
      state = "invalid";
      text = "Configuration invalid · Last valid configuration retained";
      lines.push("[ERROR] Reload failed — configuration valid but apply failed.");
      (cfg.problems || []).forEach(function (p) {
        lines.push("[ERROR] " + p.message);
      });
      if (cfg.previous_active) {
        lines.push("[INFO] Previous configuration remains active.");
      }
    } else if (cfg.status === "reloading") {
      state = "reloading";
      text = "Reloading configuration…";
    } else {
      state = "valid";
      text = "Configuration valid · Last reload: " + stamp(cfg.last_success);
    }
    if ((cfg.restart_required || []).length) {
      lines.push("[INFO] Restart required for: "
                 + cfg.restart_required.join(", ") + ".");
      if (state !== "invalid") {
        // Restart-required takes the bubble (amber); the base status line
        // is preserved verbatim in the diagnostics below the header.
        lines.unshift(text);
        state = "restart";
        text = "Restart required";
      }
    }
    bubble.className = "bubble bubble-config " + state;
    setText(bubble, text);
    if (lines.length) {
      details.hidden = false;
      // The JavaScript string literal must contain a backslash-n: the Python
      // string doubles the escape so the emitted script parses (P1.16).
      setText(details, lines.join("\\n"));
    } else {
      details.hidden = true;
      setText(details, "");
    }
  }

  // L01: dashboard refresh time and, separately, the newest worker sample
  // time (M09: sample age is always shown). A failed poll says so — with its
  // category (P1.5 review: a network failure, an HTTP status, an expired
  // session, an invalid JSON body and an unusable payload are different
  // states) — and the next tick retries. A rendering failure is NOT a poll
  // failure: the meta line keeps reporting the successful retrieval and the
  // broken components are named by the guard instead.
  function indicator() {
    var el = document.getElementById("meta");
    if (pollError) {
      el.textContent = "poll failed (" + pollErrorKinds.join(", ")
        + ") - retrying...";
      return;
    }
    var text = "Updated " + (lastTelemetryAt
      ? new Date(lastTelemetryAt).toLocaleTimeString() : "never");
    var newest = 0;
    if (lastMetrics) {
      (lastMetrics.servers || []).forEach(function (m) {
        if (m.last_updated && m.last_updated > newest) { newest = m.last_updated; }
      });
    }
    if (newest) { text += " | Worker samples " + clock(newest); }
    var failed = failedComponents();
    if (failed.length) {
      text += " | " + failed.length
        + (failed.length === 1 ? " component" : " components") + " failed";
    }
    el.textContent = text;
  }
  // ---- state ----------------------------------------------------------
  // M06: the selection survives every 1 s refresh. P1.5 (owner directive,
  // 20 December): the navigation state (selected server, active tab and the
  // three disclosures) additionally persists across browser refreshes and
  // hard reloads via this tab's sessionStorage — still no key storage and no
  // telemetry/credentials persisted (see the nav block below).
  var selected = null;          // selected worker name (private page only)
  var lastServers = null;       // newest /admin/servers payload
  var lastMetrics = null;       // newest /admin/metrics payload
  var pollError = false;        // last tick failed -> meta line says retry
  var pollErrorKinds = [];      // categories of the last failed poll
  var pollLoggedSig = "";       // poll failure signature already logged
  var loadedOnce = false;       // first successful tick completed
  var lastTelemetryAt = null;   // last successful /admin/metrics retrieval
  var activeTab = "monitor";    // detail tab; Monitor is the default (L03)
  var requestsAll = false;      // retained-request checkbox (M09 shared flag)
  var settingsDraft = Object.create(null);  // unsaved settings edits per worker (M06)
  var tickSeq = 0;              // newest poll sequence (out-of-order guard)
  // R3 (P1, 23 December 2026): self-paced polling. The old fixed
  // setInterval combined with the seq guard dropped EVERY response slower
  // than the cadence (five delayed cycles never rendered). Now exactly ONE
  // cycle is active at a time and the next is scheduled only after the
  // current one settles; a hung request is bounded by a deadline; a 429
  // Retry-After backs the loop off; page exit clears every timer and
  // cancels the in-flight request.
  var POLL_INTERVAL_MS = 1000;  // target cadence between cycles
  var TICK_TIMEOUT_MS = 10000;  // allow slow links, including five-second polls
  var tickTimer = null;         // the ONE scheduled next cycle (setTimeout id)
  var tickInFlight = false;     // a cycle is running (no duplicate loops)
  var tickRetryAfterMs = 0;     // server-requested backoff (429 Retry-After)
  var tickCtrls = [];           // in-flight cycle request controllers (page exit)
  var pageHidden = false;       // pagehide seen — the loop stays parked
  // P1.7 follow-up: the gateway-wide runtime preference. The checkbox in
  // the private dashboard mirrors the server-reported value only — browser
  // storage is never the authoritative source.
  var lastAllowPublic = null;   // newest /admin/servers-reported toggle value
  var toggleBusy = false;       // an owner save is in flight

  // ---- P1.5 navigation-state persistence (owner directive, 20 December) ----
  // sessionStorage keeps THIS TAB's navigation state across refreshes and
  // hard reloads: the selected server (stable opaque label + opaque worker
  // revision token for replacement detection — never the raw origin), the
  // active detail tab, and the three disclosure states (Request diagnostics,
  // Sample History, Fleet rates). Nothing else is stored: no keys, origins,
  // credentials, telemetry, request content or unsaved settings drafts.
  // sessionStorage is per-tab, so every tab keeps an independent state;
  // unavailable or corrupted storage degrades gracefully to in-memory-only
  // navigation.
  var NAV_KEY = "strata-gateway.nav.v1";
  var navStore = (function () {
    try {
      window.sessionStorage.setItem("__sg_nav_probe__", "1");
      window.sessionStorage.removeItem("__sg_nav_probe__");
      return window.sessionStorage;
    } catch (err) {
      return null;
    }
  })();

  function navLoad() {
    if (!navStore) { return null; }
    var raw;
    try { raw = navStore.getItem(NAV_KEY); } catch (err) { return null; }
    if (!raw) { return null; }
    var st;
    try { st = JSON.parse(raw); } catch (err) {
      try { navStore.removeItem(NAV_KEY); } catch (err2) { }
      return null;                       // corrupted: discarded
    }
    if (!st || typeof st !== "object") { return null; }
    var out = { server: null, rev: null, tab: "monitor",
                diag: false, hist: false, rates: false, settings: false,
                legacy: false };
    if (typeof st.server === "string" && st.server.indexOf("s_") === 0) {
      out.server = st.server;            // stable opaque server identifier
    }
    // P1.5 privacy: the persisted worker identity is the opaque revision
    // token (w_...), never the raw origin. A legacy record carrying the raw
    // origin is migrated on the first successful fleet payload (the current
    // revision is adopted for the matching worker); the origin is dropped
    // and never re-persisted.
    if (typeof st.rev === "string") { out.rev = st.rev; }
    else if (typeof st.origin === "string") { out.legacy = true; }
    if (st.tab === "monitor" || st.tab === "about" || st.tab === "settings") {
      out.tab = st.tab;
    }
    out.diag = st.diag === true;
    out.hist = st.hist === true;
    out.rates = st.rates === true;
    out.settings = st.settings === true;
    return out;
  }

  function navSave(state) {
    // P1.7 follow-up: public mode never persists navigation — the anonymous
    // view shares this tab's sessionStorage with the owner's private
    // dashboard (single-port mode), so neither the owner's saved selection
    // nor the visitor's own navigation may leak across the boundary.
    if (!navStore || PUBLIC_MODE) { return; }
    // Persist only the permitted navigation fields — never the raw origin,
    // the transient legacy-migration flag, keys, telemetry or drafts.
    try {
      navStore.setItem(NAV_KEY, JSON.stringify({
        server: state.server || null,
        rev: state.rev || null,
        tab: state.tab || "monitor",
        diag: state.diag === true,
        hist: state.hist === true,
        rates: state.rates === true,
        settings: state.settings === true
      }));
    } catch (err) { }
  }

  function navClear() {
    // Public mode must not delete the owner's private navigation state —
    // it never wrote any (navSave is gated the same way).
    if (!navStore || PUBLIC_MODE) { return; }
    try { navStore.removeItem(NAV_KEY); } catch (err) { }
  }

  var navState = navLoad() ||
    { server: null, rev: null, tab: "monitor", diag: false,
      hist: false, rates: false, settings: false, legacy: false };
  // Resolve the persisted selection on the first successful /admin/servers
  // payload, BEFORE the first render, so the page never flashes Overview.
  var pendingRestore = !!navState.server;
  // P1.5 nav persistence: the fleet rates modal's open state restores on the
  // first successful tick (one-shot), exactly like the saved disclosures.
  var pendingRatesRestore = !!navState.rates;
  // Owner directive (23 December 2026): the Gateway Settings dialog's open
  // state persists and restores the same way.
  var pendingSettingsRestore = !!navState.settings;

  // Map the persisted opaque label back to the current fleet entry. A failed
  // first poll keeps pendingRestore (transient API failures never clear the
  // saved selection). Removal (label gone) or replacement (same label, a
  // different worker revision) returns to Overview and clears the saved
  // selection. A legacy record (raw origin, no revision) adopts the current
  // revision of the matching worker once and never re-persists the origin.
  function resolveNavRestore() {
    var list = (lastServers && lastServers.servers) || [];
    for (var i = 0; i < list.length; i++) {
      var s = list[i];
      if (s.label === navState.server) {
        if (navState.rev && s.rev && s.rev !== navState.rev) {
          navState.server = null;         // replaced worker: back to Overview
          navState.rev = null;
          navSave(navState);
          return null;
        }
        if (navState.legacy && s.rev) {
          navState.rev = s.rev;           // migrate: adopt current revision
          navState.legacy = false;
          navSave(navState);
        }
        return s;
      }
    }
    navState.server = null;               // permanently removed: Overview
    navState.rev = null;
    navSave(navState);
    return null;
  }

  function metricFor(name) {
    if (!lastMetrics) { return null; }
    var list = lastMetrics.servers || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].server === name) { return list[i]; }
    }
    return null;
  }

  function serverFor(name) {
    if (!lastServers) { return null; }
    var list = lastServers.servers || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].name === name) { return list[i]; }
    }
    return null;
  }

  // M09: sample age. Telemetry older than 10 s is stale and marked as such.
  function sampleAge(m) {
    if (!m || !m.last_updated) { return null; }
    return Math.max(0, Math.round(Date.now() / 1000 - m.last_updated));
  }

  function isStale(m) {
    var age = sampleAge(m);
    return age !== null && age > 10;
  }
  // ---- fleet overview (L02 / M01) -------------------------------------
  // One equal-width card per worker: name + phase on top, model below,
  // prominent current tok/s next to Details, then health and model count.
  // The chosen card is marked Selected; an idle worker shows no current
  // generation rate. Fleet rates open from the header button in a modal
  // dialog; the active-stream count lives in the status-row bubble.
  function phaseOf(srv, met) {
    // Security review (24 December 2026): the server-side health/admission
    // state is the source of truth for OFFLINE. An unreachable worker shows
    // the exact uppercase "OFFLINE" label — preceded by its decorative red
    // status dot — regardless of what stale telemetry claims; reachable
    // workers keep their live phase. Missing or stale telemetry alone NEVER
    // makes a worker offline.
    if (isOffline(srv)) { return OFFLINE_LABEL; }
    if (met && met.live && met.live.phase) { return met.live.phase; }
    if (met && met.state) { return met.state; }
    return (srv && srv.state) || "unknown";
  }

  function isOffline(srv) {
    // The fleet payload carries the registry state as "state" in BOTH modes:
    // the admin /admin/servers payload and the public snapshot's "health"
    // (mapPublicSnapshot maps it onto "state"). Only "unreachable" — the
    // server-side admission verdict — counts; the label text is exact.
    return !!srv && srv.state === "unreachable";
  }

  // P1.5 silent updates: each card is built once per worker and patched in
  // place. The Details button and the card DOM identity survive every poll;
  // a removed worker loses its card; reordering moves nodes without
  // rebuilding them. Listeners stay delegated on the stable containers.
  var fleetCards = Object.create(null);     // name -> card refs
  var fleetRateRows = Object.create(null);  // name -> rate-row refs
  var fleetRefs = null;

  function buildFleet() {
    var box = $("servers");
    box.innerHTML = '<div class="cards" id="fleet-cards"></div>'
      + "<table hidden><tbody><tr><td>No workers registered."
      + " Add one with the management CLI or gateway.json.</td></tr>"
      + "</tbody></table>";
    // P1.5 layout (22 December 2026): the fleet-rates table moved from the
    // expandable section beneath the cards into the header button's modal
    // dialog, and the active-stream count moved into the status-row bubble.
    // Both targets are static DOM — patched in place, never rebuilt.
    fleetRefs = {
      cards: $("fleet-cards"),
      empty: box.querySelector("table"),
      streams: $("streams"),
      rows: $("rates-body"),
    };
  }

  function buildWorkerCard(name) {
    var root = document.createElement("div");
    root.className = "card worker-card";
    root.setAttribute("data-server", name);
    root.innerHTML = '<span class="wc-selected" hidden>Selected</span>'
      + '<div class="wc-top"><span class="wc-name"></span>'
      + '<span class="wc-meta wc-phase"></span></div>'
      + '<div class="wc-model"></div>'
      + '<div class="wc-rate-row"><span class="wc-rate"></span>'
      + '<button type="button" data-action="details" data-server="'
      + attr(name) + '">Details</button></div>'
      + '<div class="wc-meta wc-health"></div>';
    return {
      root: root,
      sel: root.querySelector(".wc-selected"),
      name: root.querySelector(".wc-name"),
      phase: root.querySelector(".wc-phase"),
      model: root.querySelector(".wc-model"),
      rate: root.querySelector(".wc-rate"),
      health: root.querySelector(".wc-health"),
    };
  }

  function updateWorkerCard(refs, srv, met) {
    var name = srv.name || "";
    var phase = phaseOf(srv, met);
    var offline = isOffline(srv);
    var models = srv.models || [];
    // L02: the model name sits below the header; the opaque public id is
    // published in the About pane's connection details instead. When the
    // worker reports no model id, the count stands in for the name.
    var modelText = models.map(function (r) { return r.model_id; })
      .filter(Boolean).join(", ")
      || (models.length ? models.length + " model(s)"
                        : "no models published");
    setText(refs.name, name);
    setText(refs.phase, phase);
    // Security review (24 December 2026): the unreachable worker carries the
    // red OFFLINE label over its phase label — the exact uppercase text,
    // preceded by a decorative red status dot (a CSS ::before, never in the
    // accessibility tree), with an explicit aria-label naming the status.
    // Reachable workers keep the neutral phase styling and no aria-label.
    // The class is written in full every update, so a stale colour can never
    // survive (silent-update rule).
    setCls(refs.phase, "wc-meta wc-phase" + (offline ? " wc-offline" : ""));
    setAttr(refs.phase, "aria-label",
            offline ? "Status: " + OFFLINE_LABEL : null);
    setText(refs.model, modelText);
    var decode = met ? met.live_decode_tok_s : null;
    var generating = phase === "generating" || phase === "decode"
      || phase === "prefill" || phase === "reading";
    var idleLike = phase === "idle" || phase === "unloaded";
    if (offline) {
      // No live rate to report: the worker is unreachable and any telemetry
      // is at best stale. The red OFFLINE label carries the state; the rate
      // slot stays the en dash, never a frozen last reading.
      setText(refs.rate, DASH);
      setCls(refs.rate, "wc-rate none");
    } else if (decode !== null && decode !== undefined && generating) {
      setText(refs.rate, fnum(decode, 1) + " tok/s");
      setCls(refs.rate, "wc-rate");
    } else if (idleLike) {
      // L02: an idle worker shows no current generation rate.
      setText(refs.rate, "idle \u2014 no generation");
      setCls(refs.rate, "wc-rate none");
    } else {
      // Busy but not generating (e.g. tool calls): state without a rate.
      setText(refs.rate, "no current rate");
      setCls(refs.rate, "wc-rate none");
    }
    // The health row keeps the server-side state as the source of truth; an
    // unreachable worker with retained telemetry also marks the sample stale
    // (security review, 24 December 2026) — OFFLINE overrides the activity
    // label above, and the stale marker sits beside it here.
    var health = (srv.state || "unknown")
      + (met && met.metrics_missing ? " \u00b7 metrics unavailable" : "")
      + (offline && isStale(met) ? " \u00b7 telemetry stale" : "");
    setText(refs.health, health + " \u00b7 " + models.length
      + " model" + (models.length === 1 ? "" : "s"));
    var isSelected = selected === name;
    setCls(refs.root, "card worker-card" + (isSelected ? " selected" : ""));
    setHidden(refs.sel, !isSelected);
  }

  function buildRateRow() {
    var tr = document.createElement("tr");
    var cells = [];
    for (var i = 0; i < 5; i++) {
      var td = document.createElement("td");
      if (i === 2 || i === 3) { td.className = "num"; }
      tr.appendChild(td);
      cells.push(td);
    }
    return { root: tr, cells: cells };
  }

  function updateFleetRates(servers, metricsList, streams) {
    // P1.5 layout: the active-stream count lives in the status-row bubble —
    // neutral when zero, the configuration-valid colour scheme with a green
    // indicator when active. Patched in place: tabular numbers keep updates
    // flicker-free and shift-free.
    var n = streams || 0;
    setText(fleetRefs.streams, "Active gateway streams: " + n);
    setCls(fleetRefs.streams,
           "bubble bubble-streams" + (n > 0 ? " active" : ""));
    var seen = Object.create(null);
    for (var i = 0; i < servers.length; i++) {
      var srv = servers[i];
      var name = srv.name || "";
      seen[name] = true;
      var met = null;
      for (var j = 0; j < metricsList.length; j++) {
        if (metricsList[j].server === name) { met = metricsList[j]; }
      }
      var row = fleetRateRows[name];
      if (!row) { row = fleetRateRows[name] = buildRateRow(); }
      // Security review (24 December 2026): an unreachable worker shows the
      // exact uppercase OFFLINE phase (with its red status dot) and no
      // frozen rates — the server-side health state is the source of truth,
      // stale telemetry never reads as live.
      var offline = isOffline(srv);
      var dec = offline ? DASH
        : (met && met.live_decode_tok_s !== null
          && met.live_decode_tok_s !== undefined
          ? fnum(met.live_decode_tok_s, 1) + " tok/s" : DASH);
      var pre = offline ? DASH
        : (met && met.live_prefill_tok_s !== null
          && met.live_prefill_tok_s !== undefined
          ? fnum(met.live_prefill_tok_s, 1) + " tok/s" : DASH);
      var age = sampleAge(met);
      var stale = isStale(met) ? " (telemetry stale)" : "";
      setText(row.cells[0], name);
      setText(row.cells[1], phaseOf(srv, met));
      // The unreachable row's phase cell carries the same red OFFLINE
      // styling and status dot as the worker card (the dot is a CSS
      // ::before; the cell's accessible text is the exact label).
      setCls(row.cells[1], offline ? "wc-offline" : "");
      setText(row.cells[2], dec);
      setText(row.cells[3], pre);
      setText(row.cells[4], age === null ? DASH : ago(met.last_updated) + stale);
      fleetRefs.rows.appendChild(row.root);
    }
    for (var key in fleetRateRows) {
      if (!seen[key]) {
        var gone = fleetRateRows[key];
        if (gone.root.parentNode) { gone.root.parentNode.removeChild(gone.root); }
        delete fleetRateRows[key];
      }
    }
  }

  // ---- loading skeletons (owner directive, 26 December 2026) -------------
  // While the first payload is in flight, the fleet and detail zones show
  // placeholder blocks: a fixed set of three worker-card skeletons in the
  // fleet container and one worker-detail skeleton in the detail zone. The
  // first FULLY successful tick removes them (clearSkeletons) and renders
  // real content in the same task — both render guards run right after, so
  // the browser never paints a half-loaded frame. A failed first poll keeps
  // the skeletons (the page is still loading; both renderers stay gated
  // until loadedOnce), a disabled public feed removes them (nothing is
  // coming), and the placeholders carry no fleet data — the same exposure
  // as an empty page. Both modes get identical markup; the sr-only status
  // text announces each zone once for screen readers and the bars are
  // decorative (aria-hidden).
  var skeletonShown = true;

  function skeletonCardHtml(kind) {
    var bars = kind === "fleet"
      ? '<div class="sk-bar sk-title"></div>'
        + '<div class="sk-bar sk-wide"></div>'
        + '<div class="sk-bar sk-rate"></div>'
        + '<div class="sk-bar sk-meta"></div>'
      : '<div class="sk-bar sk-title"></div>'
        + '<div class="sk-bar sk-wide"></div>'
        + '<div class="sk-bar sk-short"></div>'
        + '<div class="sk-bar sk-wide"></div>';
    var cls = kind === "fleet" ? "card worker-card sk-card" : "card sk-card";
    return '<div class="' + cls + '" aria-hidden="true">' + bars + "</div>";
  }

  function showSkeletons() {
    if (!skeletonShown) { return; }
    var fleet = document.createElement("div");
    fleet.setAttribute("id", "fleet-skeleton");
    fleet.className = "cards";
    fleet.setAttribute("role", "status");
    fleet.innerHTML = '<span class="sr-only">Loading fleet…</span>'
      + skeletonCardHtml("fleet") + skeletonCardHtml("fleet")
      + skeletonCardHtml("fleet");
    $("servers").appendChild(fleet);

    var detail = document.createElement("div");
    detail.setAttribute("id", "detail-skeleton");
    detail.setAttribute("role", "status");
    detail.innerHTML = '<span class="sr-only">Loading worker details…</span>'
      + skeletonCardHtml("detail");
    $("detail").appendChild(detail);
  }

  function clearSkeletons() {
    if (!skeletonShown) { return; }
    skeletonShown = false;
    var fleet = $("fleet-skeleton");
    if (fleet && fleet.parentNode) { fleet.parentNode.removeChild(fleet); }
    var detail = $("detail-skeleton");
    if (detail && detail.parentNode) { detail.parentNode.removeChild(detail); }
  }

  function renderFleet() {
    // Skeleton initiative: the fleet zone keeps its placeholders until the
    // first fully successful tick — buildFleet() would otherwise replace
    // them (and surface the empty-state table) on a failed first poll.
    if (!loadedOnce) { return; }
    if (!fleetRefs) { buildFleet(); }
    var servers = (lastServers && lastServers.servers) || [];
    var metricsList = (lastMetrics && lastMetrics.servers) || [];
    var streams = (lastServers && lastServers.active_streams) || 0;
    setHidden(fleetRefs.empty, servers.length > 0);
    var seen = Object.create(null);
    for (var i = 0; i < servers.length; i++) {
      var srv = servers[i];
      var name = srv.name || "";
      seen[name] = true;
      var met = null;
      for (var j = 0; j < metricsList.length; j++) {
        if (metricsList[j].server === name) { met = metricsList[j]; }
      }
      var card = fleetCards[name];
      if (!card) { card = fleetCards[name] = buildWorkerCard(name); }
      updateWorkerCard(card, srv, met);
      fleetRefs.cards.appendChild(card.root);   // moves, never rebuilds
    }
    for (var key in fleetCards) {
      if (!seen[key]) {
        var gone = fleetCards[key];
        if (gone.root.parentNode) { gone.root.parentNode.removeChild(gone.root); }
        delete fleetCards[key];
      }
    }
    updateFleetRates(servers, metricsList, streams);
  }
  // ---- detail pane (L03 / M01 / M06) ----------------------------------
  // Selected worker + its sample time on the left; Monitor / About /
  // Settings / Overview controls on the right; the retained-request checkbox
  // underneath. Monitor is the default tab; switching workers keeps each
  // worker's unsaved settings edits (settingsDraft).
  //
  // P1.5 silent updates: one skeleton per worker is built once and kept
  // mounted (hidden) when the selection moves, so tab panes, settings
  // fields, their DOM identity and any unsaved drafts all survive. Polling
  // updates only the visible pane; the settings groups load on selection
  // and after saves — never on the monitoring tick — so typing in a field
  // is never interrupted. Focus, caret and scroll are preserved because
  // mounted nodes are patched, never replaced.
  var TABS = ["monitor", "about", "settings"];
  var detailCache = Object.create(null);   // worker name -> skeleton refs

  function detailHeadHtml(name) {
    // P1.7 follow-up: anonymous visitors get the Monitor tab only — About
    // and Settings are private panes, and the retained-request checkbox is
    // a management control (POST /admin/requests-all).
    var tabs = PUBLIC_MODE ? ["monitor"] : TABS;
    return '<div class="detail-head"><div class="detail-who">Server: '
      + esc(name) + ' <span class="muted" data-ref="sample"></span></div>'
      + '<div class="detail-tabs">'
      + tabs.map(function (t) {
          return '<button type="button" class="tab" data-action="tab"'
            + ' data-tab="' + t + '">' + cap(t) + "</button>";
        }).join("")
      + '<button type="button" data-action="overview">Overview</button>'
      + "</div></div>"
      + (PUBLIC_MODE ? ""
        : '<div class="retain-line"><label><input type="checkbox"'
          + ' data-action="retain"> Retain full request history (shared'
          + " sample)</label></div>");
  }

  function buildDetail(name) {
    var root = document.createElement("div");
    root.className = "detail-worker";
    // P1.7 follow-up: public mode builds the Monitor pane only — the About
    // and Settings panes fetch admin endpoints anonymous clients cannot
    // reach, so they are never built and never polled.
    root.innerHTML = detailHeadHtml(name)
      + '<div data-pane="monitor"></div>'
      + (PUBLIC_MODE ? ""
        : '<div data-pane="about" hidden></div>'
          + '<div data-pane="settings" hidden></div>');
    var refs = {
      root: root,
      name: name,
      sample: root.querySelector('[data-ref="sample"]'),
      tabButtons: {},
      panes: {},
      retain: root.querySelector("[data-action='retain']"),
      settingsLoaded: false,
    };
    var tabs = PUBLIC_MODE ? ["monitor"] : TABS;
    for (var i = 0; i < tabs.length; i++) {
      refs.tabButtons[tabs[i]] =
        root.querySelector("[data-tab='" + tabs[i] + "']");
      refs.panes[tabs[i]] =
        root.querySelector("[data-pane='" + tabs[i] + "']");
    }
    refs.monitor = buildMonitorPane(refs.panes.monitor);
    if (!PUBLIC_MODE) {
      refs.about = buildAboutPane(refs.panes.about);
      refs.settings = buildSettingsPane(refs.panes.settings);
    }
    return refs;
  }

  function updateDetailHead(cache, met) {
    var age = sampleAge(met);
    var sampled = age === null
      ? "sample: never"
      : "sample: " + ago(met.last_updated)
        + (isStale(met) ? " (telemetry stale)" : "");
    setText(cache.sample, sampled);
  }

  // Detaching a detail skeleton that still carries an open modal strands a
  // dead dialog: the disconnected <dialog> keeps its open attribute but is
  // dropped from the top layer, so a later remount would show nothing while
  // the persisted state claims it is open. Close it on the way out — the
  // dialog's close handler clears the persisted flag (P1.5 nav state).
  function detachDetail(cached) {
    var sum = cached.monitor && cached.monitor.sum;
    if (sum && sum.closeDialogs) { sum.closeDialogs(); }
    if (cached.root.parentNode) { cached.root.parentNode.removeChild(cached.root); }
  }

  function renderDetail() {
    var box = $("detail");
    // Skeleton initiative: the detail zone keeps its placeholder until the
    // first fully successful tick — the same atomic swap as the fleet. A
    // partially successful poll can restore the selection before that, so
    // any restored worker stays cached and detached instead of mounting
    // beside the placeholder.
    if (!loadedOnce) {
      for (var key in detailCache) {
        detachDetail(detailCache[key]);
      }
      return;
    }
    if (!selected) {
      // Detach every cached skeleton but keep the cache: DOM identity,
      // active tab and unsaved drafts survive re-selection.
      for (var key in detailCache) {
        detachDetail(detailCache[key]);
      }
      return;
    }
    var cache = detailCache[selected];
    if (!cache) {
      cache = detailCache[selected] = buildDetail(selected);
      // Settings load once on selection (and after saves), never on the
      // monitoring tick, so typing in a field is never interrupted (M06).
      // P1.7 follow-up: public mode has no settings pane — never fetch the
      // admin settings endpoints for anonymous clients.
      cache.settingsLoaded = true;
      if (!PUBLIC_MODE) { loadSettings(cache); }
    }
    if (cache.root.parentNode !== box) { box.appendChild(cache.root); }
    // Only the selected skeleton is mounted; the others detach but stay
    // cached, so DOM identity, the active tab and unsaved drafts survive
    // worker switches and re-selection untouched.
    for (var key in detailCache) {
      var cached = detailCache[key];
      var mine = cached === cache;
      setHidden(cached.root, !mine);
      if (!mine) { detachDetail(cached); }
    }
    // P1.7 follow-up: the public page has no About/Settings tabs — clamp a
    // persisted private tab so the anonymous view never shows an empty pane.
    if (PUBLIC_MODE && activeTab !== "monitor") { activeTab = "monitor"; }
    var srv = serverFor(selected);
    var met = metricFor(selected);
    updateDetailHead(cache, met);
    var tabs = PUBLIC_MODE ? ["monitor"] : TABS;
    for (var t = 0; t < tabs.length; t++) {
      var tab = tabs[t];
      setHidden(cache.panes[tab], tab !== activeTab);
      setCls(cache.tabButtons[tab],
        "tab" + (tab === activeTab ? " active" : ""));
    }
    // P1.5 nav persistence: re-open the persisted detail dialogs now that
    // the skeleton is mounted (appendChild above) and the tab pass has
    // settled pane visibility. Never earlier — showModal() on a detached
    // dialog throws InvalidStateError — and never into a hidden pane (an
    // invisible modal would leave the page inert; whatwg/html#12287).
    // Idempotent: open, closed and hidden all no-op, so running on every
    // tick is safe.
    if (cache.monitor && cache.monitor.sum.restoreDialogs) {
      cache.monitor.sum.restoreDialogs();
    }
    if (cache.retain && cache.retain.checked !== !!requestsAll) {
      cache.retain.checked = !!requestsAll;
    }
    if (activeTab === "about") {
      updateAbout(cache, srv, met);
    } else if (activeTab === "monitor") {
      updateMonitor(cache, srv, met);
    }
  }

  function onDetailClick(ev) {
    var t = ev.target && ev.target.closest
      ? ev.target.closest("[data-action]") : null;
    if (!t) { return; }
    var action = t.getAttribute("data-action");
    if (action === "overview") {
      selected = null;
      activeTab = "monitor";
      // P1.5 nav persistence: explicit Overview clears the saved selection
      // (tab/disclosure states stay); a refresh keeps Overview.
      navState.server = null;
      navState.rev = null;
      navState.tab = activeTab;
      navSave(navState);
      renderDetail();
      renderFleet();
    } else if (action === "tab") {
      activeTab = t.getAttribute("data-tab") || "monitor";
      navState.tab = activeTab;
      navSave(navState);
      renderDetail();
    } else if (action === "expand-req") {
      showAllReq = !showAllReq;
      renderDetail();
    } else if (action === "save" || action === "rollback") {
      var cache = selected ? detailCache[selected] : null;
      if (cache) {
        var scope = t.getAttribute("data-scope") || "settings";
        // `t` (the clicked button) is the focus-return target for the
        // confirmation dialog — document.activeElement is unreliable for
        // click-activated buttons across browsers.
        if (action === "save") { saveSettings(cache, scope, t); }
        else { rollbackSettings(cache, scope, t); }
      }
    } else if (action === "confirm-write" || action === "cancel-write") {
      // Confirmation dialog (explicit review before any write). Cancel, the
      // X button, Escape and the backdrop all keep every draft as typed and
      // send NOTHING.
      if (!selected || !detailCache[selected]) { return; }
      var pendingCache = detailCache[selected];
      if (action === "cancel-write") {
        settingsPending[selected] = null;
        settingsConfirm(pendingCache, null);
      } else {
        performSettingsWrite(pendingCache,
          (settingsPending[selected] || {}).scope);
      }
    } else if (action === "reset-field") {
      var key = t.getAttribute("data-field");
      if (key && selected) {
        // Empty means "inherit the default" on the next save (M08): the
        // draft records the clear AND the field itself is emptied in place
        // (the settings groups render once per load — never on a tick — so
        // the control is the save's source of truth and must show the clear).
        var scopeBox = t.closest ? t.closest("[data-scope]") : null;
        var scope = scopeBox ? scopeBox.getAttribute("data-scope") : "settings";
        draftFor(selected, scope)[key] = "";
        var groupBox = t.closest ? t.closest(".settings-group") : null;
        var fieldInput = groupBox
          ? groupBox.querySelector('input[data-field="' + key + '"]') : null;
        if (!fieldInput && groupBox) {
          // The row may be a <select> (enum/bool/choices control).
          fieldInput = groupBox.querySelector(
            'select[data-field="' + key + '"]');
        }
        if (fieldInput && !fieldInput.disabled
            && !(fieldInput.hasAttribute && fieldInput.hasAttribute("disabled"))) {
          fieldInput.value = "";
        }
      }
    } else if (action === "copy") {
      var input = t.previousElementSibling;
      var text = input && input.value ? input.value : "";
      if (typeof navigator !== "undefined" && navigator.clipboard
          && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(function () {});
      }
    }
  }

  // Retained-request checkbox (L03/M09): one shared flag; the next poll cycle
  // switches the upstream fetch for every viewer. Never fetched on load.
  function onDetailChange(ev) {
    var t = ev.target && ev.target.closest
      ? ev.target.closest("[data-action]") : null;
    if (!t || t.getAttribute("data-action") !== "retain") { return; }
    requestsAll = !!t.checked;
    postJson("/admin/requests-all", { all: requestsAll })
      .catch(function () { /* the next poll retries; monitoring is unaffected */ });
  }
  // ---- monitor tab (L04/L05, M02/M03) ---------------------------------
  // P1.5 silent updates: the skeleton is built once per worker; each poll
  // patches values, classes, widths and sparkline paths in place. Charts
  // keep their <svg> elements — only the path "d" attributes are rewritten,
  // so charts update without rebuilding their parents. Missing samples
  // become gaps; zero is a valid reading; a missing value shows a single
  // en dash with its unit hidden (native Strata formatting).
  function setSpark(scope, key, values, max) {
    var g = scope.querySelector('[data-spark="' + key + '"]');
    if (!g) { return; }
    var line = g.querySelector(".line");
    var area = g.querySelector(".area");
    var v = (values || []).map(function (x) {
      return (x === null || x === undefined) ? 0 : x;
    });
    if (v.length < 2) {
      setAttr(line, "d", "");
      setAttr(area, "d", "");
      return;
    }
    var top = Math.max(max || 0, Math.max.apply(null, v), 1);
    var pts = v.map(function (x, i) {
      return [(i / (v.length - 1)) * 100, 30 - (x / top) * 26];
    });
    var d = pts.map(function (p, i) {
      return (i ? "L" : "M") + p[0].toFixed(2) + "," + p[1].toFixed(2);
    }).join("");
    setAttr(line, "d", d);
    setAttr(area, "d", d + "L100,32L0,32Z");
  }

  // The spark tone lives on the <svg> element, whose className is a
  // getter-only SVGAnimatedString in real browsers — patching the class
  // attribute is the SVG-safe update (P1.5 review: the assignment threw
  // "Cannot set property className of #<SVGElement>", breaking every
  // hardware card after GPU temperature).
  function setSparkTone(scope, key, tone) {
    var g = scope.querySelector('[data-spark="' + key + '"]');
    if (g) { setAttr(g, "class", "spark spark--" + tone); }
  }

  function sparkSvgHtml(key, cls) {
    return '<svg class="spark ' + cls + '" data-spark="' + key
      + '" viewBox="0 0 100 32" preserveAspectRatio="none">'
      + '<path class="area" fill="currentColor" opacity=".12" d=""/>'
      + '<path class="line" fill="none" stroke="currentColor"'
      + ' stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"'
      + ' vector-effect="non-scaling-stroke" d=""/></svg>';
  }

  // Standard metric card shell: the value, unit, sub-line and sparkline are
  // patched in place later. The unit <small> is hidden together with its
  // value whenever the measurement is missing.
  function metricCardShell(key, label, iconKey, sparkKey, sparkCls) {
    var spark = sparkKey
      ? '<div class="spark-wrap">'
        + sparkSvgHtml(sparkKey, sparkCls || "spark--mint") + "</div>"
      : "";
    return '<div class="card metric-card" data-metric="' + key + '">'
      + '<div class="metric-label">' + icon(iconKey)
      + "<span>" + esc(label) + "</span></div>"
      + '<div class="metric-value"><span class="metric-num"></span>'
      + "<small hidden></small></div>"
      + '<div class="metric-sub"></div>' + spark + "</div>";
  }

  // L04/M02: full-width model state card. Six labeled color indicators —
  // Idle and Unloaded neutral, Reading blue, Generating green, Queued amber,
  // Error red. Queue depth is distinguished from active work; unknown totals
  // show indeterminate progress; no private reasoning text is shown.
  var STATE_LEGEND = [["idle", "Idle", "neutral"],
                      ["unloaded", "Unloaded", "neutral"],
                      ["reading", "Reading", "info"],
                      ["generating", "Generating", "mint"],
                      ["queued", "Queued", "warn"],
                      ["error", "Error", "danger"]];

  function activeState(phase) {
    var p = String(phase || "").toLowerCase();
    if (p === "prefill" || p === "reading") { return "reading"; }
    if (p === "decode" || p === "generating") { return "generating"; }
    if (p === "queued" || p === "waiting") { return "queued"; }
    if (p === "error" || p === "failed") { return "error"; }
    if (p === "unloaded") { return "unloaded"; }
    return "idle";
  }

  function stateCardShell() {
    var badges = STATE_LEGEND.map(function (row) {
      return '<span class="st-badge st-badge--' + row[2] + '" data-state="'
        + row[0] + '"><span class="dot"></span>' + row[1] + "</span>";
    }).join("");
    return '<div class="card state-card" data-ref="state-card">'
      + '<div class="card-title">Generation progress</div>'
      + '<div class="state-badges">' + badges + "</div>"
      + '<div class="state-row"><span class="state-label"></span>'
      + '<span class="state-detail"></span>'
      + '<span class="queue-count" hidden></span></div>'
      + '<div class="st-progress indeterminate">'
      + '<div class="st-progress__bar"></div></div></div>';
  }

  function buildStateRefs(pane) {
    var card = pane.querySelector('[data-ref="state-card"]');
    var badges = card.querySelectorAll(".st-badge");
    var badgeMap = {};
    for (var i = 0; i < badges.length; i++) {
      badgeMap[badges[i].getAttribute("data-state")] = badges[i];
    }
    return {
      card: card,
      badges: badgeMap,
      label: card.querySelector(".state-label"),
      detail: card.querySelector(".state-detail"),
      queued: card.querySelector(".queue-count"),
      progress: card.querySelector(".st-progress"),
      bar: card.querySelector(".st-progress__bar"),
    };
  }

  function updateStateCard(refs, met) {
    var live = (met && met.live) || {};
    // Native contract (terminal/serve/web/app.js renderMonitor): the engine
    // reports live.state as reading | generating | unloaded | idle, and a
    // waiting request lights the Queued badge. metrics.py now preserves
    // "reading", so met.state agrees with the raw live state; prefer the raw
    // live state and fall back to met.state for engines that report only the
    // coarse field. (Owner report 19 Dec: the indicator read "idle" while
    // Strata's own Monitor showed "Reading".)
    var rawState = String(live.state || (met && met.state) || "").toLowerCase();
    var hasQueued = live.queued !== null && live.queued !== undefined;
    var queuedOn = hasQueued && live.queued > 0;
    var active = activeState(rawState);
    for (var i = 0; i < STATE_LEGEND.length; i++) {
      var row = STATE_LEGEND[i];
      // Light the active state and, as native does, the Queued badge whenever
      // a request is waiting.
      var lit = row[0] === active || (queuedOn && row[0] === "queued");
      setCls(refs.badges[row[0]],
        "st-badge st-badge--" + row[2] + (lit ? " on" : ""));
    }
    var has = function (v) {
      return v !== null && v !== undefined && isFinite(v);
    };
    var label, detail, tone, pct;
    if (active === "reading") {
      // Native: "Reading prompt" + prompt_read / prompt_total · pct (info).
      label = "Reading prompt"; tone = "info";
      if (has(live.prompt_total) && live.prompt_total > 0) {
        var read = has(live.prompt_read) ? live.prompt_read : 0;
        pct = Math.min(100, 100 * read / live.prompt_total);
        detail = fnum(read) + " / " + fnum(live.prompt_total)
          + " tokens · " + fnum(pct, 0) + "%";
      } else if (has(live.prompt_tokens)) {
        pct = null;
        detail = fnum(live.prompt_tokens) + " tokens";
      } else {
        pct = null; detail = "totals unknown";
      }
    } else if (active === "generating") {
      // Native: the phase as the label (or "Generating") + generated · tok/s.
      label = live.phase
        ? live.phase.charAt(0).toUpperCase() + live.phase.slice(1)
        : "Generating";
      tone = "mint";
      if (has(live.max_tokens) && live.max_tokens > 0 && has(live.generated)) {
        pct = Math.min(100, 100 * live.generated / live.max_tokens);
        detail = fnum(live.generated) + " tokens"
          + (has(live.tok_s) ? " · " + fnum(live.tok_s, 1) + " tok/s" : "");
      } else if (has(live.generated)) {
        pct = null;
        detail = fnum(live.generated) + " tokens";
      } else {
        pct = null; detail = "totals unknown";
      }
    } else if (active === "unloaded") {
      label = "Unloaded"; tone = null; pct = null;
      detail = "Load brings it back. A message does too.";
    } else if (active === "error") {
      label = "Error"; tone = "danger"; pct = null;
      detail = "Last request failed";
    } else {
      // Idle / unknown: native keeps "Waiting for a request" and, when there
      // is a last request, shows its result.
      label = "Waiting for a request"; tone = null; pct = null;
      var last = met && met.last_request;
      var lastDecode = last && last.output_tokens > 1 && has(last.decode_tok_s)
        ? last.decode_tok_s : null;
      detail = last
        ? "last: " + fnum(last.output_tokens) + " tokens"
          + (lastDecode !== null ? " at " + fnum(lastDecode, 1) + " tok/s" : "")
        : "";
    }
    var note = met && met.metrics_missing ? " \u00b7 metrics unavailable"
      : isStale(met) ? " \u00b7 telemetry stale" : "";
    setText(refs.label, label);
    setText(refs.detail, detail ? detail + note : note);
    setHidden(refs.queued, !hasQueued);
    if (hasQueued) { setText(refs.queued, "queued: " + live.queued); }
    if (pct === null) {
      // Unknown totals: indeterminate progress, never a synthetic zero.
      setCls(refs.progress, "st-progress indeterminate");
      setAttr(refs.progress, "data-tone", null);
      if (refs.bar && refs.bar.style) { refs.bar.style.width = ""; }
    } else {
      setCls(refs.progress, "st-progress");
      setAttr(refs.progress, "data-tone", tone);
      setWidth(refs.bar, pct);
    }
  }
  // L05/M03: ten metric portlets in native Strata's order — Model, Speed,
  // GPU load, VRAM and GPU temperature on row one; Power, PCIe, CPU, System
  // RAM and Disk read on row two (five equal columns on wide desktops,
  // adapting down on smaller screens). Session statistics come from the
  // worker's own totals, never from the recent-request history; nothing is
  // fabricated when telemetry is absent. A worker whose metrics endpoint
  // never answered shows "metrics unavailable"; a sample older than 10 s is
  // marked "telemetry stale"; a missing value is a single en dash.
  var MODEL_FACTS = [
    ["decode", "Decode avg",
      "Average answer speed since the server started: answer tokens divided by the time spent writing them. Waiting in the queue and reading the prompt are not counted."],
    ["prefill", "Prefill avg",
      "Average prompt speed since the server started, counting only the tokens that were really read. What came from the cache is left out."],
    ["perreq", "Per request",
      "The average prompt and answer length of one request."],
    ["reused", "Prompt reused",
      "How much of each prompt came from the engine's cache instead of being read again. High means follow-ups are fast."],
    ["since", "Since",
      "When this server began counting, and how many requests it has served. Loading or unloading the model does not reset it."],
  ];

  // Complete native-style Model portlet: the full name (one line, tooltip
  // carries it), native context formatting and engine version, then the
  // label-left/value-right facts grid. Averages start with the first
  // request; before that the notice stands in.
  function modelCardShell() {
    var facts = MODEL_FACTS.map(function (row) {
      return '<div class="mf-row"><span class="mf-k" title="' + attr(row[2])
        + '">' + esc(row[1]) + '</span><span class="mf-v"></span></div>';
    }).join("");
    return '<div class="card metric-card" data-metric="model">'
      + '<div class="metric-label">' + icon("info") + "<span>Model</span></div>"
      + '<div class="metric-value model-name">'
      + '<span class="metric-num"></span></div>'
      + '<div class="metric-sub model-sub"></div>'
      + '<div class="model-facts" hidden>' + facts + "</div>"
      + '<div class="model-nofacts">Averages start with the first'
      + " request.</div></div>";
  }

  // Native Strata's Speed portlet: Decode on the left, Prefill on the
   // right, each with its own value, min/max and historical sparkline.
   function speedCardShell() {
     function col(which, label) {
       var key = which === "decode" ? "tok_s" : "prefill";
       return '<div class="speed-col">'
         + '<div class="speed-label" data-speed-sub="' + which + '">' + label
         + '</div><div class="metric-value"><span class="metric-num" data-speed="'
         + which + '"></span><small>t/s</small></div>'
         + '<div class="metric-sub speed-range" data-speed-range="' + which
         + '"></div><div class="speed-spark">'
         + sparkSvgHtml(key, "spark--mint") + '</div></div>';
     }
     return '<div class="card metric-card" data-metric="speed">'
       + '<div class="metric-label">' + icon("gauge") + "<span>Speed</span></div>"
       + '<div class="speed-row">' + col("decode", "Decode")
       + col("prefill", "Prefill") + "</div>"
       + '</div>';
   }

  function metricsShell() {
    return modelCardShell()
      + speedCardShell()
      + metricCardShell("gpu", "GPU load", "gpu", "gpu_util", "spark--blue")
      + metricCardShell("vram", "VRAM", "layers", "gpu_mem_used", "spark--blue")
      + metricCardShell("temp", "GPU temp", "thermo", "gpu_temp", "spark--mint")
      + metricCardShell("power", "Power", "bolt", "gpu_power", "spark--amber")
      + metricCardShell("pcie", "PCIe", "link", "gpu_pcie_rx_mb", "spark--blue")
      + metricCardShell("cpu", "CPU", "cpu", "cpu", "spark--blue")
      + metricCardShell("ram", "System RAM", "memory", "ram_used", "spark--blue")
      + metricCardShell("disk", "Disk read", "disk", "disk_read_mb", "spark--amber");
  }

  function buildMetricRefs(pane) {
    var refs = {};
    var keys = ["gpu", "vram", "temp", "power", "pcie", "cpu", "ram", "disk"];
    for (var i = 0; i < keys.length; i++) {
      var card = pane.querySelector('[data-metric="' + keys[i] + '"]');
      refs[keys[i]] = {
        card: card,
        num: card.querySelector(".metric-num"),
        unit: card.querySelector(".metric-value small"),
        sub: card.querySelector(".metric-sub"),
      };
    }
    var modelCard = pane.querySelector('[data-metric="model"]');
    var factRows = modelCard.querySelectorAll(".mf-row");
    var factVals = {};
    for (var f = 0; f < factRows.length; f++) {
      factVals[MODEL_FACTS[f][0]] = factRows[f].querySelector(".mf-v");
    }
    refs.model = {
      card: modelCard,
      num: modelCard.querySelector(".metric-num"),
      sub: modelCard.querySelector(".model-sub"),
      facts: modelCard.querySelector(".model-facts"),
      nofacts: modelCard.querySelector(".model-nofacts"),
      factVals: factVals,
    };
    var speedCard = pane.querySelector('[data-metric="speed"]');
    refs.speed = { card: speedCard, numEls: {}, subEls: {}, rangeEls: {} };
    ["decode", "prefill"].forEach(function (which) {
      refs.speed.numEls[which] =
        speedCard.querySelector('[data-speed="' + which + '"]');
      refs.speed.subEls[which] =
        speedCard.querySelector('[data-speed-sub="' + which + '"]');
      refs.speed.rangeEls[which] =
        speedCard.querySelector('[data-speed-range="' + which + '"]');
    });
    return refs;
  }

  function buildMonitorPane(pane) {
    pane.innerHTML = stateCardShell()
      + '<div class="metrics">' + metricsShell() + "</div>"
      + '<div class="ctx-row">' + ctxShell() + reqShell() + "</div>"
      + summariesShell();
    return {
      pane: pane,
      state: buildStateRefs(pane),
      metrics: buildMetricRefs(pane),
      ctx: buildCtxRefs(pane),
      req: buildReqRefs(pane),
      sum: buildSumRefs(pane),
    };
  }

  // P1.5 review: each component updates under its own guard; one failure
  // never suppresses the others. updateMetrics and updateSummaries guard
  // their children internally.
  function updateMonitor(cache, srv, met) {
    var m = cache.monitor;
    guard("state", m.state.card, function () { updateStateCard(m.state, met); });
    updateMetrics(m.pane, m.metrics, met, srv);
    guard("speed-window", m.metrics.speed.card,
      function () { updateSpeedWindow(m.metrics, met); });
    guard("context", m.ctx.card, function () { updateContext(m.ctx, met); });
    guard("requests", m.req.card, function () { updateReqCard(m.req, met); });
    updateSummaries(m.sum, met);
  }

  // One en dash for a missing measurement; its unit hides with it. A valid
  // zero keeps its value and unit.
  function setMetricValue(refs, key, value, digits, unitText) {
    var card = refs[key];
    if (!card) { return; }
    if (value === null || value === undefined || !isFinite(value)) {
      setText(card.num, DASH);
      if (card.unit) { card.unit.hidden = true; }
    } else {
      setText(card.num, fnum(value, digits));
      if (card.unit) {
        card.unit.hidden = !unitText;
        if (unitText) { setText(card.unit, unitText); }
      }
    }
  }

  // Native Strata's model-portlet averages: token-weighted run averages
  // from the server's own totals since it started. #8545: when every
  // request produced one token, decode time is bookkeeping noise, so there
  // is no run average.
  function modelFacts(totals) {
    if (!totals || !totals.requests) { return null; }
    var read = (totals.prompt_tokens || 0) - (totals.reused || 0);
    var decodeAvg = totals.decode_ms > 0
      && totals.output_tokens > Math.max(1, totals.requests || 0)
      ? fnum(totals.output_tokens / (totals.decode_ms / 1000), 1) + " t/s"
      : DASH;
    var prefillAvg = totals.prompt_ms > 0 && read > 0
      ? fnum(read / (totals.prompt_ms / 1000)) + " t/s" : DASH;
    var perRequest = fnum(totals.prompt_tokens / totals.requests)
      + " in \u00b7 " + fnum(totals.output_tokens / totals.requests, 1)
      + " out";
    var reusedPct = totals.prompt_tokens
      ? fnum((100 * totals.reused) / totals.prompt_tokens) + "%" : DASH;
    var t0 = new Date((totals.since || 0) * 1000)
      .toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return {
      decode: decodeAvg,
      prefill: prefillAvg,
      perreq: perRequest,
      reused: reusedPct,
      since: t0 + " \u00b7 " + fnum(totals.requests) + " requests",
    };
  }

  function updateModelCard(refs, met, srv) {
    var eng = (met && met.engine) || {};
    var models = (srv && srv.models) || [];
    var modelId = eng.model || (models[0]
      ? (models[0].readable_id || models[0].public_id
         || models[0].model_id) : null);
    setText(refs.model.num, modelId || DASH);
    setAttr(refs.model.num, "title", modelId || "");
    var subParts = [];
    if (eng.max_context) { subParts.push(ctxfmt(eng.max_context) + " context"); }
    if (eng.version) { subParts.push("engine v" + eng.version); }
    var missing = !!(met && met.metrics_missing);
    var note = missing ? "metrics unavailable"
      : isStale(met) ? "telemetry stale" : "";
    setText(refs.model.sub, subParts.join(" \u00b7 ") || note);
    var facts = modelFacts((met && met.totals) || {});
    setHidden(refs.model.facts, !facts);
    setHidden(refs.model.nofacts, !!facts);
    if (facts) {
      setText(refs.model.factVals.decode, facts.decode);
      setText(refs.model.factVals.prefill, facts.prefill);
      setText(refs.model.factVals.perreq, facts.perreq);
      setText(refs.model.factVals.reused, facts.reused);
      setText(refs.model.factVals.since, facts.since);
    }
  }

  function setSpeedValue(refs, which, value, subText) {
    var numEl = refs.speed.numEls[which];
    var unitEl = numEl && numEl.parentNode
      ? numEl.parentNode.querySelector("small") : null;
    if (value === null || value === undefined || !isFinite(value)) {
      setText(numEl, DASH);
      if (unitEl) { unitEl.hidden = true; }
    } else {
      setText(numEl, fnum(value, which === "decode" ? 1 : 0));
      if (unitEl) { unitEl.hidden = false; }
    }
    setText(refs.speed.subEls[which], subText);
  }

  function updateSpeedCard(refs, pane, met) {
    var totals = (met && met.totals) || {};
    var live = (met && met.live) || {};
    // P1.5 telemetry parity (owner directive, 20 Dec). Native Strata's Speed
    // portlet (terminal/serve/web/app.js renderMonitor) keys on the worker's
    // own state: decode = live.tok_s while generating (app.js:649), prefill =
    // live.prefill_tok_s_mean for every non-idle state (app.js:652-653), and
    // the idle fallbacks are the token-weighted run averages from totals,
    // then the last request. The gateway's rolling-window aggregate is never
    // a substitute while the worker reports its own measurement; when it does
    // not, the gateway estimate fills in and its label says so.
    var rawState = String(live.state || (met && met.state) || "").toLowerCase();
    var generating = rawState === "generating" || rawState === "decode";
    var reading = rawState === "reading" || rawState === "prefill";
    // Native falls back for decode on everything but "generating" and for
    // prefill only on "idle". The gateway's normalised states map onto that:
    // "cached" is idle with a cache hit, "stale" keeps the last reported live
    // values (no fallback), and an unmapped or empty state follows native's
    // live branch (en dash when the worker reported nothing).
    var idle = rawState === "idle" || rawState === "cached"
      || (!generating && !reading && rawState !== "unloaded"
          && rawState !== "stale" && rawState !== "");
    var has = function (v) {
      return v !== null && v !== undefined && isFinite(v);
    };
    var natDec = has(live.tok_s) ? live.tok_s : null;
    var natPre = has(live.prefill_tok_s_mean) ? live.prefill_tok_s_mean : null;
    var last = met && met.last_request;
    var avgDecode = totals.decode_ms > 0
      && totals.output_tokens > Math.max(1, totals.requests || 0)
      ? totals.output_tokens / (totals.decode_ms / 1000) : null;
    var readTokens = (totals.prompt_tokens || 0) - (totals.reused || 0);
    var avgPrefill = totals.prompt_ms > 0 && readTokens > 0
      ? readTokens / (totals.prompt_ms / 1000) : null;
    var lastDecode = last && last.output_tokens > 1
      && isFinite(last.decode_tok_s) ? last.decode_tok_s : null;
    var lastPrefill = last && last.prompt_ms > 0
      ? Math.max(0, (last.prompt_tokens || 0) - (last.reused || 0))
        / (last.prompt_ms / 1000)
      : null;
    // Gateway estimates: the rolling five-second decode window and the
    // prompt-read rate. A zero prompt-read delta once prefill has finished is
    // bookkeeping noise (native's #8545 reasoning), not a measurement, so the
    // prefill estimate must be positive to be shown.
    var gateDec = generating && has(met.live_decode_tok_s)
      ? met.live_decode_tok_s : null;
    var gatePre = has(met.live_prefill_tok_s) && met.live_prefill_tok_s > 0
      ? met.live_prefill_tok_s : null;

    var speed = generating
      ? (natDec !== null ? natDec : gateDec)
      : avgDecode !== null ? avgDecode : lastDecode;
    setSpeedValue(refs, "decode", speed,
      generating
        ? (natDec !== null ? "Decode now"
           : gateDec !== null ? "Decode now \u00b7 gateway estimate"
           : "Decode now")
        : avgDecode !== null ? "Decode \u00b7 run average"
        : lastDecode !== null ? "Decode last request" : "Decode");

    var prefill = idle
      ? (avgPrefill !== null ? avgPrefill : lastPrefill)
      : (natPre !== null ? natPre : gatePre);
    // Native's label chain is independent of the value chain: reading and
    // generating name the live measurement, every other state names the run
    // average or the last request even when the live value is missing (an en
    // dash under that label is native's own behaviour).
    var preLabel = reading ? "Prefill now"
      : generating ? "Prefill this request"
      : avgPrefill !== null ? "Prefill \u00b7 run average"
      : last ? "Prefill last request" : "Prefill";
    if (!idle && prefill !== null && natPre === null && gatePre !== null) {
      preLabel += " \u00b7 gateway estimate";
    }
    setSpeedValue(refs, "prefill", prefill, preLabel);
    // Sparkline parity: the worker's own trend series (history.tok_s and
    // history.prefill_tok_s_mean, app.js:656-657), so the graph and the
    // displayed value are the same measurement.
    var series = (met && met.series) || {};
    setSpark(pane, "tok_s", series.tok_s, null);
    setSpark(pane, "prefill", series.prefill_tok_s_mean, null);
  }

  // Speed min/max (#4968 pattern): the slowest and fastest of the newest
  // SPEED_KEPT requests, keyed by request id so a repeated sample never
  // double-counts. A new totals window (a worker restart) starts afresh,
  // and switching workers resets the window.
  var SPEED_KEPT = 500;
  var speedWin = Object.create(null);
  var speedWinSince = null;
  var speedWinWorker = null;

  function prefillOf(r) {
    if (r.prompt_ms > 0 && r.prompt_tokens !== null
        && r.prompt_tokens !== undefined
        && r.prompt_tokens - (r.reused || 0) > 0) {
      return (r.prompt_tokens - (r.reused || 0)) / (r.prompt_ms / 1000);
    }
    return null;
  }

  function updateSpeedWindow(refs, met) {
    if (speedWinWorker !== selected) {
      speedWin = Object.create(null);
      speedWinWorker = selected;
      speedWinSince = null;
    }
    var totals = (met && met.totals) || {};
    var since = totals.since === undefined ? null : totals.since;
    if (speedWinSince !== since) {
      speedWin = Object.create(null);
      speedWinSince = since;
    }
    var list = (met && met.requests) || [];
    for (var i = 0; i < list.length; i++) {
      var r = list[i];
      if (r.id !== null && r.id !== undefined) { speedWin[String(r.id)] = r; }
    }
    var rows = [];
    for (var key in speedWin) { rows.push(speedWin[key]); }
    rows.sort(function (a, b) { return (a.time || 0) - (b.time || 0); });
    if (rows.length > SPEED_KEPT) { rows = rows.slice(-SPEED_KEPT); }
    speedWin = Object.create(null);
    for (var j = 0; j < rows.length; j++) {
      if (rows[j].id !== null && rows[j].id !== undefined) {
        speedWin[String(rows[j].id)] = rows[j];
      }
    }
    [["decode", 1], ["prefill", 0]].forEach(function (pair) {
      var which = pair[0];
      var get = which === "decode"
        ? function (r) { return r.decode_tok_s; } : prefillOf;
      var min = null, max = null, n = 0;
      for (var k = 0; k < rows.length; k++) {
        var v = get(rows[k]);
        if (v === null || v === undefined || !(v > 0)) { continue; }
        if (min === null || v < min) { min = v; }
        if (max === null || v > max) { max = v; }
        n += 1;
      }
      var el = refs.speed.rangeEls[which];
      setText(el, n
        ? "min " + fnum(min, pair[1]) + " \u00b7 max " + fnum(max, pair[1])
        : "");
      setAttr(el, "title", n
        ? "The slowest and the fastest of the last " + fnum(n)
          + " requests. The server keeps up to 500." : "");
    });
  }

  // P1.5 review: every card updates under its own guard, so one broken
  // measurement never suppresses the others. VRAM and RAM convert their raw
  // byte readings to binary GB before display (native app.js: the value in
  // GB with the total inline as "/ 24 GB"); the raw bytes remain in the
  // sparkline maxima and the percentage ratios.
  function updateHardwareCards(pane, refs, met) {
    var hw = (met && met.hardware) || {};
    var st = (met && met.hardware_static) || {};
    var series = (met && met.series) || {};
    var eng = (met && met.engine) || {};
    var missing = !!(met && met.metrics_missing);
    var note = missing ? "metrics unavailable"
      : isStale(met) ? "telemetry stale" : "";

    guard("gpu-load", refs.gpu.card, function () {
      setMetricValue(refs, "gpu", hw.gpu_util, 0, "%");
      setText(refs.gpu.sub, note || (st.gpu_name || ""));
      setSpark(pane, "gpu_util", series.gpu_util, 100);
    });

    var vramTotal = hw.gpu_mem_total;
    var vramHasTotal = vramTotal !== null && vramTotal !== undefined;
    guard("vram", refs.vram.card, function () {
      setMetricValue(refs, "vram", gbNum(hw.gpu_mem_used), 1,
        vramHasTotal ? "/ " + fnum(gbNum(vramTotal), 0) + " GB" : "GB");
      setText(refs.vram.sub, note
        || (eng.expert_slots ? fnum(eng.expert_slots) + " experts cached" : ""));
      setSpark(pane, "gpu_mem_used", series.gpu_mem_used, vramTotal || null);
    });

    guard("gpu-temp", refs.temp.card, function () {
      setMetricValue(refs, "temp", hw.gpu_temp, 0, "\u00b0C");
      setText(refs.temp.sub, note);
      setSpark(pane, "gpu_temp", series.gpu_temp, 100);
      setSparkTone(pane, "gpu_temp",
        hw.gpu_temp !== null && hw.gpu_temp > 85 ? "danger"
          : hw.gpu_temp !== null && hw.gpu_temp > 70 ? "amber" : "mint");
    });

    guard("power", refs.power.card, function () {
      setMetricValue(refs, "power", hw.gpu_power, 0, "W");
      setText(refs.power.sub,
        hw.gpu_power_limit === null || hw.gpu_power_limit === undefined
          ? note : "limit " + fnum(hw.gpu_power_limit, 0) + " W");
      setSpark(pane, "gpu_power", series.gpu_power, hw.gpu_power_limit || null);
    });

    guard("pcie", refs.pcie.card, function () {
      // PCIe: the trained link generation is the headline (native Strata);
      // the receive rate is the sub-line. A missing link shows an en dash.
      var pcieGen = hw.gpu_pcie_gen;
      var pcieWidth = hw.gpu_pcie_width;
      var hasGen = pcieGen !== null && pcieGen !== undefined;
      var hasWidth = pcieWidth !== null && pcieWidth !== undefined;
      if (!hasGen) {
        setText(refs.pcie.num, DASH);
        if (refs.pcie.unit) { refs.pcie.unit.hidden = true; }
      } else {
        setText(refs.pcie.num, "Gen" + pcieGen);
        if (refs.pcie.unit) {
          refs.pcie.unit.hidden = !hasWidth;
          if (hasWidth) { setText(refs.pcie.unit, "x" + pcieWidth); }
        }
      }
      var rxText = hw.gpu_pcie_rx_mb === null || hw.gpu_pcie_rx_mb === undefined
        ? ""
        : fnum(hw.gpu_pcie_rx_mb, hw.gpu_pcie_rx_mb < 10 ? 1 : 0) + " MB/s";
      var linkText = hasGen
        ? "PCIe Gen " + pcieGen + (hasWidth ? " \u00d7 " + pcieWidth : "")
        : "";
      setText(refs.pcie.sub,
        [linkText, rxText].filter(Boolean).join(" \u00b7 ")
        || note || (st.gpu_note || ""));
      setSpark(pane, "gpu_pcie_rx_mb", series.gpu_pcie_rx_mb, null);
    });

    guard("cpu", refs.cpu.card, function () {
      setMetricValue(refs, "cpu", hw.cpu, 0, "%");
      setText(refs.cpu.sub, note || (st.threads
        ? (st.cores ? st.cores + " cores \u00b7 " : "")
          + st.threads + " threads" : ""));
      setSpark(pane, "cpu", series.cpu, 100);
    });

    var ramTotal = hw.ram_total;
    var ramHasTotal = ramTotal !== null && ramTotal !== undefined;
    var ramPct = hw.ram_used !== null && hw.ram_used !== undefined
      && ramTotal ? (100 * hw.ram_used) / ramTotal : null;
    guard("system-ram", refs.ram.card, function () {
      setMetricValue(refs, "ram", gbNum(hw.ram_used), 1,
        ramHasTotal ? "/ " + fnum(gbNum(ramTotal), 0) + " GB" : "GB");
      setText(refs.ram.sub, note);
      setSpark(pane, "ram_used", series.ram_used, ramTotal || null);
      setSparkTone(pane, "ram_used",
        ramPct !== null && ramPct > 92 ? "danger" : "blue");
    });

    guard("disk", refs.disk.card, function () {
      setMetricValue(refs, "disk", hw.disk_read_mb, 1, "MB/s");
      setText(refs.disk.sub, note || (st.psutil === false ? "needs psutil" : ""));
      setSpark(pane, "disk_read_mb", series.disk_read_mb, null);
    });
  }

  function updateMetrics(pane, refs, met, srv) {
    guard("model", refs.model.card,
      function () { updateModelCard(refs, met, srv); });
    guard("speed", refs.speed.card,
      function () { updateSpeedCard(refs, pane, met); });
    updateHardwareCards(pane, refs, met);
  }
  // ---- context gauge (L06 / M04) --------------------------------------
  // Open-bottom segmented gauge: cached purple, newly read blue, answer
  // green, free charcoal. Center shows the percent and used/capacity; the
  // active phase's segment is highlighted. Experts, RAM and temperature bars
  // sit beneath it.
  function contextParts(met) {
    var live = (met && met.live) || {};
    var eng = (met && met.engine) || {};
    var capacity = eng.max_context || null;
    var P = live.prompt_tokens || 0;
    var reused = live.reused || 0;
    var generated = live.generated || 0;
    var cached = Math.min(reused, P);
    var read = 0;
    var phase = activeState((met && met.state) || live.phase);
    if (phase === "reading") {
      var promptRead = live.prompt_read;
      read = promptRead === null || promptRead === undefined
        ? 0 : Math.max(0, Math.min(promptRead - cached, P - cached));
    } else if (phase === "generating") {
      read = P - cached;
    } else {
      var last = met && met.last_request;
      if (last) {
        cached = Math.min(last.reused || 0, last.prompt_tokens || 0);
        read = Math.max(0, (last.prompt_tokens || 0) - cached);
        generated = last.output_tokens || 0;
      }
    }
    var answer = Math.max(0, generated);
    var occupied = cached + read + answer;
    var free = capacity === null ? null : Math.max(0, capacity - occupied);
    var pct = capacity ? (100 * occupied / capacity) : null;
    var activeSeg = phase === "reading" ? "read"
      : phase === "generating" ? "answer" : "cached";
    return { capacity: capacity, cached: cached, read: read, answer: answer,
             free: free, occupied: occupied, pct: pct, activeSeg: activeSeg };
  }

  // The gauge skeleton is built once; each poll rewrites only the arc
  // geometry attributes, the percent/sub text, the legend highlight, the
  // overflow notice and the three bars beneath.
  function barShell(key, label) {
    return '<div class="ctx-bar" data-bar="' + key + '">'
      + '<div class="bar-label"><span class="bar-name">' + label + "</span>"
      + '<span class="bar-val" data-bar-val></span></div>'
      + '<div class="bar-track"><div class="bar-fill" data-tone="mint"'
      + ' style="width: 0%"></div></div></div>';
  }

  function ctxShell() {
    // Literal dark-theme hex (the :root values above) as the no-CSS
    // fallback only: var() does not reliably resolve in SVG presentation
    // attributes (W3C SVG issue #1031), so the stylesheet rules
    // `.ctx-gauge circle[data-seg=...]` — not this attribute — carry the
    // themed colour for both themes, exactly as the legend swatches do.
    var segs = [["cached", "#a78bfa"], ["read", "#3aa9ff"],
                ["answer", "#34d399"], ["free", "#3a4048"]];
    var circles = segs.map(function (s) {
      return '<circle data-seg="' + s[0] + '" cx="50" cy="50" r="40"'
        + ' fill="none" stroke="' + s[1] + '" stroke-width="8"'
        + ' stroke-dasharray="0 251.33" stroke-dashoffset="0"'
        + ' transform="rotate(135 50 50)"/>';
    }).join("");
    var legend = [["cached", "Cached", "sw--cache"], ["read", "Reading",
      "sw--reading"], ["answer", "Answer", "sw--answer"],
      ["free", "Free", "sw--charcoal"]].map(function (row) {
      return '<span data-seg="' + row[0] + '"><span class="sw ' + row[2]
        + '"></span>' + row[1] + "</span>";
    }).join("");
    return '<div class="card ctx-card" data-ref="ctx-card">'
      + '<div class="card-title">Context fill</div>'
      + '<div class="ctx-gauge"><svg viewBox="0 0 100 100" role="img">'
      + circles + "</svg>"
      + '<div class="ctx-label"><div class="ctx-pct"></div>'
      + '<div class="ctx-sub"></div></div></div>'
      + '<div class="ctx-legend">' + legend + "</div>"
      + '<div class="ctx-overflow" hidden>Exceeds the context window</div>'
      + '<div class="ctx-bars">' + barShell("experts", "Experts")
      + barShell("ram", "System RAM")
      + barShell("temp", "GPU temperature") + "</div></div>";
  }

  function buildCtxRefs(pane) {
    var card = pane.querySelector('[data-ref="ctx-card"]');
    var circleEls = card.querySelectorAll("circle");
    var circles = {};
    for (var i = 0; i < circleEls.length; i++) {
      circles[circleEls[i].getAttribute("data-seg")] = circleEls[i];
    }
    var legendEls = card.querySelectorAll("[data-seg]");
    var legend = {};
    for (var j = 0; j < legendEls.length; j++) {
      if (legendEls[j].tagName === "SPAN") {
        legend[legendEls[j].getAttribute("data-seg")] = legendEls[j];
      }
    }
    var barEls = card.querySelectorAll(".ctx-bar");
    var bars = {};
    for (var b = 0; b < barEls.length; b++) {
      var key = barEls[b].getAttribute("data-bar");
      bars[key] = {
        card: barEls[b],
        name: barEls[b].querySelector(".bar-name"),
        val: barEls[b].querySelector(".bar-val"),
        fill: barEls[b].querySelector(".bar-fill"),
      };
    }
    return {
      card: card,
      circles: circles,
      legend: legend,
      pct: card.querySelector(".ctx-pct"),
      sub: card.querySelector(".ctx-sub"),
      overflow: card.querySelector(".ctx-overflow"),
      bars: bars,
    };
  }

  function updateContext(refs, met) {
    var parts = contextParts(met);
    var hw = (met && met.hardware) || {};
    var eng = (met && met.engine) || {};
    var st = (met && met.hardware_static) || {};
    var pctClass = parts.pct !== null && parts.pct > 95 ? " danger"
      : parts.pct !== null && parts.pct > 80 ? " warn" : "";
    setText(refs.pct, parts.pct === null ? DASH : fnum(parts.pct, 0) + "%");
    setCls(refs.pct, "ctx-pct" + pctClass);
    setText(refs.sub, parts.capacity === null
      ? "capacity unknown"
      : kfmt(parts.occupied) + " / " + kfmt(parts.capacity));
    // Cached purple, newly read blue, answer green, free charcoal; the
    // active phase's segment is highlighted.
    var r = 40, C = 2 * Math.PI * r, arc = 0.75 * C;
    var total = parts.occupied + (parts.free || 0);
    var segs = [["cached", parts.cached], ["read", parts.read],
                ["answer", parts.answer],
                ["free", parts.free === null ? 0 : parts.free]];
    var cum = 0;
    for (var i = 0; i < segs.length; i++) {
      var frac = total > 0 ? segs[i][1] / total : 0;
      var len = frac * arc;
      var el = refs.circles[segs[i][0]];
      if (!el) { continue; }
      setAttr(el, "stroke-width", segs[i][0] === parts.activeSeg ? "11" : "8");
      setAttr(el, "stroke-dasharray",
        len.toFixed(2) + " " + (C - len).toFixed(2));
      setAttr(el, "stroke-dashoffset", (-cum).toFixed(2));
      cum += len;
    }
    for (var key in refs.legend) {
      setCls(refs.legend[key], key === parts.activeSeg ? "is-now" : "");
    }
    setHidden(refs.overflow, !(parts.pct !== null && parts.pct > 100));
    // "Experts in VRAM" mirrors Strata's native Monitor row exactly:
    // text `fmt(expert_slots) · gb(expert_cache_mib) GB` and bar width
    // `min(100, 100 * cacheBytes / gpu_mem_total)` (terminal/serve/web/
    // app.js:750-751). The denominator is the live GPU total in bytes —
    // hardware_static.gpu_vram_total_mib is null on every real server, so
    // gating the fill on it left the bar inactive. The row renders whenever
    // the engine reports slots; without slots a raw-MiB fallback keeps the
    // old reading when a cache size is still reported.
    var slots = eng.expert_slots;
    var expertMib = eng.expert_cache_mib;
    var gpuTotal = hw.gpu_mem_total;
    var hasSlots = slots !== null && slots !== undefined && slots > 0;
    var hasCache = expertMib !== null && expertMib !== undefined;
    setHidden(refs.bars.experts.card, !hasSlots && !(hasCache && !!gpuTotal));
    if (hasSlots) {
      var cacheBytes = (hasCache ? expertMib : 0) * 1048576;
      setText(refs.bars.experts.name, "Experts in VRAM");
      setText(refs.bars.experts.val, fnum(slots, 0)
        + " \u00b7 " + gb(cacheBytes, 1) + " GB");
      setWidth(refs.bars.experts.fill,
        hasCache && gpuTotal
          ? Math.min(100, (100 * cacheBytes) / gpuTotal) : null);
      setAttr(refs.bars.experts.fill, "data-tone", "mint");
    } else if (hasCache && gpuTotal) {
      setText(refs.bars.experts.name, "Experts");
      setText(refs.bars.experts.val, fnum(expertMib, 0) + " MiB");
      setWidth(refs.bars.experts.fill,
        Math.min(100, (100 * expertMib * 1048576) / gpuTotal));
      setAttr(refs.bars.experts.fill, "data-tone", "mint");
    }
    var ramPct = hw.ram_used !== null && hw.ram_used !== undefined
      && hw.ram_total ? (100 * hw.ram_used) / hw.ram_total : null;
    // Native Strata shows "used / total GB" (terminal/serve/web/app.js:752
    // `gb(ram_used) / gb(ram_total, 0) GB`); keep the used-only form when the
    // total is unknown and the en dash when no reading exists.
    var ramUsedKnown = hw.ram_used !== null && hw.ram_used !== undefined;
    setText(refs.bars.ram.val,
      !ramUsedKnown ? DASH
        : hw.ram_total
          ? gb(hw.ram_used, 1) + " / " + gb(hw.ram_total, 0) + " GB"
          : gb(hw.ram_used, 1) + " GB");
    setWidth(refs.bars.ram.fill, ramPct);
    setAttr(refs.bars.ram.fill, "data-tone",
      ramPct !== null && ramPct > 92 ? "danger" : "mint");
    var hasTemp = hw.gpu_temp !== null && hw.gpu_temp !== undefined;
    setText(refs.bars.temp.val, hasTemp ? fnum(hw.gpu_temp, 0) + " \u00b0C" : DASH);
    setWidth(refs.bars.temp.fill, hasTemp ? hw.gpu_temp : null);
    setAttr(refs.bars.temp.fill, "data-tone",
      hasTemp && hw.gpu_temp > 85 ? "danger"
        : hasTemp && hw.gpu_temp > 70 ? "warn" : "mint");
  }
  // ---- recent requests (L06 / M05) ------------------------------------
  // Newest first, sticky header, default 12 rows, expansion to the retained
  // window; scroll, expansion and focus survive the 1 s refresh. Prefill is
  // derived, never read: 1000 * fresh / prompt_ms for positive fresh tokens.
  var showAllReq = false;

  function prefillRate(r) {
    var fresh = (r.prompt_tokens || 0) - (r.reused || 0);
    if (fresh > 0 && r.prompt_ms && r.prompt_ms > 0) {
      return 1000 * fresh / r.prompt_ms;
    }
    return null;
  }

  function durationS(r) {
    if (r.duration_s !== null && r.duration_s !== undefined) {
      return r.duration_s;
    }
    var ms = (r.prompt_ms || 0) + (r.decode_ms || 0);
    return ms > 0 ? ms / 1000 : null;
  }

  // The table skeleton is built once; rows are reconciled by stable request
  // id and their cells patched in place, so the scroll offset, the expansion
  // state and keyboard focus survive the 1 s refresh untouched.
  function reqShell() {
    return '<div class="card req-card" data-ref="req-card">'
      + '<div class="req-head"><div class="card-title">' + icon("clock")
      + 'Recent requests</div><div class="diag-actions">'
      + '<button type="button" class="diag-button" data-dialog-open="diag">'
      + icon("diagnostics") + "Request diagnostics</button>"
      + '<button type="button" class="diag-button" data-dialog-open="hist">'
      + icon("history") + "Sample History</button></div></div>"
      + '<div class="req-scroll" data-ref="req-scroll"><table'
      + ' class="req-table"><thead><tr><th>Time</th><th>Caller</th><th>Status</th>'
      + "<th>Prompt</th><th>Reused</th><th>Output</th>"
      + "<th>Prefill t/s</th><th>Decode t/s</th><th>VRAM hit rate</th>"
      + "<th>Duration</th></tr></thead>"
      + '<tbody data-ref="req-body"></tbody></table></div>'
      + '<div class="req-foot"><span class="muted" data-ref="req-count">'
      + '</span><button type="button" data-action="expand-req" hidden>'
      + "</button></div></div>";
  }

  function buildReqRefs(pane) {
    var card = pane.querySelector('[data-ref="req-card"]');
    return {
      card: card,
      scroll: card.querySelector('[data-ref="req-scroll"]'),
      body: card.querySelector('[data-ref="req-body"]'),
      count: card.querySelector('[data-ref="req-count"]'),
      expand: card.querySelector('[data-action="expand-req"]'),
      rows: Object.create(null),
      empty: null,
    };
  }

  function buildReqRow() {
    var tr = document.createElement("tr");
    var cells = [];
    for (var i = 0; i < 10; i++) {
      var td = document.createElement("td");
      if (i >= 3) { td.className = "num"; }
      tr.appendChild(td);
      cells.push(td);
    }
    // The status badge is built once with its row and patched in place every
    // poll (class + text only), so polling never rebuilds the table row and
    // a stale badge colour cannot survive: each update writes the full class.
    var badge = document.createElement("span");
    badge.className = "req-status";
    cells[2].appendChild(badge);
    return { root: tr, cells: cells, badge: badge };
  }

  // P1.5 status parity (owner directive): native Strata maps finish reasons to
  // human-readable badges (terminal/serve/web/app.js:767-771) — stop "Done",
  // length "Max tokens", cancel "Stopped", disconnect "Closed", error "Error",
  // timeout "Timeout". Done and Max tokens are neutral, the stopped family is
  // warning, Error is error. A missing reason renders an en dash; an unknown
  // reason renders as safely set text (never as markup). The raw reason stays
  // untouched in the API response and the diagnostics card.
  var FINISH_BADGE = {
    stop: ["", "Done"],
    length: ["", "Max tokens"],
    cancel: ["warn", "Stopped"],
    disconnect: ["warn", "Closed"],
    error: ["danger", "Error"],
    timeout: ["warn", "Timeout"],
  };

  function reqKey(r, i) {
    return r.id !== null && r.id !== undefined
      ? "id:" + r.id : "row:" + i + ":" + (r.time || 0);
  }

  function numText(v, digits) {
    return v === null || v === undefined ? DASH : fnum(v, digits);
  }

  function updateReqRow(row, r) {
    var pre = prefillRate(r);
    var dur = durationS(r);
    setText(row.cells[0], clock(r.time));
    // Only the gateway's safe logical caller projection reaches the browser;
    // upstream addresses, user agents and raw request ids are never relayed.
    var caller = r.caller || {};
    var callerText = caller.client || DASH;
    if (caller.thread) { callerText += " " + caller.thread; }
    setCls(row.cells[1], "caller");
    setText(row.cells[1], callerText);
    var mapped = r.finish === null || r.finish === undefined
      ? null : FINISH_BADGE[r.finish];
    var cls, text;
    if (mapped) {
      cls = mapped[0];
      text = mapped[1];
    } else {
      cls = "";
      text = r.finish === null || r.finish === undefined || r.finish === ""
        ? DASH : String(r.finish);
    }
    setCls(row.badge, "req-status" + (cls ? " req-status--" + cls : ""));
    setText(row.badge, text);
    setText(row.cells[3], numText(r.prompt_tokens, 0));
    setText(row.cells[4], numText(r.reused, 0));
    setText(row.cells[5], numText(r.output_tokens, 0));
    // Native precision (app.js:781): prefill is an integer, decode one
    // decimal; thousands grouping comes from fnum.
    setText(row.cells[6], pre === null ? DASH : fnum(pre, 0));
    setText(row.cells[7], numText(r.decode_tok_s, 1));
    var hit = r.hit_rate;
    if (hit !== null && hit !== undefined && isFinite(hit)) {
      hit = hit <= 1 ? hit * 100 : hit;
      setText(row.cells[8], fnum(hit, 1) + "%");
    } else {
      setText(row.cells[8], DASH);
    }
    setText(row.cells[9], dur === null ? DASH : fnum(dur, 1) + " s");
  }

  function updateReqCard(refs, met) {
    var list = ((met && met.requests) || []).slice();
    list.sort(function (a, b) { return (b.time || 0) - (a.time || 0); });
    var kept = (met && met.requests_kept) || list.length;
    var shown = showAllReq ? list : list.slice(0, 12);
    var seen = Object.create(null);
    for (var i = 0; i < shown.length; i++) {
      var key = reqKey(shown[i], i);
      seen[key] = true;
      var row = refs.rows[key];
      if (!row) { row = refs.rows[key] = buildReqRow(); }
      updateReqRow(row, shown[i]);
      refs.body.appendChild(row.root);   // moves, never rebuilds
    }
    for (var gone in refs.rows) {
      if (!seen[gone]) {
        if (refs.rows[gone].root.parentNode) {
          refs.rows[gone].root.parentNode.removeChild(refs.rows[gone].root);
        }
        delete refs.rows[gone];
      }
    }
    if (!shown.length && !refs.empty) {
      var tr = document.createElement("tr");
      var td = document.createElement("td");
      td.setAttribute("colspan", "10");
      td.textContent = "No requests recorded yet.";
      tr.appendChild(td);
      refs.empty = tr;
    }
    if (refs.empty) {
      setHidden(refs.empty, shown.length > 0);
      if (!shown.length && refs.empty.parentNode !== refs.body) {
        refs.body.appendChild(refs.empty);
      }
    }
    setText(refs.count, shown.length + " of " + kept + " requests");
    var expandable = list.length > shown.length || showAllReq;
    setHidden(refs.expand, !expandable);
    if (expandable) {
      setText(refs.expand, showAllReq ? "Show latest 12"
        : "Show all " + kept + " retained");
    }
  }
  // ---- summary cards (L07 / M05) --------------------------------------
  function cacheState(v) {
    if (v === null || v === undefined) { return DASH; }
    if (typeof v === "boolean") { return v ? "enabled" : "disabled"; }
    return String(v);
  }

  // Summary cards: fixed key/value rows built once, patched in place every
  // poll. Diagnostics and history live in modal dialogs so the dense monitor
  // view stays compact while their contents remain live.
  function kvShell(rows) {
    return rows.map(function (label) {
      return "<dt>" + esc(label) + "</dt><dd></dd>";
    }).join("");
  }

  function summariesShell() {
    return '<div class="summary-row">'
      + '<div class="card summary-card"><div class="card-title">'
      + 'Conversation cache</div><dl data-ref="cache-kv">'
      + kvShell(["State", "Last reuse", "Cumulative reuse",
                 "Requests reusing", "Restores / evictions"])
      + '</dl><div class="metric-sub" data-ref="cache-note"></div></div>'
      + '<div class="card summary-card"><div class="card-title">'
      + 'Session totals</div><dl data-ref="totals-kv">'
      + kvShell(["Since", "Requests", "Prompt tokens", "Reused tokens",
                  "Output tokens", "Prefill / decode time"])
      + "</dl></div></div>"
      + '<dialog class="rates-modal diag-modal" data-ref="diag-dialog"'
      + ' aria-labelledby="diag-dialog-title"><div class="modal-card">'
      + '<div class="modal-head"><span class="modal-title" id="diag-dialog-title">'
      + icon("diagnostics") + "Request diagnostics</span>"
      + '<button type="button" class="modal-close" data-dialog-close'
      + ' aria-label="Close request diagnostics">&#215;</button></div>'
      + '<div class="modal-body"><div class="inner" data-ref="diag-none" hidden>'
      + 'Last request: none</div><dl data-ref="diag-kv">'
      + kvShell(["Request", "Finish", "First token",
                  "Drafts offered / accepted"]) + "</dl></div>"
      + "</div></dialog>"
      + '<dialog class="rates-modal diag-modal" data-ref="hist-dialog"'
      + ' aria-labelledby="hist-dialog-title"><div class="modal-card">'
      + '<div class="modal-head"><span class="modal-title" id="hist-dialog-title">'
      + icon("history") + "Sample History</span>"
      + '<button type="button" class="modal-close" data-dialog-close'
      + ' aria-label="Close sample history">&#215;</button></div>'
      + '<div class="modal-body"><div class="table-wrap"><table><thead><tr>'
      + '<th>Time</th><th>State</th><th>Prompt</th><th>Generated</th></tr></thead>'
      + '<tbody data-ref="hist-body"></tbody></table></div></div>'
      + "</div></dialog>";
  }

  function kvRefs(card, key) {
    var dds = card.querySelector('[data-ref="' + key + '"]').querySelectorAll("dd");
    var map = Object.create(null);
    for (var i = 0; i < dds.length; i++) {
      map[i] = dds[i];
    }
    return map;
  }

  function buildSumRefs(pane) {
    var cacheCard = pane.querySelector(".summary-card");
    var totalsCard = pane.querySelectorAll(".summary-card")[1];
    var diag = pane.querySelector('[data-ref="diag-dialog"]');
    var hist = pane.querySelector('[data-ref="hist-dialog"]');
    var dialogFor = { diag: diag, hist: hist };
    pane.querySelectorAll("[data-dialog-open]").forEach(function (button) {
      button.addEventListener("click", function () {
        var key = button.getAttribute("data-dialog-open");
        var dialog = dialogFor[key];
        if (dialog && dialog.showModal) {
          navState[key] = true;
          navSave(navState);
          dialog.showModal();
        }
      });
    });
    [diag, hist].forEach(function (dialog) {
      dialog.querySelector("[data-dialog-close]").addEventListener("click",
        function () { dialog.close(); });
      dialog.addEventListener("close", function () {
        var key = dialog === diag ? "diag" : "hist";
        navState[key] = false;
        navSave(navState);
      });
      dialog.addEventListener("click", function (ev) {
        if (ev.target === dialog) { dialog.close(); }
      });
    });
    return {
      cacheCard: cacheCard,
      totalsCard: totalsCard,
      diag: diag,
      hist: hist,
      cacheVals: kvRefs(cacheCard, "cache-kv"),
      cacheNote: cacheCard.querySelector('[data-ref="cache-note"]'),
      totalsVals: kvRefs(totalsCard, "totals-kv"),
      diagNone: diag.querySelector('[data-ref="diag-none"]'),
      diagVals: kvRefs(diag, "diag-kv"),
      histBody: hist.querySelector('[data-ref="hist-body"]'),
      histRows: Object.create(null),
      // P1.5 nav persistence: re-open a persisted detail dialog, but only
      // from renderDetail AFTER it has mounted this skeleton and settled
      // the tab visibility. showModal() on a disconnected dialog throws
      // InvalidStateError (WHATWG HTML), and a dialog inside a hidden
      // container is never rendered while the rest of the page goes inert
      // (whatwg/html#12287) — so the restore waits for a visible pane and
      // runs every tick idempotently: open, explicitly closed and hidden
      // pane all no-op.
      restoreDialogs: function () {
        [[diag, "diag"], [hist, "hist"]].forEach(function (pair) {
          var dialog = pair[0];
          if (!dialog || !dialog.showModal) { return; }
          if (!navState[pair[1]] || dialog.open || pane.hidden) { return; }
          dialog.showModal();
        });
      },
      // Detaching a skeleton that still carries an open modal would strand
      // a dead dialog: the disconnected <dialog> keeps its open attribute
      // but leaves the top layer, so a later remount would claim to be open
      // while showing nothing. Close it on the way out — the close handler
      // clears the persisted flag.
      closeDialogs: function () {
        [diag, hist].forEach(function (dialog) {
          if (dialog && dialog.close) { dialog.close(); }
        });
      },
    };
  }

  function setNumText(el, value, format) {
    if (!el) { return; }
    if (value === null || value === undefined) { setText(el, DASH); return; }
    setText(el, format(value));
  }

  // P1.5 review: each summary section updates under its own guard, so one
  // broken section never suppresses the others.
  function updateSummaries(refs, met) {
    var cache = (met && met.conversation_cache) || {};
    var totals = (met && met.totals) || {};
    var note = met && met.metrics_missing ? "metrics unavailable"
      : isStale(met) ? "telemetry stale" : "";

    guard("conversation-cache", refs.cacheCard, function () {
      setText(refs.cacheVals[0], cacheState(cache.enabled));
      setText(refs.cacheVals[1], cache.last_at ? clock(cache.last_at) : "never");
      setNumText(refs.cacheVals[2], cache.reused_tokens, function (v) {
        return kfmt(v) + " tokens";
      });
      setNumText(refs.cacheVals[3], cache.requests_reused, function (v) {
        return v + " of " + (cache.requests === null || cache.requests === undefined
          ? DASH : cache.requests);
      });
      setNumText(refs.cacheVals[4], cache.restores, function (v) {
        return cache.evictions === null || cache.evictions === undefined
          ? DASH : v + " / " + cache.evictions;
      });
      setText(refs.cacheNote, note);
    });

    guard("session-totals", refs.totalsCard, function () {
      setText(refs.totalsVals[0], totals.since ? stamp(totals.since) : "never");
      setNumText(refs.totalsVals[1], totals.requests, function (v) {
        return String(v);
      });
      setNumText(refs.totalsVals[2], totals.prompt_tokens, kfmt);
      setNumText(refs.totalsVals[3], totals.reused, kfmt);
      setNumText(refs.totalsVals[4], totals.output_tokens, kfmt);
      setNumText(refs.totalsVals[5],
        totals.prompt_ms === null || totals.decode_ms === null
          ? null : totals.prompt_ms, function () {
          return fmt(totals.prompt_ms / 1000, 1) + " s / "
            + fmt(totals.decode_ms / 1000, 1) + " s";
        });
    });

    var last = met && met.last_request;
    guard("diagnostics", refs.diag, function () {
      setHidden(refs.diagNone, !!last);
      if (last) {
        setText(refs.diagVals[0], last.id || "?");
        setText(refs.diagVals[1], last.finish || "?");
        setNumText(refs.diagVals[2], last.first_token_s, function (v) {
          return fmt(v, 2) + " s";
        });
        setNumText(refs.diagVals[3], last.drafts_offered, function (v) {
          return v + " / " + last.drafts_accepted;
        });
      }
    });

    var history = (met && met.history) || [];
    guard("history", refs.hist, function () {
      var seen = Object.create(null);
      for (var i = 0; i < history.length; i++) {
        var h = history[i];
        var key = "h:" + (h.wall || 0) + ":" + (h.state || "");
        seen[key] = true;
        var row = refs.histRows[key];
        if (!row) {
          row = refs.histRows[key] = { root: document.createElement("tr") };
          var cells = [];
          for (var c = 0; c < 4; c++) {
            var td = document.createElement("td");
            if (c >= 2) { td.className = "num"; }
            row.root.appendChild(td);
            cells.push(td);
          }
          row.cells = cells;
        }
        setText(row.cells[0], clock(h.wall));
        setText(row.cells[1], h.state || "?");
        setText(row.cells[2], h.prompt_tokens === null
          || h.prompt_tokens === undefined ? DASH : String(h.prompt_tokens));
        setText(row.cells[3], h.generated === null
          || h.generated === undefined ? DASH : String(h.generated));
        refs.histBody.appendChild(row.root);   // moves, never rebuilds
      }
      for (var gone in refs.histRows) {
        if (!seen[gone]) {
          var node = refs.histRows[gone].root;
          if (node.parentNode) { node.parentNode.removeChild(node); }
          delete refs.histRows[gone];
        }
      }
    });
  }
  // ---- About tab (M06) --------------------------------------------------
  // Engine version, model, context, KV cache and residency, experts,
  // speculation, vision, GPU, CPU and RAM, plus copyable gateway connection
  // details that use the gateway's routable model ID and external URL
  // (including any mounted path prefix). Worker credentials are never shown.
  function gatewayBase() {
    var origin = (window.location && window.location.origin) || "";
    var path = (window.location && window.location.pathname) || "/";
    var idx = path.lastIndexOf("/");
    return origin + (idx > 0 ? path.slice(0, idx + 1) : "/");
  }

  // P1.5 silent updates: the About pane is built once per worker with a
  // fixed set of labelled rows; every poll patches the value cells in
  // place. The connection card keeps its input element, so focus and any
  // text selection inside it survive; only its value changes when the
  // routable model id changes.
  var ABOUT_LABELS = ["Engine version", "Model", "Context", "KV cache",
    "KV resident", "Expert slots", "Expert cache", "Speculation",
    "Drafting", "MTP max", "Lookup", "Vision in", "Vision out",
    "Conditional vectors", "GPU", "GPU note", "CPU", "System RAM"];

  // Same rendering as textOf but unescaped: setText assigns textContent.
  function rawText(v) {
    if (v === null || v === undefined) { return null; }
    if (typeof v === "boolean") { return v ? "yes" : "no"; }
    if (typeof v === "object") { return JSON.stringify(v); }
    return String(v);
  }

  function buildAboutPane(pane) {
    var dl = ABOUT_LABELS.map(function (label, i) {
      return "<dt>" + esc(label) + '</dt><dd data-ref="about-v-' + i + '"></dd>';
    }).join("");
    pane.innerHTML = '<div class="settings-grid"><div class="card">'
      + '<div class="card-title">Worker</div><dl>' + dl + "</dl></div>"
      + '<div class="card"><div class="card-title">Gateway connection</div>'
      + '<dl><dt>URL</dt><dd data-ref="about-url"></dd>'
      + '<dt>Model ID</dt><dd data-ref="about-model"></dd></dl>'
      + '<div class="field-row"><input type="text" readonly'
      + ' data-focus="conn-curl" data-ref="about-curl">'
      + '<button type="button" data-action="copy" data-focus="copy-btn">'
      + "Copy</button></div>"
      + '<div class="muted">The gateway key is read from gateway.json; it is '
      + "never shown here.</div></div></div>";
    var vals = {};
    for (var i = 0; i < ABOUT_LABELS.length; i++) {
      vals[i] = pane.querySelector('[data-ref="about-v-' + i + '"]');
    }
    return {
      vals: vals,
      url: pane.querySelector('[data-ref="about-url"]'),
      model: pane.querySelector('[data-ref="about-model"]'),
      curl: pane.querySelector('[data-ref="about-curl"]'),
    };
  }

  function updateAbout(cache, srv, met) {
    var refs = cache.about;
    var eng = (met && met.engine) || {};
    var st = (met && met.hardware_static) || {};
    var hw = (met && met.hardware) || {};
    var models = (srv && srv.models) || [];
    var values = [
      rawText(eng.version),
      rawText(eng.model),
      eng.max_context === null || eng.max_context === undefined
        ? null : kfmt(eng.max_context),
      rawText(eng.kv),
      rawText(eng.kv_resident),
      eng.expert_slots === null || eng.expert_slots === undefined
        ? null : String(eng.expert_slots),
      eng.expert_cache_mib === null || eng.expert_cache_mib === undefined
        ? null : eng.expert_cache_mib + " MiB",
      rawText(eng.spec),
      rawText(eng.drafting),
      rawText(eng.mtp_max),
      rawText(eng.lookup),
      rawText(eng.images),
      rawText(eng.gen),
      rawText(eng.cvec),
      st.gpu_name ? st.gpu_name + (st.gpu_count
        ? " (\u00d7" + st.gpu_count + ")" : "") : null,
      rawText(st.gpu_note),
      st.cpu_name ? st.cpu_name + (st.cores
        ? " (\u00d7" + st.cores + " cores"
          + (st.threads ? ", " + st.threads + " threads" : "") + ")" : "")
        : null,
      hw.ram_total ? (gb(hw.ram_total, 1) || DASH) + " GB" : null,
    ];
    for (var i = 0; i < values.length; i++) {
      setText(refs.vals[i],
        values[i] === null || values[i] === "" ? DASH : values[i]);
    }
    var modelId = models.length
      ? (models[0].readable_id || models[0].public_id
         || models[0].model_id) : null;
    var base = gatewayBase();
    setText(refs.url, base);
    setText(refs.model, modelId || DASH);
    // The JSON body uses single-quoted JS strings so the emitted script
    // carries no backslash escapes (Python consumes them once).
    var jsonBody = '{"model":"' + (modelId || "MODEL_ID")
      + '","messages":[{"role":"user","content":"hello"}]}';
    var curl = "curl -s " + base + "v1/chat/completions"
      + ' -H "Authorization: Bearer $GATEWAY_KEY"'
      + ' -H "Content-Type: application/json"'
      + " -d " + "'" + jsonBody + "'";
    if (refs.curl && refs.curl.value !== curl) { refs.curl.value = curl; }
  }
  // ---- Settings tab (M07/M08) -------------------------------------------
  // Shared defaults (subsequent requests) beside persisted configuration
  // (next model start). Unavailable, read-only and inherited values are
  // distinguished; one unavailable endpoint never disables the other group
  // or monitoring. Saves confirm before writing, send the current revision,
  // reject stale revisions and never restart the model.
  // P1.5 silent updates: settings revisions are tracked per worker and the
  // groups are loaded once on selection and after saves — never on the
  // monitoring tick — so typing in a field is never interrupted. Every DOM
  // lookup is scoped to the worker's own cached pane, so cached skeletons
  // of other workers cannot collide on ids.
  var settingsRevision = Object.create(null);   // worker -> {shared, config}
  // Changed-key writes (owner-approved fix): the worker's own values as last
  // loaded, so a save sends ONLY the fields the owner actually edited.
  // Untouched keys are omitted from the payload - never re-sent as null -
  // which is what keeps unrelated persisted model configuration intact.
  var settingsOriginal = Object.create(null);   // worker -> {settings, config}
  var settingsUndo = Object.create(null);       // worker -> {shared, config}
  var settingsPending = Object.create(null);    // worker -> confirmation state
  var settingsInFlight = Object.create(null);   // worker -> {settings, config}

  function draftKey(scope) { return scope === "config" ? "config" : "settings"; }
  function revKey(scope) { return scope === "config" ? "config" : "shared"; }

  function hasOwn(obj, key) {
    return !!obj && Object.prototype.hasOwnProperty.call(obj, key);
  }

  function origFor(name, scope) {
    settingsOriginal[name] = settingsOriginal[name]
      || { settings: {}, config: {} };
    return settingsOriginal[name][draftKey(scope)];
  }

  function undoFor(name, scope) {
    settingsUndo[name] = settingsUndo[name] || { shared: null, config: null };
    return settingsUndo[name][revKey(scope)];
  }

  function revsFor(name) {
    if (!settingsRevision[name]) {
      settingsRevision[name] = { shared: 0, config: 0 };
    }
    return settingsRevision[name];
  }

  function draftFor(name, scope) {
    settingsDraft[name] = settingsDraft[name]
      || { settings: {}, config: {} };
    return settingsDraft[name][draftKey(scope)];
  }

  function settingsSkeleton() {
    return '<div class="settings-grid">'
      + '<div class="card settings-group" data-scope="settings">'
      + '<div class="card-title">Shared '
      + 'defaults</div><div class="settings-note muted">Applied to '
      + "subsequent requests; no model restart.</div>"
      + '<div id="settings-shared">Loading\u2026</div></div>'
      + '<div class="card settings-group" data-scope="config">'
      + '<div class="card-title">Persisted '
      + 'configuration</div><div class="settings-note muted">Stored for '
      + "the next model start; the running model is not restarted.</div>"
      + '<div id="settings-config">Loading\u2026</div></div>'
      + '</div>'
      // The confirmation is a native modal dialog INSIDE the settings pane:
      // nested here, the delegated #detail click/input listeners still reach
      // its buttons and cache.root.querySelector still finds it, while the
      // native <dialog> provides the focus trap, top-layer stacking, Escape
      // (cancel event) and ::backdrop. The title span is static so
      // aria-labelledby never dangles after close; settingsConfirm() fills
      // its textContent and the body on open.
      + '<dialog class="rates-modal settings-write" id="settings-confirm"'
      + ' aria-labelledby="settings-confirm-title"'
      + ' aria-describedby="settings-confirm-note">'
      + '<div class="modal-card">'
      + '<div class="modal-head">'
      + '<span class="modal-title" id="settings-confirm-title"></span>'
      + '<button type="button" class="modal-close" data-action="cancel-write"'
      + ' aria-label="Close confirmation">&#215;</button></div>'
      + '<div class="modal-scroll" id="settings-confirm-body"></div>'
      + '</div></dialog>'
      + '<div class="msg" id="settings-msg"></div>';
  }

  function buildSettingsPane(pane) {
    pane.innerHTML = settingsSkeleton();
    return { pane: pane };
  }

  function settingsBox(cache, scope) {
    return cache.root.querySelector(
      scope === "config" ? "#settings-config" : "#settings-shared");
  }

  function unavailableGroup(cache, scope, message) {
    var box = settingsBox(cache, scope);
    if (box) { box.innerHTML = '<div class="msg err">' + esc(message) + "</div>"; }
  }

  function settingsMsg(cache, message, isError) {
    var box = cache.root.querySelector("#settings-msg");
    if (box) {
      box.textContent = message;
      box.className = "msg" + (isError ? " err" : " ok");
    }
  }

  // M07: each group loads on its own; a failed endpoint only marks its own
  // group unavailable and leaves monitoring and the other group working.
  function loadSettings(cache) {
    var name = cache.name;
    fetchJson("/admin/worker/settings?server=" + encodeURIComponent(name))
      .then(function (data) { renderSharedGroup(cache, data); })
      .catch(function () {
        unavailableGroup(cache, "settings", "Shared defaults unavailable");
      });
    fetchJson("/admin/worker/config?server=" + encodeURIComponent(name))
      .then(function (data) { renderConfigGroup(cache, data); })
      .catch(function () {
        unavailableGroup(cache, "config", "Persisted configuration unavailable");
      });
  }

  // One editable row. The CONTROL follows the declared metadata: native
  // choices win (the worker published them — options are never invented
  // when metadata exists), the reviewed enum list is the safety fallback, a
  // bool renders a true/false select, numbers get numeric inputs and names /
  // unknown kinds stay a safe text input the server validates. The Reset
  // button and the inherited/read-only tags keep their meaning: Reset
  // records an explicit clear (blank = inherit), never a submission.
  function fieldRow(key, value, draft, help, kind, readOnly, nativeChoices) {
    var inherited = value === null || value === undefined;
    var current = draft && hasOwn(draft, key) ? draft[key] : value;
    var shown = current === null || current === undefined ? "" : String(current);
    var isEnum = Array.isArray(kind);
    var source = Array.isArray(nativeChoices) && nativeChoices.length
      ? nativeChoices : (isEnum ? kind : null);
    var opts = null;
    if (source) {
      opts = [];
      for (var oi = 0; oi < source.length; oi++) {
        if (typeof source[oi] === "string" && source[oi] !== "") {
          opts.push(source[oi]);
        }
      }
      if (!opts.length) { opts = null; }
    }
    var isBool = !opts && kind === "bool";
    if (isBool) { opts = ["true", "false"]; }
    var kindAttr = isEnum ? "enum" : String(kind || "");
    var choicesAttr = opts ? opts.join(",") : "";
    var label = esc(key) + (inherited
      ? ' <span class="inherit-tag">inherited</span>' : "");
    if (readOnly) {
      label += ' <span class="inherit-tag">read-only</span>';
    }
    var common = ' data-field="' + attr(key) + '"'
      + ' data-kind="' + attr(kindAttr) + '"'
      + (choicesAttr ? ' data-choices="' + attr(choicesAttr) + '"' : "")
      + ' data-focus="f-' + attr(key) + '"';
    var control;
    if (opts) {
      // <select>: the blank first option carries the inherited/clear state.
      var blankLabel = inherited ? "inherited" : "(clear / inherit)";
      var picked = shown;
      // The worker holds a value outside the published options: show it
      // truthfully as an extra selected option, so an untouched field never
      // reads as blank and diffs to a false "clear".
      var extra = picked !== "" && opts.indexOf(picked) < 0;
      control = '<select' + common + (readOnly ? " disabled" : "") + ">"
        + '<option value=""' + (picked === "" ? " selected" : "") + ">"
        + esc(blankLabel) + "</option>";
      for (var i = 0; i < opts.length; i++) {
        control += '<option value="' + attr(opts[i]) + '"'
          + (picked === opts[i] ? " selected" : "") + ">"
          + esc(opts[i]) + "</option>";
      }
      if (extra) {
        control += '<option value="' + attr(picked) + '" selected>'
          + esc(picked) + "</option>";
      }
      control += "</select>";
    } else if (kind === "number" || kind === "integer") {
      // step=any keeps decimals for numbers; integers reject fractional
      // typing at the control (and coerceField still validates locally).
      control = '<input type="number"'
        + (kind === "integer" ? ' step="1"' : ' step="any"')
        + common + ' value="' + attr(shown) + '"'
        + (inherited ? ' placeholder="inherited"' : "")
        + (readOnly ? " disabled" : "") + ">";
    } else {
      // names (comma-separated), unknown and untyped kinds: a safe text
      // input; the server owns the final validation.
      control = '<input type="text"' + common + ' value="' + attr(shown) + '"'
        + (inherited ? ' placeholder="inherited"' : "")
        + (readOnly ? " disabled" : "") + ">";
    }
    return '<div class="field-row"><label title="' + attr(help || "") + '">'
      + label + "</label>" + control
      + '<button data-action="reset-field" data-field="' + attr(key) + '"'
      + ((inherited || readOnly) ? " disabled" : "") + ">Reset</button></div>";
  }

  // The shared group renders the REVIEWED vocabulary the gateway publishes, so
  // an empty defaults object still produces a complete, editable form (every
  // field tagged "inherited") instead of an empty group whose save button has
  // nothing to send.
  function renderSharedGroup(cache, data) {
    var box = settingsBox(cache, "settings");
    if (!box) { return; }
    revsFor(cache.name).shared = data.revision || 0;
    settingsUndo[cache.name] = settingsUndo[cache.name]
      || { shared: null, config: null };
    settingsUndo[cache.name].shared = data.undo || null;
    var fields = data.fields || {};
    var defaults = (fields.defaults && typeof fields.defaults === "object")
      ? fields.defaults : {};
    var vocab = Array.isArray(fields.vocabulary) ? fields.vocabulary : [];
    var draft = draftFor(cache.name, "settings");
    var original = origFor(cache.name, "settings");
    for (var stale in original) {
      if (hasOwn(original, stale)) { delete original[stale]; }
    }
    var order = [], kinds = {}, i, entry, key, kind;
    for (i = 0; i < vocab.length; i++) {
      entry = vocab[i];
      key = typeof entry === "string" ? entry
        : String((entry && entry.key) || "");
      if (!key || hasOwn(kinds, key)) { continue; }
      kind = (entry && typeof entry === "object") ? entry.kind : "";
      order.push(key);
      kinds[key] = kind;
      original[key] = hasOwn(defaults, key) ? defaults[key] : null;
    }
    // A default the worker reports that is NOT in the reviewed vocabulary is
    // shown read-only: the gateway refuses to write it (422 "unknown field"),
    // so offering an edit that cannot succeed would only look like a failure.
    var extras = [];
    for (var reported in defaults) {
      if (hasOwn(defaults, reported) && !hasOwn(kinds, reported)) {
        extras.push(reported);
      }
    }
    extras.sort();
    var rows = "";
    for (i = 0; i < order.length; i++) {
      rows += fieldRow(order[i], original[order[i]], draft, "", kinds[order[i]],
                       false);
    }
    for (i = 0; i < extras.length; i++) {
      original[extras[i]] = defaults[extras[i]];
      rows += fieldRow(extras[i], defaults[extras[i]], draft, "", "", true);
    }
    if (!order.length && !extras.length) {
      rows = '<div class="muted">The worker reported no shared defaults.'
        + "</div>";
    }
    var canUndo = !!data.undo;
    box.innerHTML = rows + '<div class="settings-foot">'
      + '<button data-action="save" data-scope="settings">Apply to '
      + "requests</button>"
      + '<button data-action="rollback" data-scope="settings"'
      + (canUndo ? "" : " disabled") + ">Undo last save</button>"
      + "</div>";
  }
  function renderConfigGroup(cache, data) {
    var box = settingsBox(cache, "config");
    if (!box) { return; }
    revsFor(cache.name).config = data.revision || 0;
    settingsUndo[cache.name] = settingsUndo[cache.name]
      || { shared: null, config: null };
    settingsUndo[cache.name].config = data.undo || null;
    var fields = data.fields || {};
    var keys = Array.isArray(fields.keys) ? fields.keys : [];
    var draft = draftFor(cache.name, "config");
    var original = origFor(cache.name, "config");
    for (var stale in original) {
      if (hasOwn(original, stale)) { delete original[stale]; }
    }
    var rows = "", seen = {}, i;
    for (i = 0; i < keys.length; i++) {
      // The worker publishes each persisted key as {key, value, help, kind,
      // choices?} (runconfig.view); the gateway retypes the reviewed ones with
      // the kind it will validate by. A blank input means "leave unchanged";
      // only an explicit Reset clears a value the worker actually holds.
      var entry = keys[i];
      var key = typeof entry === "string"
        ? entry : String((entry && entry.key) || "");
      if (!key || hasOwn(seen, key)) { continue; }
      seen[key] = 1;
      var value = typeof entry === "string" || !entry
        ? null : (entry.value === undefined || entry.value === null
          ? null : entry.value);
      var help = typeof entry === "string"
        ? "" : String((entry && entry.help) || "");
      var kind = typeof entry === "string" ? "" : ((entry && entry.kind) || "");
      // Native options (sanitized by the gateway's _shape) win over the
      // reviewed enum fallback inside fieldRow.
      var choices = typeof entry === "string" || !entry
        || !Array.isArray(entry.choices) ? null : entry.choices;
      original[key] = value;
      rows += fieldRow(key, value, draft, help, kind, false, choices);
    }
    if (!rows) {
      rows = '<div class="muted">The worker reported no persisted keys.'
        + "</div>";
    }
    var note = fields.note
      ? '<div class="settings-note muted">' + esc(fields.note) + "</div>" : "";
    box.innerHTML = note + rows + '<div class="settings-foot">'
      + '<button data-action="save" data-scope="config">Save for next '
      + "start</button></div>";
  }

  // ---- value coercion and changed-key collection --------------------------
  // A text field is always a STRING on the wire: coerce it to the declared
  // kind before comparing, so a numeric default is never re-sent just because
  // the form stringified it. Anything that does not parse into the declared
  // kind is reported locally and never sent (the server validates again).
  function coerceField(kind, choices, raw) {
    var text = String(raw).trim();
    // A boolean control owns its vocabulary: the true/false select must
    // send a real BOOLEAN, never the option's text — so this branch runs
    // before the choices check even when native choices are published.
    if (kind === "bool") {
      if (text === "") { return { ok: true, value: null }; }
      var lower = text.toLowerCase();
      if (lower === "true" || lower === "1") { return { ok: true, value: true }; }
      if (lower === "false" || lower === "0") {
        return { ok: true, value: false };
      }
      return { ok: false, message: "expected true or false" };
    }
    if (choices && choices.length) {
      if (choices.indexOf(text) < 0) {
        return { ok: false, message: "expected one of " + choices.join(", ") };
      }
      // A select over numbers still sends a NUMBER (native metadata chose
      // the options, not the type); plain string options stay strings.
      if (kind === "number" || kind === "integer") {
        var picked = Number(text);
        if (!isFinite(picked)) {
          return { ok: false,
                   message: kind === "integer" ? "expected an integer"
                                               : "expected a number" };
        }
        if (kind === "integer" && Math.floor(picked) !== picked) {
          return { ok: false, message: "expected an integer" };
        }
        return { ok: true, value: picked };
      }
      return { ok: true, value: text };
    }
    if (kind === "number" || kind === "integer") {
      if (text === "") { return { ok: true, value: null }; }
      var n = Number(text);
      if (!isFinite(n)) {
        return { ok: false,
                 message: kind === "integer" ? "expected an integer"
                                             : "expected a number" };
      }
      if (kind === "integer" && Math.floor(n) !== n) {
        return { ok: false, message: "expected an integer" };
      }
      return { ok: true, value: n };
    }
    if (kind === "names") {
      if (text === "") { return { ok: true, value: null }; }
      return { ok: true, value: text.split(",").map(function (part) {
        return part.trim();
      }).filter(function (part) { return part !== ""; }) };
    }
    // Unknown/unpublished kind: pass the text through untouched; the server
    // owns the final validation for it.
    return { ok: true, value: raw === "" ? null : raw };
  }

  function displayOf(value) {
    return value === null || value === undefined ? "" : String(value);
  }

  function sameValue(a, b) {
    if (Array.isArray(a) || Array.isArray(b)) {
      return JSON.stringify(Array.isArray(a) ? a : null)
        === JSON.stringify(Array.isArray(b) ? b : null);
    }
    return a === b;
  }

  // The worker's own value reduced to the shape a coercion produces, so a
  // re-typed "0.7" over 0.7 is NOT counted as a change.
  function canonical(kind, choices, value) {
    if (value === null || value === undefined) { return null; }
    if (typeof value === "string") {
      var coerced = coerceField(kind, choices, value);
      return coerced.ok ? coerced.value : value;
    }
    return value;
  }

  // What may be picked in this control. A <select>'s option values are the
  // authority (the blank "" option is the clear state, not a choice); a
  // text/number input keeps the comma-separated data-choices attribute.
  function choicesOf(el) {
    if (el.tagName === "SELECT") {
      var out = [];
      var opts = el.querySelectorAll("option");
      for (var i = 0; i < opts.length; i++) {
        var v = opts[i].getAttribute("value");
        if (v) { out.push(v); }
      }
      return out.length ? out : null;
    }
    var attrText = el.getAttribute("data-choices") || "";
    return attrText ? attrText.split(",") : null;
  }

  // Only fields the owner actually edited are returned. A blank input where
  // the worker HOLDS a value is an explicit clear (null); a blank where it
  // holds nothing is simply untouched and is OMITTED from the payload. That is
  // what stops a save from clearing unrelated persisted model configuration.
  function collectChanges(cache, scope) {
    var box = settingsBox(cache, draftKey(scope));
    // Both control types are collected: the Reset BUTTON also carries
    // data-field (it names the field to clear) and must never be read as a
    // value, so only real <input>/<select> elements are read — via two
    // queries, because a comma selector is not portable to the dashboard's
    // own selector engine.
    var fields = [];
    if (box && box.querySelectorAll) {
      var inputs = box.querySelectorAll("input[data-field]");
      var selects = box.querySelectorAll("select[data-field]");
      var fi;
      for (fi = 0; fi < inputs.length; fi++) { fields.push(inputs[fi]); }
      for (fi = 0; fi < selects.length; fi++) { fields.push(selects[fi]); }
    }
    var original = origFor(cache.name, scope);
    var changes = {}, summary = [], invalid = [];
    for (var i = 0; i < fields.length; i++) {
      var input = fields[i];
      if (input.disabled
          || (input.hasAttribute && input.hasAttribute("disabled"))) {
        continue;                       // read-only row: never submitted
      }
      var key = input.getAttribute("data-field");
      if (!key) { continue; }
      var kind = input.getAttribute("data-kind") || "";
      // A number input whose raw text does not parse reports value "" with
      // validity.badInput (the browser's value sanitization): that is
      // INVALID input to reject locally — never an implicit clear.
      if (input.validity && input.validity.badInput) {
        invalid.push({ key: key,
                       message: kind === "integer" ? "expected an integer"
                                                   : "expected a number" });
        continue;
      }
      var choices = choicesOf(input);
      var raw = String(input.value === null || input.value === undefined
        ? "" : input.value);
      var held = hasOwn(original, key) ? original[key] : null;
      var before = canonical(kind, choices, held);
      if (raw === displayOf(held)) {
        continue;                       // untouched: omitted from the payload
      }
      var after;
      if (raw.trim() === "") {
        after = null;                   // explicit Reset / clear
      } else {
        var coerced = coerceField(kind, choices, raw);
        if (!coerced.ok) {
          invalid.push({ key: key, message: coerced.message });
          continue;
        }
        after = coerced.value;
      }
      if (sameValue(after, before)) { continue; }   // no effective change
      changes[key] = after;
      summary.push({ key: key, from: before, to: after });
    }
    return { changes: changes, summary: summary, invalid: invalid };
  }

  function fmtValue(value) {
    if (value === null || value === undefined) { return "(clear / inherit)"; }
    if (Array.isArray(value)) { return value.join(", "); }
    if (typeof value === "boolean") { return value ? "true" : "false"; }
    return String(value);
  }

  // The button that opened the confirmation dialog, so closing it (Confirm,
  // Cancel, Escape, backdrop, X) always returns focus to where the owner was.
  var settingsWriteFocus = null;

  // Explicit confirmation before any write: a native modal dialog kept
  // inside the settings pane. It names the worker, the scope, every changed
  // key with its old and new value, and the lifetime effect of this
  // particular scope (subsequent requests vs. next model start). The native
  // <dialog> supplies the focus trap, top-layer stacking and ::backdrop;
  // Escape arrives as the cancel event. NOTHING is sent before Confirm —
  // every cancel path only closes and keeps the drafts untouched.
  function settingsConfirm(cache, pending) {
    var dialog = cache.root.querySelector("#settings-confirm");
    if (!dialog) { return; }
    if (!dialog._writeWired) {
      dialog._writeWired = true;
      // Key off the worker NAME, which is stable even if the cache object
      // is rebuilt while the dialog exists.
      var name = cache.name;
      var cancelPending = function () {
        settingsPending[name] = null;
        if (dialog.open) { dialog.close(); }
      };
      dialog.addEventListener("cancel", function () {
        // Escape: the browser's own dialog cancel — no write, drafts kept.
        cancelPending();
      });
      dialog.addEventListener("close", function () {
        document.body.classList.remove("modal-open");
        if (settingsWriteFocus && settingsWriteFocus.focus) {
          settingsWriteFocus.focus();
        }
        settingsWriteFocus = null;
      });
      dialog.addEventListener("click", function (ev) {
        // Backdrop click (target === dialog element) cancels exactly like
        // Cancel: the card fills the dialog box, so inner clicks never match.
        if (ev.target === dialog) { cancelPending(); }
      });
    }
    if (!pending) {
      if (dialog.open) { dialog.close(); }
      return;
    }
    var isConfig = pending.scope === "config";
    var lifetime = isConfig
      ? "Stored in this worker's model configuration and applied at the NEXT "
        + "model start. The running model is not restarted, and model "
        + "configuration not listed below is left exactly as it is."
      : "Applied to subsequent requests on this worker. No model restart, and "
        + "persisted model configuration is not touched.";
    var title = pending.mode === "rollback" ? "Undo last save"
      : (isConfig ? "Save for next start" : "Apply to request");
    var rows = "";
    for (var i = 0; i < pending.summary.length; i++) {
      var change = pending.summary[i];
      rows += "<li>" + esc(change.key) + ": " + esc(fmtValue(change.from))
        + " \u2192 " + esc(fmtValue(change.to)) + "</li>";
    }
    var titleEl = dialog.querySelector("#settings-confirm-title");
    var body = dialog.querySelector("#settings-confirm-body");
    if (!titleEl || !body) { return; }
    // textContent, not HTML: the worker name is data, never markup.
    titleEl.textContent = title + " \u00b7 " + cache.name + " \u00b7 "
      + (isConfig ? "persisted model configuration" : "shared defaults");
    body.innerHTML = '<div class="confirm-note" id="settings-confirm-note">'
      + esc(lifetime) + "</div>"
      + '<ul class="confirm-changes">' + rows + "</ul>"
      + '<div class="settings-foot">'
      + '<button data-action="confirm-write">'
      + (pending.mode === "rollback" ? "Undo changes" : "Confirm write")
      + "</button>"
      + '<button data-action="cancel-write">Cancel</button></div>';
    if (!dialog.open) {
      dialog.showModal();
      document.body.classList.add("modal-open");
    }
    // Keyboard accessibility: focus lands on the action that writes.
    var confirmBtn = body.querySelector('[data-action="confirm-write"]');
    if (confirmBtn && confirmBtn.focus) { confirmBtn.focus(); }
  }

  function settingsBusy(cache, scope) {
    var state = settingsInFlight[cache.name];
    return !!(state && state[draftKey(scope)]);
  }

  function setSettingsBusy(cache, scope, busy) {
    var key = draftKey(scope);
    var state = settingsInFlight[cache.name]
      || (settingsInFlight[cache.name] = { settings: false, config: false });
    state[key] = busy;
    var box = settingsBox(cache, key);
    if (!box || !box.querySelectorAll) { return; }
    // Two separate queries: a comma selector would work in a browser but is
    // not portable to the dashboard's own selector engine (and this makes the
    // busy state observable in the harness exactly as a browser would).
    var lists = [box.querySelectorAll('[data-action="save"]'),
                 box.querySelectorAll('[data-action="rollback"]')];
    for (var li = 0; li < lists.length; li++) {
      var buttons = lists[li];
      for (var i = 0; i < buttons.length; i++) {
        var isSave = buttons[i].getAttribute("data-action") === "save";
        if (busy) {
          buttons[i].setAttribute("disabled", "disabled");
        } else if (isSave) {
          buttons[i].removeAttribute("disabled");
        }
        // The undo button is restored by the reload that follows every write.
      }
    }
  }

  // Status AND body travel back together: a non-JSON answer (an HTML error
  // page, an expired-session page) must never be mistaken for a confirmed
  // write, and a rejected fetch means an UNCERTAIN outcome that is never
  // replayed automatically.
  function settingsPost(cache, scope, body) {
    return fetch(
      "/admin/worker/" + scope + "?server=" + encodeURIComponent(cache.name), {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json",
                   "X-Strata-Confirm": "worker-settings" },
        body: JSON.stringify(body),
      }).then(function (resp) {
        return resp.json().then(
          function (parsed) {
            return { status: resp.status, body: parsed, json: true };
          },
          function () {
            return { status: resp.status, body: null, json: false };
          });
      }, function () {
        return { network: true };
      });
  }

  function reportSettingsResult(cache, scope, out) {
    if (out && out.network) {
      // Uncertain: never reported as success, never auto-replayed.
      settingsMsg(cache, "save failed (network) \u2014 the write may or may "
        + "not have applied; reload and verify before retrying.", true);
      loadSettings(cache);
      return;
    }
    if (out && out.status === 401) {
      settingsMsg(cache, "session expired \u2014 sign in again to continue.",
        true);
      window.location.replace("/admin/unlock");
      return;
    }
    if (!out || !out.json || !out.body || typeof out.body !== "object") {
      settingsMsg(cache, "unexpected response (HTTP "
        + (out && out.status !== undefined ? out.status : "?")
        + ") \u2014 nothing was confirmed; reload and verify.", true);
      loadSettings(cache);
      return;
    }
    var err = out.body.error;
    if (err || out.status >= 400) {
      var extra = err && err.problems && err.problems.length
        ? " (" + err.problems.map(function (p) {
            return p.key ? p.key + ": " + p.message : p.message;
          }).join("; ") + ")"
        : "";
      settingsMsg(cache, "error: "
        + (err ? (err.message || err.code || "?") : ("HTTP " + out.status))
        + extra, true);
      // Every refused write resyncs the revision from the worker, so a stale
      // browser can never wedge itself into a permanent 409.
      loadSettings(cache);
      return;
    }
    var rev = out.body.revision;
    if (typeof rev !== "number" || out.body.scope !== scope) {
      settingsMsg(cache, "malformed success response \u2014 nothing was "
        + "confirmed; reload and verify.", true);
      loadSettings(cache);
      return;
    }
    revsFor(cache.name)[revKey(scope)] = rev;
    var draft = settingsDraft[cache.name];
    if (draft) { draft[draftKey(scope)] = {}; }   // only THIS scope retires
    settingsMsg(cache, "saved revision " + rev
      + (out.body.changed && out.body.changed.length
        ? ": " + out.body.changed.join(", ") : ""), false);
    loadSettings(cache);                // refresh both groups from the worker
  }

  function saveSettings(cache, scope, trigger) {
    if (settingsBusy(cache, scope)) { return; }
    var out = collectChanges(cache, scope);
    if (out.invalid.length) {
      settingsMsg(cache, "invalid value" + (out.invalid.length > 1 ? "s" : "")
        + ": " + out.invalid.map(function (p) {
            return p.key + ": " + p.message;
          }).join("; "), true);
      return;
    }
    if (!Object.keys(out.changes).length) {
      settingsMsg(cache, "nothing to save", true);
      return;
    }
    settingsPending[cache.name] = { scope: scope, mode: "save",
                                    changes: out.changes,
                                    summary: out.summary };
    // Focus returns to this exact button when the dialog closes.
    settingsWriteFocus = trigger || settingsWriteFocus;
    settingsConfirm(cache, settingsPending[cache.name]);
  }

  function rollbackSettings(cache, scope, trigger) {
    if (settingsBusy(cache, scope)) { return; }
    var undo = undoFor(cache.name, scope);
    var values = (undo && undo.values) || {};
    var original = origFor(cache.name, scope);
    var summary = [];
    for (var key in values) {
      if (!hasOwn(values, key)) { continue; }
      summary.push({ key: key,
                     from: canonical("", null,
                       hasOwn(original, key) ? original[key] : null),
                     to: canonical("", null, values[key]) });
    }
    if (!summary.length) {
      settingsMsg(cache, "no earlier save to undo", true);
      return;
    }
    settingsPending[cache.name] = { scope: scope, mode: "rollback",
                                    summary: summary };
    settingsWriteFocus = trigger || settingsWriteFocus;
    settingsConfirm(cache, settingsPending[cache.name]);
  }

  // The only function that actually writes: reached from the confirmation
  // panel, never directly from a click on Save.
  function performSettingsWrite(cache, scope) {
    var pending = settingsPending[cache.name];
    if (!pending || pending.scope !== scope || settingsBusy(cache, scope)) {
      return;
    }
    settingsPending[cache.name] = null;
    settingsConfirm(cache, null);
    var revision = revsFor(cache.name)[revKey(scope)];
    var body = pending.mode === "rollback"
      ? { confirm: true, revision: revision, rollback: true }
      : { confirm: true, revision: revision, changes: pending.changes };
    setSettingsBusy(cache, scope, true);
    settingsPost(cache, scope, body).then(function (out) {
      setSettingsBusy(cache, scope, false);
      reportSettingsResult(cache, scope, out);
    }, function () {
      setSettingsBusy(cache, scope, false);
      reportSettingsResult(cache, scope, { network: true });
    });
  }
  // ---- polling (L01 / M09) ---------------------------------------------
  // One shared upstream sample per worker per second feeds every viewer; the
  // page re-polls every second and retries on failure. A failed initial load
  // replaces "Loading..." with a visible error; after the first success a
  // failed poll only marks the meta line while polling continues.
  // P1.5 review: classify what a failed poll actually was. A network
  // failure, an HTTP status, an expired session, an invalid JSON body and an
  // unusable payload are different states; the meta line names the category.
  function classifyFetch(err) {
    var msg = (err && err.message) || String(err);
    if (msg === "unauthorized") { return "session expired"; }
    if (msg === "timeout") { return "timed out"; }      // R3: hung request
    if (msg.indexOf("HTTP ") === 0) { return msg; }
    if (err && err.name === "SyntaxError") { return "invalid JSON"; }
    return "network";
  }

  // ---- R3 (P1): self-paced polling loop ---------------------------------
  // Exactly one cycle is active at a time and the next is scheduled only
  // after the current one settles (success OR failure), so a slow response
  // renders on its own cadence instead of being dropped by the seq guard.
  // A hung request is bounded by TICK_TIMEOUT_MS and aborted when the
  // deadline wins; a 429 Retry-After backs the loop off as the server asks.
  function parseRetryAfter(value) {
    var ms = isFinite(value) ? Number(value) * 1000 : Date.parse(value) - Date.now();
    return ms > 0 ? Math.min(ms, 2147483647) : 0;
  }

  function abortInFlight() {
    for (var i = 0; i < tickCtrls.length; i++) {
      try { tickCtrls[i].abort(); } catch (err) { /* already settled */ }
    }
    tickCtrls = [];
  }

  function raceDeadline(promise, ms, onTimeout) {
    // Bound ``promise``: if it has not settled within ``ms`` the deadline
    // wins FIRST (so a hung request classifies as "timed out", never as a
    // bare abort) and ``onTimeout`` then cancels the underlying request.
    // The loser's late settlement is absorbed — the loop never waits forever.
    var timer = null;
    var guard = new Promise(function (resolve, reject) {
      timer = setTimeout(function () {
        reject(new Error("timeout"));
        if (onTimeout) { onTimeout(); }
      }, ms);
    });
    return Promise.race([promise, guard]).then(
      function (value) { clearTimeout(timer); return value; },
      function (err) { clearTimeout(timer); throw err; });
  }

  function scheduleNextTick(delayMs) {
    if (tickTimer !== null) { clearTimeout(tickTimer); }
    tickTimer = setTimeout(function () {
      tickTimer = null;
      tick();
    }, delayMs);
  }

  function finishCycle() {
    // The cycle settled — release its bound and schedule exactly one next
    // cycle (a server-requested Retry-After backoff wins over the cadence).
    tickInFlight = false;
    tickCtrls = [];
    var delay = tickRetryAfterMs > 0 ? tickRetryAfterMs : POLL_INTERVAL_MS;
    tickRetryAfterMs = 0;
    if (!pageHidden) { scheduleNextTick(delay); }
  }

  function tick() {
    // P1.7 follow-up: anonymous visitors render from the sanitized public
    // snapshot — one request per tick, no admin endpoints, no redirect ever.
    if (PUBLIC_MODE) { tickPublic(); return; }
    // R3: exactly one active cycle — a re-entrant call never starts a
    // second loop while the current one is in flight (no duplicate loops).
    if (tickInFlight) { return; }
    tickInFlight = true;
    // Review P1.5: prevent overlapping/out-of-order updates — a stale cycle
    // that finishes after a newer one is dropped, never applied over it.
    var seq = ++tickSeq;
    function newCtrl() {
      if (typeof AbortController !== "function") { return null; }
      var c = new AbortController();
      tickCtrls.push(c);
      return c;
    }
    function load(url) {
      var c = newCtrl();
      var init = c ? { signal: c.signal } : null;
      // R3: bound EACH request on its own deadline — a hung one becomes a
      // classified poll failure ("timed out") and is aborted individually;
      // the others keep their results.
      return raceDeadline(fetchJson(url, init), TICK_TIMEOUT_MS,
                          function () {
                            if (c) { try { c.abort(); } catch (err) {} }
                          }).then(
        function (data) { return { ok: true, data: data }; },
        function (err) {
          return { ok: false, kind: classifyFetch(err),
                   retryAfter: err && err.retryAfter };
        });
    }
    var pConfig = load("/admin/config");
    var pServers = load("/admin/servers");
    var pMetrics = load("/admin/metrics");
    Promise.all([pConfig, pServers, pMetrics]).then(function (rs) {
      if (seq !== tickSeq) { return; }
      var cfgR = rs[0], srvR = rs[1], metR = rs[2];
      var labels = [];       // per-endpoint failure descriptions
      var cats = [];         // their categories
      if (!cfgR.ok) { labels.push("config " + cfgR.kind); cats.push(cfgR.kind); }
      if (!srvR.ok) { labels.push("servers " + srvR.kind); cats.push(srvR.kind); }
      if (!metR.ok) { labels.push("metrics " + metR.kind); cats.push(metR.kind); }
      if (metR.ok && (!metR.data || typeof metR.data !== "object")) {
        labels.push("metrics invalid payload"); cats.push("invalid payload");
      }
      var uniq = [];
      for (var ci = 0; ci < cats.length; ci++) {
        if (uniq.indexOf(cats[ci]) < 0) { uniq.push(cats[ci]); }
      }
      // R3: honor a server-requested backoff (429 Retry-After) — the next
      // cycle waits as long as the server asked; the longest wins.
      var backoff = 0;
      if (cfgR.retryAfter) { backoff = Math.max(backoff, parseRetryAfter(cfgR.retryAfter)); }
      if (srvR.retryAfter) { backoff = Math.max(backoff, parseRetryAfter(srvR.retryAfter)); }
      if (metR.retryAfter) { backoff = Math.max(backoff, parseRetryAfter(metR.retryAfter)); }
      if (backoff > 0) { tickRetryAfterMs = backoff; }
      pollError = labels.length > 0;
      // A single shared category is stated once; mixed failures are itemised
      // per endpoint so the operator can tell which surface broke.
      pollErrorKinds = uniq.length === 1 ? uniq : labels;
      if (pollError) {
        var sig = pollErrorKinds.join(", ");
        if (sig !== pollLoggedSig) {
          pollLoggedSig = sig;
          if (typeof console !== "undefined" && console.error) {
            console.error("dashboard poll failed: " + sig);
          }
        }
      } else {
        pollLoggedSig = "";
      }
      // P1.5 nav persistence: a confirmed session expiry forgets the saved
      // navigation state (Sign out clears it at the link; anonymous clients
      // never receive private content at all).
      for (var li = 0; li < labels.length; li++) {
        if (labels[li].indexOf("session expired") >= 0) { navClear(); }
      }
      if (srvR.ok) { lastServers = srvR.data; }
      if (srvR.ok && srvR.data && typeof srvR.data === "object"
          && typeof srvR.data.allow_public_monitoring === "boolean") {
        // P1.7 follow-up: the gateway-wide runtime preference rides the
        // polled fleet payload — every admin session stays synchronised
        // without an extra request, and browser storage is never the
        // authoritative source.
        lastAllowPublic = srvR.data.allow_public_monitoring;
      }
      if (metR.ok && metR.data && typeof metR.data === "object") {
        lastMetrics = metR.data;
        lastTelemetryAt = Date.now();
      }
      // P1.5 nav restore (one-shot): resolve the persisted opaque selection
      // against the fresh fleet BEFORE anything renders — the page never
      // flashes Overview. Only a successful /admin/servers payload resolves
      // it; a failed first poll keeps pendingRestore, so transient API
      // failures never clear the saved selection.
      if (pendingRestore && srvR.ok) {
        pendingRestore = false;
        var restore = resolveNavRestore();
        if (restore) {
          selected = restore.name;
          activeTab = navState.tab;
        }
      }
      // M06: a removed worker drops its selection, its cached detail pane
      // and its settings state.
      var list = (lastServers && lastServers.servers) || [];
      for (var key in detailCache) {
        var exists = false;
        for (var i = 0; i < list.length; i++) {
          if (list[i].name === key) { exists = true; break; }
        }
        if (!exists) {
          var gone = detailCache[key];
          if (gone.root.parentNode) { gone.root.parentNode.removeChild(gone.root); }
          delete detailCache[key];
          delete settingsRevision[key];
          delete settingsDraft[key];
          delete settingsOriginal[key];
          delete settingsUndo[key];
          delete settingsPending[key];
          delete settingsInFlight[key];
        }
      }
      if (selected) {
        var present = false;
        var srv = null;
        for (var i = 0; i < list.length; i++) {
          if (list[i].name === selected) { present = true; srv = list[i]; break; }
        }
        // P1.5 nav persistence: drop the selection when the worker is
        // permanently removed (!present) or replaced — the same opaque label
        // answering from a different worker revision (srv.rev !==
        // navState.rev). Transient failures never reach either branch: a
        // failed poll leaves lastServers stale, so the worker is present
        // with its original revision.
        var replaced = !!(navState.server && srv && srv.label === navState.server
                          && navState.rev && srv.rev
                          && srv.rev !== navState.rev);
        if (!present || replaced) {
          selected = null; activeTab = "monitor";
          navState.server = null;
          navState.rev = null;
          navSave(navState);
        }
      }
      // First-load failure bubble: before the first fully successful tick a
      // failed poll says so on the bubble (old behaviour, kept).
      if (pollError && !loadedOnce) {
        var banner = document.getElementById("banner");
        banner.className = "bubble bubble-alert";
        banner.textContent = "Cannot load dashboard data - retrying...";
      } else if (!pollError) {
        loadedOnce = true;
        // Skeleton initiative: the first fully successful tick removes the
        // placeholders; the render guards below paint real content in this
        // same task, so the swap is atomic (never a half-loaded frame).
        clearSkeletons();
      }
      // P1.5 review: every section renders under its own guard, so a
      // rendering exception is a component failure — never a failed poll.
      if (cfgR.ok) {
        guard("config-banner", document.getElementById("banner"),
          function () { renderConfig(cfgR.data); });
      }
      guard("fleet", document.getElementById("servers"),
        function () { renderFleet(); });
      guard("detail", document.getElementById("detail"),
        function () { renderDetail(); });
      guard("gateway-toggle", $("gateway-settings"),
        function () { renderGatewayToggle(); });
      indicator();
      // P1.5 nav persistence: restore the saved fleet-rates modal state on
      // the first fully successful tick (one-shot); a failed first poll keeps
      // the saved state, exactly like the selection restore above.
      if (pendingRatesRestore && !pollError) {
        pendingRatesRestore = false;
        if (navState.rates) { openRatesModal($("fleet-rates-btn")); }
      }
      // Owner directive (23 December 2026): the Gateway Settings dialog's
      // saved open state restores the same way (one-shot, admin mode only —
      // the public branch never reads or writes the navigation state).
      if (pendingSettingsRestore && !pollError) {
        pendingSettingsRestore = false;
        if (navState.settings) { openSettingsModal($("gateway-settings-btn")); }
      }
    }).catch(function (err) {
      if (seq !== tickSeq) { return; }
      // Retrieval succeeded; something unexpected broke the render pass.
      // It is a component failure, not a failed poll (P1.5 review).
      guard("render-pass", null, function () { throw err; });
      indicator();
    }).then(function () {
      // R3: the cycle settled either way — schedule exactly one next cycle.
      finishCycle();
    });
  }

  // ---- public monitoring branch (P1.7 follow-up, 21 December 2026) -------
  // Anonymous visitors render the SAME Monitor components from the
  // sanitized /public/overview snapshot: one request per tick, no admin
  // endpoints, no worker connections, and the page never redirects. A
  // 401/403 means the owner disabled public monitoring — the feed stops
  // and every displayed public value clears on this tick. A transient
  // failure keeps the previous content and says "reconnecting...".
  function mapPublicSnapshot(data) {
    // Adapt the public snapshot onto the admin payload shapes the Monitor
    // renderer already consumes. The renderer itself is unchanged; every
    // field the snapshot omits renders its existing missing-state marker
    // (en dash, "metrics unavailable", "telemetry stale"), never a
    // synthesized value.
    var servers = [];
    var metrics = [];
    var list = (data && data.servers) || [];
    for (var i = 0; i < list.length; i++) {
      var s = list[i];
      var models = (s.models || []).map(function (m) {
        // The snapshot publishes the approved display label (name) and the
        // opaque id; the card consumes the display label, falling back to
        // the opaque id exactly like the native Monitor falls back.
        return { public_id: m.id, model_id: m.name || m.id || "",
                 display_name: m.name || m.id || "",
                 context: m.context, output_limit: m.output };
      });
      servers.push({
        // Owner directive (19 December 2026): the configured name is shown;
        // the opaque public label is the fallback when no name is published.
        name: s.name || s.server || "", label: s.server || null,
        rev: s.rev || null,
        state: s.health || "unknown", monitoring: !!s.monitoring,
        models: models, last_error: null, busy_detail: null,
        last_probe: null, last_success: null, consecutive_failures: 0,
      });
      metrics.push({
        server: s.name || "",
        state: s.state || s.health || "unknown",
        engine_version: null,
        live_decode_tok_s: s.live_decode_tok_s !== undefined
          ? s.live_decode_tok_s
          : (s.decode_tok_s !== undefined ? s.decode_tok_s : null),
        live_prefill_tok_s: s.live_prefill_tok_s !== undefined
          ? s.live_prefill_tok_s
          : (s.prefill_tok_s !== undefined ? s.prefill_tok_s : null),
        live: s.live || {},
        last_request: s.last_request || null,
        metrics_missing: s.metrics_missing !== false,
        restarts: s.restarts || 0,
        last_updated: s.last_updated || 0,
        revision: null,
        history: [],
        engine: s.engine || {},
        hardware: s.hardware || {},
        hardware_static: {},
        totals: s.totals || {},
        conversation_cache: s.conversation_cache || {},
        requests: [],
        requests_kept: 0,
        series: s.series || {},
      });
    }
    lastServers = { published_at: (data && data.published_at) || null,
                    active_streams: (data && data.active_streams) || 0,
                    servers: servers };
    lastMetrics = { servers: metrics };
    lastTelemetryAt = Date.now();
  }

  var publicDown = false;       // last public tick saw monitoring disabled

  function publicDisabled() {
    // The owner disabled public monitoring (or this gateway serves none):
    // stop the feed, clear every displayed public monitoring value and the
    // tab's navigation state, remove the monitoring status containers and
    // controls, close the fleet rates modal and say so on the bubble.
    // Idempotent — if the owner enables it again, the next tick re-renders.
    publicDown = true;
    clearSkeletons();           // nothing is coming — drop the placeholders
    lastServers = null;
    lastMetrics = null;
    selected = null;
    activeTab = "monitor";
    requestsAll = false;
    navClear();
    // P1.5 layout: close the modal (its close handler releases the focus
    // and the background-scroll lock) and clear its rows so no stale
    // monitoring data remains visible.
    var modal = $("rates-modal");
    if (modal && modal.open) { modal.close(); }
    var ratesBody = $("rates-body");
    if (ratesBody) { ratesBody.innerHTML = ""; }
    var bubble = $("banner");
    bubble.className = "bubble bubble-alert";
    bubble.textContent = "Public monitoring is disabled.";
    setAttr(bubble, "title", null);
    var meta = $("meta");
    if (meta) { meta.textContent = ""; }
    var streamsEl = $("streams");
    if (streamsEl) {
      streamsEl.textContent = "";
      setCls(streamsEl, "bubble bubble-streams");
    }
    setHidden($("statusrow"), true);        // status containers removed
    setHidden($("fleet-rates-btn"), true);  // monitoring control removed
    var serversBox = $("servers");
    if (serversBox) { serversBox.innerHTML = ""; }
    var detailBox = $("detail");
    if (detailBox) { detailBox.innerHTML = ""; }
    for (var key in detailCache) {
      var gone = detailCache[key];
      if (gone.root.parentNode) { gone.root.parentNode.removeChild(gone.root); }
      delete detailCache[key];
      delete settingsRevision[key];
      delete settingsDraft[key];
      delete settingsOriginal[key];
      delete settingsUndo[key];
      delete settingsPending[key];
      delete settingsInFlight[key];
    }
    fleetRefs = null;           // the next render rebuilds the skeleton
    for (var card in fleetCards) {
      var c = fleetCards[card];
      if (c.root.parentNode) { c.root.parentNode.removeChild(c.root); }
      delete fleetCards[card];
    }
    for (var rate in fleetRateRows) {
      var r = fleetRateRows[rate];
      if (r.root.parentNode) { r.root.parentNode.removeChild(r.root); }
      delete fleetRateRows[rate];
    }
  }

  function tickPublic() {
    // R3: exactly one active cycle — self-paced, bounded, no duplicate loops.
    if (tickInFlight) { return; }
    tickInFlight = true;
    var seq = ++tickSeq;
    var c = (typeof AbortController === "function") ? new AbortController() : null;
    if (c) { tickCtrls.push(c); }
    var init = { credentials: "include" };
    if (c) { init.signal = c.signal; }
    var response = fetch("/public/overview", init).then(function (resp) {
      // A response can stall after headers. Bound the body read as well.
      if (!resp.ok) { return resp; }
      return resp.json().then(function (body) { return { ok: true, body: body }; });
    });
    raceDeadline(response, TICK_TIMEOUT_MS,
                 function () { if (c) { try { c.abort(); } catch (err) {} } })
      .then(function (resp) {
        if (seq !== tickSeq) { return; }
        if (resp.status === 401 || resp.status === 403) {
          publicDisabled();     // owner disabled it — clear, never redirect
          return;
        }
        if (resp.status === 429) {
          // R3: honor the server's Retry-After backoff (public rate limit) —
          // the next cycle waits as long as the server asked.
          var ra = resp.headers && resp.headers.get
            ? resp.headers.get("Retry-After") : null;
          var backoff = (ra === null || ra === undefined)
            ? 0 : parseRetryAfter(ra);
          if (backoff > 0) { tickRetryAfterMs = backoff; }
          throw new Error("HTTP 429");
        }
        if (!resp.ok) { throw new Error("HTTP " + resp.status); }
        return Promise.resolve(resp.body).then(function (data) {
          if (seq !== tickSeq) { return; }
          mapPublicSnapshot(data);
          publicDown = false;
          loadedOnce = true;
          // Skeleton initiative: the first successful snapshot removes the
          // placeholders; the render guards below paint real content in the
          // same task, so the swap is atomic.
          clearSkeletons();
          // P1.5 layout: the public-monitoring bubble stays mounted beside
          // the title (and a recovery after a disabled state restores it).
          var bubble = $("banner");
          setCls(bubble, "bubble bubble-public");
          setText(bubble, "Public monitoring");
          setAttr(bubble, "title", "Read-only monitoring");
          // The meta bubble keeps the native public-page format: gateway
          // uptime only — the active stream count lives in its own bubble
          // (renderFleet -> updateFleetRates). P1.5 nav restore is
          // deliberately NOT applied: public mode never reads or writes the
          // tab's navigation state, so the owner's private selection never
          // leaks into the anonymous view (and vice versa).
          var up = (data && data.uptime_s !== null
                    && data.uptime_s !== undefined)
            ? fnum(data.uptime_s, 0) + " s" : DASH;
          var metaEl = $("meta");
          if (metaEl) { metaEl.textContent = "Uptime " + up; }
          setHidden($("statusrow"), false);
          setHidden($("fleet-rates-btn"), false);
          guard("fleet", $("servers"), function () { renderFleet(); });
          guard("detail", $("detail"), function () { renderDetail(); });
        });
      })
      .catch(function () {
        if (seq !== tickSeq) { return; }
        // Transient failure: keep the previous content, say reconnecting.
        var meta = $("meta");
        if (meta && !publicDown) { meta.textContent = "reconnecting..."; }
        if (!loadedOnce) {
          var bubble = $("banner");
          bubble.className = "bubble bubble-alert";
          bubble.textContent = "Cannot load dashboard data - retrying...";
        }
      })
      .then(function () {
        // R3: the cycle settled either way — schedule exactly one next cycle.
        finishCycle();
      });
  }

  // ---- gateway runtime preference (P1.7 follow-up) ------------------------
  // Owner-only control inside the Gateway Settings dialog (private dashboard
  // only, owner directive 23 December 2026): the gateway-wide "Allow public
  // monitoring" checkbox with its description directly below the label. The
  // checkbox mirrors the server-reported value (polled with every fleet
  // payload, so every admin session stays synchronised); a change POSTs
  // /admin/state, which persists it atomically into gateway.state.json. A
  // failed save shows a private error message and reverts the checkbox —
  // the server value is never assumed from the click. Public mode never
  // exposes the section: the early return below keeps it hidden for
  // anonymous visitors, so the admin setting is never shown or synced.
  function gatewayMsg(text, isError) {
    var el = $("gateway-msg");
    if (!el) { return; }
    if (!text) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.className = "msg " + (isError ? "err" : "ok");
    el.textContent = text;
  }

  function renderGatewayToggle() {
    if (PUBLIC_MODE) { return; }
    setHidden($("gateway-settings"), false);
    var box = $("allow-public-monitoring");
    if (!box || toggleBusy) { return; }
    if (lastAllowPublic !== null && box.checked !== lastAllowPublic) {
      box.checked = lastAllowPublic;   // another session changed it
    }
  }

  function wireGatewayToggle() {
    var box = $("allow-public-monitoring");
    if (!box) { return; }
    box.addEventListener("change", function () {
      var want = !!box.checked;
      toggleBusy = true;
      gatewayMsg("", false);
      fetch("/admin/state", {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ allow_public_monitoring: want }),
      }).then(function (resp) {
        return resp.json().catch(function () { return {}; })
          .then(function (body) {
            return { status: resp.status, body: body };
          });
      }).then(function (out) {
        var body = out.body || {};
        if (typeof body.allow_public_monitoring === "boolean") {
          lastAllowPublic = body.allow_public_monitoring;
        }
        box.checked = lastAllowPublic !== null ? lastAllowPublic : !want;
        if (out.status >= 400) {
          var err = body.error || {};
          gatewayMsg("error: " + (err.message || err.code
            || ("HTTP " + out.status)), true);
        } else if (body.saved === false) {
          gatewayMsg(body.warning || "the change could not be saved.", true);
        } else {
          gatewayMsg(lastAllowPublic
            ? "Public monitoring enabled."
            : "Public monitoring disabled.", false);
        }
      }).catch(function () {
        // Network failure: the setting is unchanged — revert the checkbox.
        box.checked = lastAllowPublic !== null ? lastAllowPublic : !want;
        gatewayMsg("save failed - the setting is unchanged.", true);
      }).then(function () {
        toggleBusy = false;
      });
    });
  }

  // P1.16: delegated controls with safely bound data attributes.
  function wireEvents() {
    document.getElementById("servers").addEventListener("click", function (ev) {
      var t = ev.target && ev.target.closest
        ? ev.target.closest("[data-action]") : null;
      if (!t || t.getAttribute("data-action") !== "details") { return; }
      selected = t.getAttribute("data-server");
      activeTab = "monitor";
      // P1.5 nav persistence: the new selection (opaque label + opaque
      // worker revision — never the raw origin) and the tab reset are saved
      // so a refresh restores them.
      var selSrv = serverFor(selected);
      if (selSrv) {
        navState.server = selSrv.label || null;
        navState.rev = selSrv.rev || null;
        navState.tab = "monitor";
        navSave(navState);
      }
      renderDetail();
      renderFleet();
    });
    document.getElementById("detail").addEventListener("click", onDetailClick);
    document.getElementById("detail").addEventListener("change", onDetailChange);
    // M06: unsaved settings edits survive tab and worker switches.
    document.getElementById("detail").addEventListener("input", function (ev) {
      var t = ev.target;
      if (!t || !t.getAttribute || !selected) { return; }
      var key = t.getAttribute("data-field");
      if (!key) { return; }
      var scopeBox = t.closest ? t.closest("[data-scope]") : null;
      var scope = scopeBox ? scopeBox.getAttribute("data-scope") : "settings";
      draftFor(selected, scope)[key] = t.value;
    });
    // P1.5 nav persistence: signing out forgets this tab's navigation state.
    // Sign out is a POST form (security review, 24 December 2026): the
    // browser's Origin validates it server-side and a cross-site GET can no
    // longer sign the owner out; the submit event fires before the native
    // form navigation, so clearing here is race-free.
    var signOut = document.querySelector('form[action="/admin/logout"]');
    if (signOut) {
      signOut.addEventListener("submit", function () { navClear(); });
    }
  }

  // ---- fleet rates modal (P1.5 layout, 22 December 2026) -----------------
  // The header button opens the native dialog; the close button, the Escape
  // key and a backdrop click all close it — the close event releases the
  // background-scroll lock and restores focus to the button. Telemetry
  // updates patch the rows in place: the modal is never rebuilt, never
  // closed by a poll, and its scroll position survives updates.
  var ratesLastFocus = null;

  function openRatesModal(trigger) {
    var modal = $("rates-modal");
    ratesLastFocus = trigger || null;
    modal.showModal();
    document.body.classList.add("modal-open");
    // P1.5 nav persistence: the modal's open state persists across refreshes
    // like every other disclosure (public mode: navSave is gated, so the
    // anonymous view never writes it).
    navState.rates = true;
    navSave(navState);
  }

  function wireRatesModal() {
    var modal = $("rates-modal");
    var button = $("fleet-rates-btn");
    var close = $("rates-close");
    button.addEventListener("click", function () { openRatesModal(button); });
    close.addEventListener("click", function () { modal.close(); });
    // A click whose target is the dialog element itself is the backdrop —
    // the card fills the dialog box, so clicks inside it never match.
    modal.addEventListener("click", function (ev) {
      if (ev.target === modal) { modal.close(); }
    });
    modal.addEventListener("close", function () {
      document.body.classList.remove("modal-open");
      if (ratesLastFocus) { ratesLastFocus.focus(); ratesLastFocus = null; }
      navState.rates = false;
      navSave(navState);
    });
  }

  // ---- gateway settings modal (owner directive, 23 December 2026) ---------
  // The same native-dialog pattern as the fleet rates modal: the header
  // button opens it; the X button, the Escape key and a backdrop click all
  // close it — the close event releases the background-scroll lock and
  // restores focus to the button. The dialog carries the Color theme
  // segmented control (every mode) and the owner-only "Allow public
  // monitoring" checkbox (admin mode only — renderGatewayToggle keeps the
  // section hidden in public mode, so anonymous visitors never see it).
  // Telemetry updates never touch this dialog: polls patch the fleet and the
  // rates table in place, and no poll ever opens or closes it.
  var settingsLastFocus = null;

  function openSettingsModal(trigger) {
    var modal = $("settings-modal");
    settingsLastFocus = trigger || null;
    modal.showModal();
    document.body.classList.add("modal-open");
    // The open state persists across refreshes like every other disclosure
    // (public mode: navSave is gated, so the anonymous view never writes it).
    navState.settings = true;
    navSave(navState);
  }

  function wireSettingsModal() {
    var modal = $("settings-modal");
    var button = $("gateway-settings-btn");
    var close = $("settings-close");
    button.addEventListener("click", function () { openSettingsModal(button); });
    close.addEventListener("click", function () { modal.close(); });
    // A click whose target is the dialog element itself is the backdrop —
    // the card fills the dialog box, so clicks inside it never match.
    modal.addEventListener("click", function (ev) {
      if (ev.target === modal) { modal.close(); }
    });
    modal.addEventListener("close", function () {
      document.body.classList.remove("modal-open");
      if (settingsLastFocus) { settingsLastFocus.focus(); settingsLastFocus = null; }
      navState.settings = false;
      navSave(navState);
    });
  }

  // ---- theme (light/dark/system, P1.5, 22 December 2026) -----------------
  // The saved preference drives the data-theme attribute; "system" (the
  // default) follows the OS and stays live. Browser-local storage only —
  // never a credential or telemetry value. The head script already applied
  // the preference before first paint; this reconciles the control.
  // Owner directive (23 December 2026): the control is the segmented
  // [System][Light][Dark] toggle inside the Gateway Settings dialog — the
  // adapter reflects the pressed segment (aria-pressed + the active class)
  // and picks the new preference from a delegated click on the group. The
  // persisted behaviour (localStorage key, cross-tab sync, live system
  // following, default-to-system) is unchanged.
""" + _THEME_JS + """
  function segmentedThemeControl() {
    var group = $("theme-segmented");
    if (!group) { return null; }
    var segs = group.querySelectorAll("button[data-theme-pref]");
    return {
      reflect: function (pref) {
        for (var i = 0; i < segs.length; i++) {
          var on = segs[i].getAttribute("data-theme-pref") === pref;
          setAttr(segs[i], "aria-pressed", on ? "true" : "false");
          setCls(segs[i], on ? "seg active" : "seg");
        }
      },
      onPick: function (handler) {
        group.addEventListener("click", function (ev) {
          var t = ev.target && ev.target.closest
            ? ev.target.closest("button[data-theme-pref]") : null;
          if (!t) { return; }
          handler(t.getAttribute("data-theme-pref"));
        });
      },
    };
  }
  // R3: page exit — clear every timer and cancel the in-flight request so a
  // parked page never keeps polling or holding a connection; a bfcache
  // restore (pageshow with ``persisted``) resumes exactly one self-paced loop.
  window.addEventListener("pagehide", function () {
    pageHidden = true;
    tickSeq++;
    if (tickTimer !== null) { clearTimeout(tickTimer); tickTimer = null; }
    abortInFlight();
  });
  window.addEventListener("pageshow", function (ev) {
    if (ev && ev.persisted) {
      pageHidden = false;
      // Resume only when the aborted cycle has fully released the loop; if
      // it is still settling, its finalizer schedules the next cycle itself.
      if (!tickInFlight && tickTimer === null) {
        scheduleNextTick(POLL_INTERVAL_MS);
      }
    }
  });

  wireEvents();
  wireGatewayToggle();
  wireRatesModal();
  wireSettingsModal();
  wireTheme(segmentedThemeControl());
  showSkeletons();               // placeholders until the first payload lands
  tick();                        // the first cycle; the loop self-paces from here
})();
</script>
</body>
</html>
"""

# P1.7 follow-up (21 December 2026): the anonymous page shown when public
# monitoring is OFF. The gateway title plus the notice; the sign-in option
# appears only where sign-in is supported (single-port mode — the legacy
# public listener stays read-only without unlock). Filled by gateway.app
# ({{SIGNIN}} / {{PAGE_TITLE}} slots, title substituted last).
DISABLED_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{PAGE_TITLE}}</title>
<script>\n(function () {\n""" + _THEME_JS + """  wireTheme();\n})();\n</script>
<style>
  :root { --bg: #14161a; --surface: #1a1e24; --surface-2: #22262d;
          --line: #2a2e36; --ink: #e8eaee; --muted: #8a919e; --blue: #3aa9ff;
          --font: system-ui, -apple-system, "Segoe UI", Roboto,
                  "Helvetica Neue", Arial, sans-serif; }
  [data-theme="light"] { --bg: #eef0f4; --surface: #ffffff; --surface-2: #e4e7ee;
          --line: #c3c9d4; --ink: #171a20; --muted: #4c5566; --blue: #155fc0; }
  * { box-sizing: border-box; }
  body { font-family: var(--font); background: var(--bg); color: var(--ink);
         margin: 0; padding: 1rem clamp(12px, 2vw, 24px); font-size: 14px; }
  main { max-width: min(100%, 720px); margin: 0 auto; }
  a { color: var(--blue); }
  .topbar { border-bottom: 1px solid var(--line); padding-bottom: 0.7rem;
            margin-bottom: 1rem; }
  .topbar h1 { font-size: 1.2rem; margin: 0; }
  .notice { background: #2d2a12; border: 1px solid #f9a825; border-radius: 6px;
            padding: 0.8rem 1rem; }
  [data-theme="light"] .notice { background: #fdf3dd; border-color: #b97e00; }
  .signin { margin-top: 1rem; }
  /* The sign-in option matches the dashboard header's Sign in button. */
  .signin a { display: inline-flex; align-items: center; height: 1.9rem;
              padding: 0 0.9rem; border-radius: 6px; border: 1px solid #2b5c8f;
              background: var(--surface-2); color: #9cd0ff; font-size: 0.85rem;
              text-decoration: none; }
  .signin a:hover { background: #12233a; border-color: var(--blue); }
  .signin a:focus-visible { outline: 2px solid var(--blue); outline-offset: 1px; }
  [data-theme="light"] .signin a { border-color: #8fb3dd; color: #155fc0; }
  [data-theme="light"] .signin a:hover { background: #e3eefb; }
</style>
</head>
<body>
<main>
  <header class="topbar"><h1>{{PAGE_TITLE}}</h1></header>
  <div class="notice">Public monitoring is disabled.</div>
  {{SIGNIN}}
</main>
</body>
</html>
"""

# ------------------------------------------------------------------------------------------------
# Security review (24 December 2026): a compatible Content-Security-Policy
# built from PRECOMPUTED script hashes — no per-request work, no nonce
# bookkeeping, no 'unsafe-inline' for scripts.
#
# The pages' inline scripts are static templates; the ONLY server-side
# substitution inside a script block is the dashboard's PUBLIC_MODE flag,
# whose two rendered forms ("true" / "false") are both hashed. The unlock,
# sign-out and disabled pages carry the identical theme snippet (one hash).
# Styles keep 'unsafe-inline': the dashboard paints progress bars with
# inline style attributes and inline <style> blocks, and a style value is
# never a script vector. Script sources stay strict — same-origin plus the
# exact hashed blocks: no eval, no external scripts, no inline handlers.
# The policy is one module constant; the app middleware setdefaults it on
# every response (gateway.app._security_headers).
# ------------------------------------------------------------------------------------------------

_SCRIPT_BLOCK_RE = re.compile(r"<script>(.*?)</script>", re.S)


def _script_hashes() -> list:
    """The SHA-256 hashes of every inline script block the pages can serve.

    Each template's blocks are extracted as the browser receives them (the
    raw template minus the server-side substitutions, which for script blocks
    is only PUBLIC_MODE — both of its rendered forms are hashed). Identical
    script text is listed once."""
    hashes = []
    for template in (UNLOCK_HTML, LOGOUT_HTML, DASHBOARD_HTML, DISABLED_HTML):
        for script in _SCRIPT_BLOCK_RE.findall(template):
            if "{{PUBLIC_MODE}}" in script:
                rendered = (script.replace("{{PUBLIC_MODE}}", "true"),
                            script.replace("{{PUBLIC_MODE}}", "false"))
            else:
                rendered = (script,)
            for text in rendered:
                token = "'sha256-" + base64.b64encode(
                    hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"
                if token not in hashes:
                    hashes.append(token)
    return hashes


CSP_POLICY = ("default-src 'self'; "
              "script-src 'self' " + " ".join(_script_hashes()) + "; "
              "style-src 'self' 'unsafe-inline'; "
              "img-src 'self'; "
              "font-src 'self'; "
              "connect-src 'self'; "
              "form-action 'self'; "
              "base-uri 'self'; "
              "frame-ancestors 'none'; "
              "object-src 'none';")
