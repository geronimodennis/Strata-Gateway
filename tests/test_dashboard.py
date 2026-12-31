"""Dashboard surface (review item P1.5, plan Phase 4).

- the public listener serves an anonymous read-only HTML page (GET /dashboard
  and GET /) that polls the sanitized snapshot only — no keys, addresses,
  versions or prompts;
- the private dashboard keeps a server selector and drills into one server:
  generation progress, context and models, speeds and cache, the last request
  row, the bounded history ring; missing metrics and stale telemetry are
  marked explicitly;
- one upstream sample per cycle feeds both the private and public views;
- both pages reconnect by polling: failed polls are caught and the next
  tick retries, and a revoked session returns to the unlock page.
"""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import aiohttp
import pytest

from gateway.app import build_private_app, build_public_app
from gateway.dashboard import DASHBOARD_HTML, DISABLED_HTML
from gateway.ids import server_label, worker_revision
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from gateway.state import RuntimeState
from tests.conftest import ID_SECRET, pid, start_app, start_mock

AUTH = {"Authorization": "Bearer test-owner-key"}

# Synthetic secrets seeded everywhere a leak could show up.
BACKEND_KEY = "backend-secret-42"
ENGINE_VERSION = "secret-engine-9"

# P1.16: the suite once passed while the page stayed on "Loading..." because
# the emitted JavaScript did not parse. node is the parser of record; the vm
# harness in tests/dashboard_harness.js exercises the rendered script.
NODE = shutil.which("node")
HARNESS = Path(__file__).with_name("dashboard_harness.js")
requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _extract_scripts(html: str) -> list[str]:
    """All script blocks in page order. P1.5 layout (22 December 2026): the
    head block is the theme pre-paint snippet; the last block is the
    dashboard script the harness exercises."""
    return re.findall(r"<script>(.*?)</script>", html, re.S)


def _extract_script(html: str) -> str:
    blocks = _extract_scripts(html)
    assert blocks, "no <script> block found"
    return blocks[-1]


def _extract_head_script(html: str) -> str:
    blocks = _extract_scripts(html)
    assert blocks, "no <script> block found"
    return blocks[0]


def _run_harness(scenario: str, script: str, tmp_path,
                 env: dict | None = None) -> dict:
    script_file = tmp_path / f"p116-{scenario}.js"
    script_file.write_text(script, encoding="utf-8")
    # node writes UTF-8; decode it as such regardless of the locale — on a
    # cp1252 console a raw "·" (C2 B7) would otherwise mojibake to "Â·".
    proc = subprocess.run([NODE, str(HARNESS), scenario, str(script_file)],
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _harness_env(**nav) -> dict:
    """Subprocess environment for the nav-persistence scenarios. ``seed`` is
    the raw sessionStorage value for the nav key (simulates a refresh whose
    state carried over); ``no_storage`` removes sessionStorage entirely.
    P1.5 theme scenarios: ``theme`` pre-populates the saved
    strata-gateway.theme preference; ``system_dark`` makes matchMedia report
    a dark OS colour scheme (what the "system" theme follows)."""
    import os
    env = dict(os.environ)
    if "seed" in nav:
        env["SG_NAV_SEED"] = nav["seed"]
    if nav.get("no_storage"):
        env["SG_NAV_NO_STORAGE"] = "1"
    if "theme" in nav:
        env["SG_THEME_SEED"] = nav["theme"]
    if nav.get("system_dark"):
        env["SG_SYSTEM_DARK"] = "1"
    return env


async def stack(make_config, servers, **overrides):
    """One mock backend + private and public apps; returns handles."""
    mock_runner, mock_origin, state = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key=BACKEND_KEY, engine_version=ENGINE_VERSION))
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
    # listeners; public monitoring enabled so the anonymous surface is
    # live (the disabled behaviour has its own tests).
    runtime = RuntimeState()
    runtime.allow_public_monitoring = True
    private = build_private_app(cfg, registry, metrics, session, proxy,
                                state=runtime)
    public = build_public_app(cfg, registry, metrics, proxy, state=runtime)
    priv_runner, priv_origin = await start_app(private, handler_cancellation=True)
    pub_runner, pub_origin = await start_app(public, handler_cancellation=True)
    return dict(mock_runner=mock_runner, mock_origin=mock_origin, state=state,
                cfg=cfg, session=session, registry=registry, metrics=metrics,
                proxy=proxy, runtime=runtime, priv_runner=priv_runner,
                priv_origin=priv_origin, pub_runner=pub_runner,
                pub_origin=pub_origin)


async def teardown(h):
    for key in ("priv_runner", "pub_runner", "mock_runner"):
        await h[key].cleanup()
    await h["registry"].stop()
    await h["metrics"].stop()
    await h["session"].close()


# ---------------------------------------------------------------------------
# public read-only HTML
# ---------------------------------------------------------------------------

async def test_public_dashboard_page_is_anonymous_and_clean(make_config):
    """GET /dashboard (and /) on the public listener: anonymous read-only
    HTML whose only data source is the sanitized snapshot."""
    h = await stack(make_config, [{"name": "alpha", "origin": "{mock}",
                                  "api_key": BACKEND_KEY}])
    try:
        async with aiohttp.ClientSession() as s:
            for path in ("/dashboard", "/"):
                async with s.get(h["pub_origin"] + path) as resp:   # anonymous
                    assert resp.status == 200
                    assert resp.headers["Content-Type"].startswith("text/html")
                    text = await resp.text()
                for secret in ("test-owner-key", BACKEND_KEY,
                               h["mock_origin"], ENGINE_VERSION):
                    assert secret not in text          # no private fields
                assert "/public/overview" in text      # the snapshot is the feed
        # The private dashboard is not exposed on the public listener.
        async with aiohttp.ClientSession() as s:
            async with s.get(h["pub_origin"] + "/admin", headers=AUTH) as resp:
                assert resp.status == 404
            async with s.get(h["pub_origin"] + "/admin/config", headers=AUTH) as resp:
                assert resp.status == 404
    finally:
        await teardown(h)


async def test_public_overview_snapshot_carries_no_private_fields(make_config):
    """The JSON the public page renders: health, model ids and rates only —
    no keys, addresses, versions, prompts or generated content."""
    h = await stack(make_config, [{"name": "alpha", "origin": "{mock}",
                                  "api_key": BACKEND_KEY}])
    try:
        h["metrics"].apply("alpha", {
            "engine": {"version": ENGINE_VERSION},
            "live": {"state": "idle", "generated": 0},
            "requests": [],
        }, time.time())
        async with aiohttp.ClientSession() as s:
            async with s.get(h["pub_origin"] + "/public/overview") as resp:
                text = await resp.text()
        data = json.loads(text)
        # P0.6 opaque label; the configured display name is published for
        # presentation (owner directive, 19 December 2026); addresses, keys
        # and versions never appear. P1.13 revision (21 December 2026): the
        # native model name IS published for client display. Owner decision
        # (21 December 2026): the readable public model ID
        # ``{model}-{server}-{computed-id}`` is advertised by default — the
        # opaque token stays the routing-key suffix.
        assert data["servers"][0]["server"] == server_label(ID_SECRET, "alpha")
        assert data["servers"][0]["name"] == "alpha"
        assert data["servers"][0]["health"]
        assert data["servers"][0]["models"][0]["id"].endswith(pid("alpha", "qwen4-iq3-s")[2:])
        assert data["servers"][0]["models"][0]["id"].startswith("qwen4-iq3-s-alpha-")
        assert data["servers"][0]["models"][0]["name"] == "qwen4-iq3-s (alpha)"
        for secret in ("test-owner-key", BACKEND_KEY, h["mock_origin"],
                       ENGINE_VERSION):
            assert secret not in text
        assert "engine_version" not in data["servers"][0]
    finally:
        await teardown(h)


def test_public_page_renders_server_names():
    """Owner directive (19 December 2026): the public fleet shows the
    configured server name; the opaque public label is the fallback when no
    name is published. P1.7 follow-up: the public view IS the Monitor page,
    so the fallback lives in the snapshot mapping."""
    assert "s.name || s.server" in DASHBOARD_HTML


# ---------------------------------------------------------------------------
# private drill-down
# ---------------------------------------------------------------------------

async def test_private_dashboard_drills_into_one_server(make_config):
    """The private dashboard bundles a server selector, a detail pane with
    the per-server fields and a return-to-overview control; the admin
    endpoints behind it carry the detail rows."""
    h = await stack(make_config, [{"name": "alpha", "origin": "{mock}",
                                  "api_key": BACKEND_KEY}])
    try:
        now = time.time()
        h["metrics"].apply("alpha", {
            "engine": {"version": ENGINE_VERSION},
            "live": {"state": "generating", "phase": "decode", "queued": 0,
                     "prompt_tokens": 800, "generated": 120, "max_tokens": 500,
                     "elapsed_s": 3.0, "tok_s": 40.0, "reused": 64},
            "requests": [{"id": "req-1", "finish": "stop", "time": now,
                          "prompt_read": 800, "reused": 64, "output_tokens": 120,
                          "prompt_ms": 2000.0, "decode_ms": 3000.0,
                          "first_engine_token_s": 2.0, "drafts_offered": 30,
                          "drafts_accepted": 18}],
        }, now)

        async with aiohttp.ClientSession() as s:
            async with s.get(h["priv_origin"] + "/admin", headers=AUTH) as resp:
                assert resp.status == 200
                html = await resp.text()
            # selector + drill-down + return control are bundled in the page
            # (P1.16: delegated controls with safely bound data attributes)
            for marker in ('data-action="details"', "data-server=",
                           'data-action="overview"', "Overview", "History",
                           "metrics unavailable", "telemetry stale"):
                assert marker in html
            # the private page may show backend detail the public page hides
            async with s.get(h["priv_origin"] + "/admin/metrics", headers=AUTH) as resp:
                metrics = await resp.json()
            async with s.get(h["priv_origin"] + "/admin/servers", headers=AUTH) as resp:
                servers = await resp.json()

        row = metrics["servers"][0]
        assert row["server"] == "alpha"
        assert row["engine_version"] == ENGINE_VERSION      # private sees versions
        assert row["metrics_missing"] is False
        assert row["history"]                               # bounded ring exposed
        assert row["last_request"]["reused"] == 64          # cache detail
        assert row["last_request"]["drafts_accepted"] == 18
        assert row["live"]["phase"] == "decode"             # phase progress
        srv = servers["servers"][0]
        # Server-side upstream isolation: the raw origin is absent even from
        # the private dashboard payload; the opaque worker-revision token
        # (w_ token) is the only worker identity the browser receives.
        assert "origin" not in srv
        assert h["mock_origin"] not in json.dumps(servers)
        assert srv["rev"].startswith("w_") and len(srv["rev"]) == 18
        assert srv["rev"] == worker_revision(ID_SECRET, "alpha",
                                             h["mock_origin"], BACKEND_KEY)
        assert srv["models"][0]["context"] > 0              # context limits
    finally:
        await teardown(h)


async def test_one_sample_feeds_both_views(make_config):
    """A single upstream sample per cycle feeds the private drill-down and
    the public snapshot — one shared upstream feed (P1.5)."""
    h = await stack(make_config, [{"name": "alpha", "origin": "{mock}",
                                  "api_key": BACKEND_KEY}])
    try:
        now = time.time()
        h["metrics"].apply("alpha", {
            "engine": {"version": ENGINE_VERSION},
            "live": {"state": "idle", "generated": 0},
            "requests": [],
        }, now)
        admin = h["metrics"].admin_view()[0]
        public = h["metrics"].public_view()[0]
        assert admin["last_updated"] == public["updated"]   # same sample
        assert "engine_version" not in public               # redacted for public
        assert admin["engine_version"] == ENGINE_VERSION
    finally:
        await teardown(h)


def test_missing_and_stale_values_are_marked():
    """The dashboard marks unavailable metrics and stale telemetry instead
    of hiding them (P1.5)."""
    assert "metrics unavailable" in DASHBOARD_HTML
    assert "telemetry stale" in DASHBOARD_HTML
    assert "metrics_missing" in DASHBOARD_HTML


def _theme_css_vars(block_start: str) -> dict[str, str]:
    """``--name: value;`` pairs of the CSS block opening at ``block_start``
    in DASHBOARD_HTML — the dark ``:root`` palette or the light
    ``[data-theme="light"]`` palette. Comments are stripped first so a
    brace inside one cannot truncate the block."""
    start = DASHBOARD_HTML.index(block_start)
    open_brace = DASHBOARD_HTML.index("{", start)
    depth, end = 0, open_brace
    for i in range(open_brace, len(DASHBOARD_HTML)):
        if DASHBOARD_HTML[i] == "{":
            depth += 1
        elif DASHBOARD_HTML[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    block = re.sub(r"/\*.*?\*/", "", DASHBOARD_HTML[open_brace:end + 1],
                   flags=re.S)
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block))


def _rgb(value: str) -> tuple[int, int, int]:
    value = value.strip().lstrip("#")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def test_context_gauge_uses_distinct_cache_read_and_answer_colors():
    """Context gauge segments keep the requested visual mapping in BOTH
    themes (owner correction, 29 December 2026): Reading is blue (the
    theme's own ``--blue``), Answer is green (the theme's own ``--mint``),
    Cached is a clearly distinct purple and Free stays charcoal. The legend
    swatches and the SVG gauge arcs read the SAME variables — the arcs from
    stylesheet rules, never from an SVG presentation attribute: ``var()``
    there is unspecified (W3C SVG issue #1031) and Chromium only partially
    implements it, so ``stroke="var(--ctx-cache)"`` can render black."""
    dark = _theme_css_vars(":root {")
    light = _theme_css_vars('[data-theme="light"] {')
    assert dark and light
    for theme_name, theme in (("dark", dark), ("light", light)):
        # Reading blue, Answer green — the segment colour IS the theme's
        # semantic blue/green, so it cannot drift from the rest of the UI.
        assert theme["--ctx-reading"] == theme["--blue"], theme_name
        assert theme["--ctx-answer"] == theme["--mint"], theme_name
        # Free remains charcoal; Cached is present and distinct from every
        # other segment colour in the same theme.
        assert theme["--charcoal"], theme_name
        assert theme["--ctx-cache"] != theme["--charcoal"], theme_name
        assert theme["--ctx-cache"] != theme["--ctx-reading"], theme_name
        assert theme["--ctx-cache"] != theme["--ctx-answer"], theme_name
        # Clearly a purple: blue dominant with red above green — the blues
        # are green-over-red and the greens are green-dominant, so Cached
        # can never be mistaken for Reading or Answer.
        cache_r, cache_g, cache_b = _rgb(theme["--ctx-cache"])
        read_r, read_g, read_b = _rgb(theme["--ctx-reading"])
        answer_r, answer_g, answer_b = _rgb(theme["--ctx-answer"])
        assert cache_b > cache_r > cache_g, (theme_name, theme["--ctx-cache"])
        assert read_b > read_g > read_r, (theme_name, theme["--ctx-reading"])
        assert answer_g > answer_b > answer_r, (theme_name,
                                                theme["--ctx-answer"])

    # The legend swatch rules and the gauge arc rules reference the SAME
    # variable per segment, so swatch and arc can never disagree.
    for seg, var in (("cached", "--ctx-cache"), ("read", "--ctx-reading"),
                     ("answer", "--ctx-answer"), ("free", "--charcoal")):
        swatch_cls = {"cached": "cache", "read": "reading",
                      "answer": "answer", "free": "charcoal"}[seg]
        assert (f".sw--{swatch_cls} {{ background: var({var}); }}"
                in DASHBOARD_HTML), seg
        assert (f'.ctx-gauge circle[data-seg="{seg}"] '
                f"{{ stroke: var({var}); }}") in DASHBOARD_HTML, seg

    # Regression: no var() ever rides in an SVG presentation attribute —
    # that is the Chrome-renders-black defect this test guards against.
    assert 'stroke="var(' not in DASHBOARD_HTML
    # The arcs carry a literal dark-palette hex as the no-CSS fallback,
    # matching the :root values above.
    for seg, hexval in (("cached", "#a78bfa"), ("read", "#3aa9ff"),
                        ("answer", "#34d399"), ("free", "#3a4048")):
        assert f'["{seg}", "{hexval}"]' in DASHBOARD_HTML, seg
    # The legend rows built in JS use the matching swatch classes.
    for cls in ("sw--cache", "sw--reading", "sw--answer", "sw--charcoal"):
        assert f'"{cls}"' in DASHBOARD_HTML, cls


def test_pages_reconnect_by_polling():
    """Failed polls are caught and retried by the next tick; a revoked
    session returns to the unlock page (P1.5 reconnect). M09: one shared
    upstream sample per worker per second, so both pages poll at 1 s.
    P1.7 follow-up: one Monitor implementation — the public branch polls
    the sanitized snapshot and never redirects. R3 (P1, 23 December 2026):
    the loop is self-paced — exactly one active cycle, the next scheduled
    only after the current settles, so a slow response renders instead of
    being dropped by the seq guard (no fixed setInterval)."""
    assert "scheduleNextTick" in DASHBOARD_HTML             # R3: self-paced loop
    assert "setInterval(tick, 1000)" not in DASHBOARD_HTML  # R3: no fixed interval
    assert "tickInFlight" in DASHBOARD_HTML                 # R3: one active cycle
    assert ".catch(function () {" in DASHBOARD_HTML         # errors do not stop polling
    assert 'location.replace("/admin/unlock")' in DASHBOARD_HTML
    assert "tickPublic" in DASHBOARD_HTML                   # public branch polls
    assert "/public/overview" in DASHBOARD_HTML
    assert "reconnecting" in DASHBOARD_HTML
    # Opaque-origin compatibility (23 December 2026): every fetch attaches
    # the gateway cookie with credentials "include" — "same-origin" never
    # matches an opaque document origin (embedded browsers submit forms with
    # Origin: null), which made the admin polls 401 and bounced a successful
    # unlock straight back to /admin/unlock. SameSite=Lax still carries the
    # CSRF protection for cross-site callers.
    assert 'credentials: "same-origin"' not in DASHBOARD_HTML
    # 5 fetch sites + the explanatory comment above fetchJson.
    assert DASHBOARD_HTML.count('credentials: "include"') == 6


# ---------------------------------------------------------------------------
# R3 (P1, 23 December 2026): self-paced polling. The old fixed
# setInterval + seq guard dropped EVERY response slower than the cadence
# (five delayed cycles never rendered). The loop now runs exactly one
# active cycle, schedules the next only after the current settles, bounds
# hung requests, honors Retry-After and cleans up on page exit.
# ---------------------------------------------------------------------------

@requires_node
@pytest.mark.parametrize("latency", [100, 500, 1000, 1200, 1500, 3000, 5000])
def test_dashboard_slow_cycles_render_self_paced(tmp_path, latency):
    """Five slow cycles (each response slower than the 1 s cadence) with a
    different decode rate: every one renders on its own self-paced cycle —
    the reviewer's starvation reproduction. No setInterval is registered and
    exactly one cycle is ever scheduled (no duplicate loops)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-self-paced",
                       _extract_script(_dashboard_html(True)), tmp_path,
                       env=dict(_harness_env(), SG_LATENCY=str(latency)))
    pace = out["pace"]
    assert pace["rendered_each_cycle"] == [True] * 5   # every slow cycle rendered
    assert pace["set_interval_calls"] == 0             # self-paced, no interval
    assert pace["pending_timers"] == [1000]            # exactly one next cycle
    assert pace["console_errors"] == []


@requires_node
@pytest.mark.parametrize("latency", [100, 500, 1000, 1200, 1500, 3000, 5000])
def test_dashboard_public_slow_cycles_render_self_paced(tmp_path, latency):
    """The public branch self-paces identically: five slow
    /public/overview responses each render, no interval, one scheduled cycle."""
    from gateway.app import _dashboard_html
    out = _run_harness("public-self-paced",
                       _extract_script(_dashboard_html(True, public_mode=True)),
                       tmp_path, env=dict(_harness_env(), SG_LATENCY=str(latency)))
    pace = out["pace"]
    assert pace["rendered_each_cycle"] == [True] * 5
    assert pace["set_interval_calls"] == 0
    assert pace["pending_timers"] == [1000]
    assert pace["console_errors"] == []


@requires_node
def test_dashboard_retry_after_backs_the_loop_off(tmp_path):
    """A 429 carrying Retry-After backs the loop off as long as the server
    asked (2 s private / 3 s public), then the next cycle recovers."""
    from gateway.app import _dashboard_html
    admin = _run_harness("admin-retry-after",
                         _extract_script(_dashboard_html(True)), tmp_path)
    retry = admin["retry"]
    assert retry["backoff_pending"] == [2000]          # Retry-After: 2 honored
    assert "HTTP 429" in retry["meta"]                 # classified, retrying
    assert retry["recovered_meta"].startswith("Updated")
    # The 429 failure is surfaced once (never spammed across retries).
    assert any("HTTP 429" in e for e in retry["console_errors"])
    public = _run_harness("public-retry-after",
                          _extract_script(_dashboard_html(True,
                                                   public_mode=True)),
                          tmp_path)
    retry = public["retry"]
    assert retry["backoff_pending"] == [3000]          # Retry-After: 3 honored
    assert retry["meta"] == "reconnecting..."          # keeps content, says so
    assert retry["recovered_rates"]                    # the recovered rate renders
    assert retry["console_errors"] == []               # public path stays quiet


@requires_node
def test_dashboard_hung_request_is_bounded(tmp_path):
    """A hung request is bounded by the deadline: the cycle fails as
    'timed out' (never stalls), exactly one next cycle is scheduled, and
    the following cycle recovers."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-hung",
                       _extract_script(_dashboard_html(True)), tmp_path)
    hung = out["hung"]
    assert "timed out" in hung["timed_out_meta"]       # classified, not a stall
    assert hung["pending_timers"] == [1000]            # the loop keeps running
    assert hung["recovered_meta"].startswith("Updated")
    # Each hung request is classified on its own merit (all "timed out").
    assert any("timed out" in e for e in hung["console_errors"])
    assert hung["console_errors_after"] == hung["console_errors"]  # recovery quiet


@requires_node
def test_dashboard_page_exit_cleans_timers_and_requests(tmp_path):
    """Page exit clears every timer and cancels the in-flight request; a
    bfcache restore resumes exactly one self-paced loop."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-page-exit",
                       _extract_script(_dashboard_html(True)), tmp_path)
    page = out["page"]
    assert page["pending_timers_after_hide"] == []     # every timer cleared
    assert page["in_flight_aborted"]                   # the hung request cancelled
    assert page["resumed_pending"] == [1000]           # one loop resumes
    # Navigation cancels intentionally; stale callbacks must not report an outage.
    assert page["console_errors"] == []


# ---------------------------------------------------------------------------
# Owner directive (20 December 2026): the page title/header is configurable
# via the ``pageTitle`` config field; omitted -> the default "Strata Gateway".
# ---------------------------------------------------------------------------

def test_page_title_slot_replaced_in_all_pages():
    """Each rendered page fills {{PAGE_TITLE}} in both the browser-tab
    <title> and the visible <h1>; the default is 'Strata Gateway'.
    P1.7 follow-up: the public view is the dashboard page in public mode,
    and the disabled notice is its own page."""
    from gateway.app import (DEFAULT_PAGE_TITLE, _dashboard_html,
                              _monitoring_disabled_html, _unlock_html)
    assert DEFAULT_PAGE_TITLE == "Strata Gateway"
    for html in (_dashboard_html(True), _dashboard_html(False),
                 _dashboard_html(True, public_mode=True),
                 _dashboard_html(False, public_mode=True),
                 _monitoring_disabled_html(), _unlock_html()):
        assert "{{PAGE_TITLE}}" not in html          # slot fully replaced
        assert "<title>Strata Gateway" in html       # tab title carries it
        assert "<h1>Strata Gateway</h1>" in html     # header carries it


def test_page_title_custom_and_escaped():
    """A configured title replaces the default in every page and is HTML-
    escaped so markup in the title cannot break out of the element."""
    from gateway.app import _dashboard_html, _unlock_html
    custom = "Dengero & <Lab>"
    dash = _dashboard_html(True, page_title=custom)
    assert "<title>Dengero &amp; &lt;Lab&gt;</title>" in dash
    assert "<h1>Dengero &amp; &lt;Lab&gt;</h1>" in dash
    pub = _dashboard_html(True, page_title=custom, public_mode=True)
    assert ("<title>Dengero &amp; &lt;Lab&gt; "
            "&mdash; public monitoring</title>") in pub
    unlock = _unlock_html(page_title=custom)
    assert "<title>Dengero &amp; &lt;Lab&gt; &mdash; unlock</title>" in unlock


# ---------------------------------------------------------------------------
# P1.16: signed-in dashboard stuck on Loading — the emitted JavaScript must
# parse and the controls must work in a browser, not merely be present.
# ---------------------------------------------------------------------------

@requires_node
def test_dashboard_scripts_parse_with_node(tmp_path):
    """The exact JavaScript the browser receives must parse, in both listener
    modes and both public-mode renderings. HTTP 200 and HTML assertions alone
    missed the client failure."""
    from gateway.app import _dashboard_html
    for single_port in (True, False):
        for name, html in (("dashboard", _dashboard_html(single_port)),
                           ("dashboard-public",
                            _dashboard_html(single_port, public_mode=True))):
            blocks = _extract_scripts(html)
            assert len(blocks) == 2          # theme pre-paint + dashboard
            for i, block in enumerate(blocks):
                script_file = tmp_path / f"parse-{name}-{single_port}-{i}.js"
                script_file.write_text(block, encoding="utf-8")
                proc = subprocess.run([NODE, "--check", str(script_file)],
                                      capture_output=True, text=True,
                                      timeout=30)
                assert proc.returncode == 0, (
                    f"{name} block {i} (single_port={single_port}): "
                    f"{proc.stderr}")
    # The newline escape must survive rendering as a JavaScript literal:
    # Python consumed it once (the original defect) and the join broke.
    assert 'lines.join("\\n")' in _dashboard_html(True)


@requires_node
def test_dashboard_admin_renders_on_first_tick(tmp_path):
    """First render: the overview and metrics appear without waiting on a
    retry, the banner leaves 'Loading...' and no redirect happens."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-happy", _extract_script(_dashboard_html(True)), tmp_path)
    assert out["banner"]["class"] == "bubble bubble-config valid"
    assert "Configuration valid" in out["banner"]["text"]
    assert "alpha" in out["servers"]
    assert 'data-action="details" data-server="alpha"' in out["servers"]
    assert "10.5" in out["metrics"]                    # live decode rate shown
    assert out["meta"].startswith("Updated")
    assert out["redirects"] == []
    assert out["fetch_calls"] == ["/admin/config", "/admin/servers", "/admin/metrics"]
    # Skeleton initiative (26 December 2026): the first success leaves no
    # placeholder behind in either zone.
    assert "sk-card" not in out["servers"]
    assert "sk-card" not in out["detail"]


@requires_node
def test_dashboard_quoted_server_name_binds_safely(tmp_path):
    """A server name with quotes, angle brackets and ampersands renders valid
    markup and the Details control binds the exact name (P1.16 regression)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-quoted", _extract_script(_dashboard_html(True)), tmp_path)
    assert 'data-server="bob&#39;s &quot;lab&quot; &lt;x&gt;&amp;y"' in out["servers"]
    assert out["queried"] == 'bob\'s "lab" <x>&y'
    # The detail pane shows the name (esc() escapes & < > in text context).
    assert 'Server: bob\'s "lab" &lt;x&gt;&amp;y' in out["detail"]


@requires_node
def test_dashboard_empty_state_renders(tmp_path):
    """An empty inventory renders the empty tables without errors and without
    leaving 'Loading...' behind."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-empty", _extract_script(_dashboard_html(True)), tmp_path)
    assert out["banner"]["class"] == "bubble bubble-config valid"
    assert "data-action=" not in out["servers"]        # no rows, no crash
    assert "<table>" in out["servers"]
    assert out["meta"].startswith("Updated")


@requires_node
def test_dashboard_details_and_overview_controls(tmp_path):
    """Details opens the drill-down; Overview returns and clears the detail
    pane instead of leaving stale data behind (P1.16 follow-up)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-drilldown", _extract_script(_dashboard_html(True)), tmp_path)
    pre = out["pre"]                       # after the Details click
    assert 'Server: alpha' in pre["detail"]
    assert "Generation progress" in pre["detail"]
    assert 'data-action="overview"' in pre["detail"]
    # After Overview: the detail pane is cleared and the overview is restored.
    assert out["detail"] == ""
    assert 'data-action="details" data-server="alpha"' in out["servers"]


@requires_node
def test_dashboard_removed_server_clears_selection(tmp_path):
    """A server removed from both lists drops its selection: the detail pane
    clears and the overview returns with the remaining server (P1.16)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-removal", _extract_script(_dashboard_html(True)), tmp_path)
    assert 'Server: alpha' in out["pre"]["detail"]     # was selected before removal
    assert out["detail"] == ""                         # cleared on removal
    assert "beta" in out["servers"]                    # overview shows what remains
    assert "alpha" not in out["servers"]


@requires_node
def test_dashboard_initial_failure_shows_error_then_recovers(tmp_path):
    """A failed initial fetch replaces 'Loading...' with a visible error and
    the retry tick recovers (P1.16 follow-up)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-flaky", _extract_script(_dashboard_html(True)), tmp_path)
    pre = out["pre"]
    assert pre["banner"]["class"] == "bubble bubble-alert"
    assert pre["banner"]["text"] == "Cannot load dashboard data - retrying..."
    # P1.5 review: the failed poll names its category — all three endpoints
    # failed at the network layer, so the shared category is stated once.
    assert pre["meta"] == "poll failed (network) - retrying..."
    # Skeleton initiative (26 December 2026): a failed first poll keeps the
    # placeholders — the page is still loading, not empty.
    assert "sk-card" in pre["servers"]
    assert "detail-skeleton" in pre["detail"]
    final = out
    assert final["banner"]["class"] == "bubble bubble-config valid"
    assert 'data-action="details" data-server="alpha"' in final["servers"]
    assert final["meta"].startswith("Updated")


@requires_node
def test_dashboard_unauthorized_redirects_to_unlock(tmp_path):
    """A 401 (expired session or rotated key) returns to the unlock page."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-unauthorized", _extract_script(_dashboard_html(True)), tmp_path)
    # Each concurrent fetch 401s and redirects to the unlock page.
    assert out["redirects"]
    assert all(r == "/admin/unlock" for r in out["redirects"])
    assert out["fetch_calls"] == ["/admin/config", "/admin/servers", "/admin/metrics"]


@requires_node
def test_dashboard_public_page_renders_and_reconnects(tmp_path):
    """Public monitoring keeps working: the sanitized snapshot renders the
    SAME Monitor components, the meta line carries the native uptime format,
    and a failed poll shows 'reconnecting...' while polling continues
    (P1.16 + P1.7 follow-up)."""
    from gateway.app import _dashboard_html
    happy = _run_harness("public-happy",
                         _extract_script(_dashboard_html(True,
                                                  public_mode=True)),
                         tmp_path)
    assert "s_abcdefghijklmnop" in happy["servers"]
    assert "m_abcdefghijklmnop" in happy["servers"]
    assert happy["meta"].startswith("Uptime 120 s")
    assert happy["redirects"] == []                    # public page never redirects
    assert happy["console_errors"] == []
    fail = _run_harness("public-fail",
                        _extract_script(_dashboard_html(True,
                                              public_mode=True)),
                        tmp_path)
    assert fail["meta"] == "reconnecting..."
    assert fail["redirects"] == []


@requires_node
def test_dashboard_skeletons_replace_atomically_on_first_success(tmp_path):
    """Loading skeletons (owner directive, 26 December 2026): while the first
    cycle is in flight the fleet and detail zones show placeholder cards and
    no real content; the first fully successful tick removes both placeholders
    and renders real content in the same task — an atomic swap with no console
    errors in either phase."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-skeleton",
                       _extract_script(_dashboard_html(True)), tmp_path)
    skel = out["skeleton"]
    pre = skel["in_flight"]
    assert pre["fleet_skeleton"] is True
    assert pre["detail_skeleton"] is True
    assert pre["real_content"] is False
    assert pre["console_errors"] == []
    post = skel["after_success"]
    assert post["fleet_skeleton"] is False
    assert post["detail_skeleton"] is False
    assert post["real_content"] is True
    assert post["console_errors"] == []


@requires_node
def test_dashboard_public_skeletons_behave_identically(tmp_path):
    """The anonymous page carries the same placeholder behaviour: skeletons
    during the first in-flight load, atomic replacement on the first success,
    and the placeholders themselves expose no fleet data."""
    from gateway.app import _dashboard_html
    out = _run_harness("public-skeleton",
                       _extract_script(_dashboard_html(True, public_mode=True)),
                       tmp_path)
    skel = out["skeleton"]
    pre = skel["in_flight"]
    assert pre["fleet_skeleton"] is True
    assert pre["detail_skeleton"] is True
    assert pre["real_content"] is False
    assert pre["console_errors"] == []
    post = skel["after_success"]
    assert post["fleet_skeleton"] is False
    assert post["detail_skeleton"] is False
    assert post["real_content"] is True
    assert post["console_errors"] == []


def test_dashboard_skeleton_styles_are_theme_aware_and_motion_safe():
    """Skeleton CSS: placeholders borrow the theme's surface tokens with a
    per-theme shimmer highlight, and the sweep animation stops under
    prefers-reduced-motion (a static fallback, never motion-only). Each zone
    carries an sr-only status text for screen readers."""
    d = DASHBOARD_HTML
    assert "--sk-glint" in d                       # per-theme shimmer token
    assert "[data-theme=\"light\"]" in d           # light palette overrides it
    assert ".sk-card" in d and ".sk-bar" in d
    assert "@keyframes sk-sweep" in d
    assert "@media (prefers-reduced-motion: reduce)" in d
    assert "animation: none" in d                  # reduced-motion fallback
    assert "sr-only" in d                          # screen-reader status text
    assert 'aria-hidden="true"' in d               # decorative bars


# ---------------------------------------------------------------------------
# P1.5 follow-up: silent updates. Routine polling must patch mounted nodes in
# place — never replace them — so DOM identity, focus, selection, scroll, the
# active tab and per-worker drafts all survive every refresh cycle.
# ---------------------------------------------------------------------------

@requires_node
def test_dashboard_updates_are_silent_and_state_preserving(tmp_path):
    """Polling with changing telemetry patches the page in place: the worker
    card, its Details button, the detail skeleton, the settings group and the
    typed field keep their DOM identity across repeated polls; focus stays on
    the field, the request-table scroll offset survives, the Settings tab and
    the worker selection persist, the unsaved draft is kept, and the changed
    telemetry is still rendered (values, classes, attributes and chart paths
    update while the nodes stay mounted)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-silent", _extract_script(_dashboard_html(True)), tmp_path)
    s = out["silent"]
    assert s["cycles"] >= 4
    assert s["card_identity"]                    # card node never replaced
    assert s["details_identity"]                 # button node never replaced
    assert s["detail_identity"]                  # detail skeleton never replaced
    assert s["group_identity"]                   # settings group never replaced
    assert s["input_identity"]                   # typed field never replaced
    assert s["input_value"] == "0.9"             # the unsaved draft survived
    assert s["focus_preserved"]                  # focus stayed on the field
    assert s["scroll_preserved"]                 # request-table scroll untouched
    assert s["tab_preserved"]                    # Settings tab stayed active
    assert s["selection_preserved"]              # worker selection unchanged
    assert s["values_updated"]                   # changed telemetry rendered
    # P1.5 follow-up: the experts row renders Strata's native format
    # ("Experts in VRAM  4 · 2.0 GB") with a filled mint bar, using the live
    # gpu_mem_total as the denominator — gpu_vram_total_mib is null on every
    # real server, so gating the fill on it left the bar inactive.
    e = s["experts_row"]
    assert e is not None and not e["hidden"]
    assert e["name"] == "Experts in VRAM"
    assert e["val"] == "4 \u00b7 2.0 GB"      # 2048 MiB = 2.0 GB
    assert e["tone"] == "mint"               # native default accent
    assert e["width"] == "25.0%"             # 2 GiB of the 8 GiB GPU total
    # The System RAM row shows the native "used / total GB" form.
    r = s["ram_row"]
    assert r is not None and not r["hidden"]
    assert r["name"] == "System RAM"
    assert r["val"] == "12.2 / 32 GB"        # 13099650253 B / 34359738368 B
    w = s["worker_switch"]
    assert w["alpha_draft_survived"]             # per-worker drafts are separate
    assert w["beta_draft_kept"]
    assert w["alpha_selection"]


@requires_node
def test_dashboard_failed_poll_keeps_interaction_state(tmp_path):
    """A failed poll marks the meta line while the mounted page keeps its
    identity, draft, focus and selection; the next tick recovers and updates
    values — the polling loop is independent of user interaction (P1.5)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-silent-fail", _extract_script(_dashboard_html(True)), tmp_path)
    pre = out["pre"]
    # P1.5 review: the failed poll names its category (all network here).
    assert pre["meta"] == "poll failed (network) - retrying..."
    assert pre["banner"]["class"] == "bubble bubble-config valid"   # not a first-load failure
    s = out["silent"]
    assert s["input_identity"] and s["input_value"] == "0.9"
    assert s["focus_preserved"]
    assert s["card_identity"] and s["detail_identity"]
    assert s["tab_preserved"] and s["selection_preserved"]
    assert s["values_updated"]                   # recovery tick applied changes


# ---------------------------------------------------------------------------
# P1.5 review (19 December): live browser acceptance found runtime defects
# the automated suite could not see. These regressions pin the fixes: SVG
# class updates, byte-to-GB conversion, component failure isolation and
# poll failure classification.
# ---------------------------------------------------------------------------

@requires_node
def test_dashboard_vram_and_ram_convert_bytes_to_gb(tmp_path):
    """The gateway stores raw byte readings; the page converts them to binary
    GB before display — VRAM 21.5 of 24 GB, RAM 14.0 of 32 GB — never the raw
    byte count with a GB suffix (P1.5 review: 22,655,533,056.0 GB). The SVG
    spark tone is patched through the class attribute, so no className
    assignment throws anywhere in the render pass."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-vram", _extract_script(_dashboard_html(True)), tmp_path)
    d = out["detail"]
    assert ">21.5<" in d and "/ 24 GB" in d      # VRAM converted, total inline
    assert ">14.0<" in d and "/ 32 GB" in d      # RAM converted, total inline
    assert "23085449216" not in d                # raw bytes never displayed
    assert "15032385536" not in d
    assert "spark--mint" in d                    # tone set via class attribute
    assert out["console_errors"] == []           # nothing threw anywhere


@requires_node
def test_context_gauge_renders_four_segments_with_matching_legend(tmp_path):
    """The rendered detail pane actually builds the corrected gauge: one
    circle per segment keyed by ``data-seg``, each with a literal hex stroke
    (never a ``var()`` presentation attribute, which Chromium may render
    black — W3C SVG issue #1031), and a legend row per segment whose swatch
    class matches the segment. The stylesheet rules — not the attribute —
    carry the themed colour."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-vram", _extract_script(_dashboard_html(True)),
                       tmp_path)
    d = out["detail"]
    assert 'data-ref="ctx-card"' in d            # the gauge card rendered
    for seg, hexval in (("cached", "#a78bfa"), ("read", "#3aa9ff"),
                        ("answer", "#34d399"), ("free", "#3a4048")):
        assert f'<circle data-seg="{seg}"' in d, seg
        assert f'stroke="{hexval}"' in d, seg
    assert 'stroke="var(' not in d               # no var() in an attribute
    # Legend rows: one swatch class per segment, in gauge order.
    for cls in ("sw--cache", "sw--reading", "sw--answer", "sw--charcoal"):
        assert cls in d, cls
    for label in ("Cached", "Reading", "Answer", "Free"):
        assert label in d, label
    assert out["console_errors"] == []           # nothing threw anywhere


@requires_node
def test_dashboard_reading_state_matches_native_monitor(tmp_path):
    """A worker reading (prefilling) a prompt must match native Strata's
    Monitor (terminal/serve/web/app.js renderMonitor): the Reading badge lit,
    the "Reading prompt" label, the prompt-read progress and an info-toned bar
    — never collapsed to "idle" while the engine reports live.state "reading"
    (owner report, 19 December 2026)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-reading", _extract_script(_dashboard_html(True)), tmp_path)
    r = out["reading"]
    assert r["lit"] == ["reading"]               # Reading badge lit, nothing else
    assert r["label"] == "Reading prompt"
    assert "40,192 / 54,338 tokens" in r["detail"]
    assert "74%" in r["detail"]                  # 40,192 of 54,338 read
    assert r["barTone"] == "info"
    assert r["barWidth"] == "74.0%"              # 40192 / 54338 ≈ 74%
    assert out["console_errors"] == []           # nothing threw


@requires_node
def test_dashboard_speed_parity_native_measurements_win(tmp_path):
    """P1.5 telemetry parity (owner directive, 20 December): the Speed portlet
    reproduces native Strata's telemetry sources and calculation semantics
    (terminal/serve/web/app.js renderMonitor). Mandated regression —
    current-request prefill 122 t/s against a session average of 286 t/s: the
    portlet shows 122 while generating, the Model portlet shows 286 as its
    run average. Gateway rolling-window estimates fill in only when the worker
    reports none, and their label says so; missing measurements render an en
    dash, never a session average under a live label. The min/max window reads
    the retained history: the extremes sit in the oldest requests, outside the
    visible 12."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-speed-parity",
                       _extract_script(_dashboard_html(True)), tmp_path)
    p = out["parity"]
    gen = p["gen-native"]
    assert gen["decode"] == "41.5"                 # native live.tok_s wins
    assert gen["decodeSub"] == "Decode now"
    assert gen["prefill"] == "122"                 # native prefill, integer
    assert gen["prefillSub"] == "Prefill this request"
    assert gen["modelPrefill"] == "286 t/s"        # session avg stays on Model
    assert gen["decode"] != "39.0"                 # gateway estimate loses
    assert gen["decodeRange"] == "min 5.0 · max 60.0"
    gw = p["gen-gateway"]
    assert gw["decode"] == "39.0"
    assert gw["decodeSub"] == "Decode now · gateway estimate"
    assert gw["prefill"] == "130"
    assert gw["prefillSub"] == "Prefill this request · gateway estimate"
    bare = p["gen-bare"]
    assert bare["decode"] == "\u2013"              # en dash, never the average
    assert bare["decodeSub"] == "Decode now"
    assert bare["prefill"] == "\u2013"
    assert bare["prefillSub"] == "Prefill this request"
    idle = p["idle"]
    assert idle["decode"] == "30.0"
    assert idle["decodeSub"] == "Decode · run average"
    assert idle["prefill"] == "286"
    assert idle["prefillSub"] == "Prefill · run average"
    assert idle["modelPrefill"] == "286 t/s"
    rd = p["reading"]
    assert rd["prefill"] == "122"                  # native: Prefill now
    assert rd["prefillSub"] == "Prefill now"
    assert rd["decode"] == "30.0"                  # decode keys on generating
    assert rd["decodeSub"] == "Decode · run average"
    assert out["console_errors"] == []            # nothing threw


def test_speed_portlet_separates_decode_and_prefill_within_one_card():
    """Decode and Prefill remain one Speed portlet, but each owns its column,
    range line and sparkline so one chart cannot visually mask the other."""
    from gateway.dashboard import DASHBOARD_HTML

    html = DASHBOARD_HTML
    assert '.speed-col + .speed-col' in html
    assert '<div class="speed-col">' in html
    assert 'col("decode", "Decode")' in html
    assert 'col("prefill", "Prefill")' in html
    assert 'sparkSvgHtml(key, "spark--mint")' in html


def test_recent_requests_layout_and_diagnostic_dialog_controls():
    """The request card keeps the wide native column layout and puts both
    live diagnostic views in icon-labelled modal controls in its header."""
    from gateway.dashboard import DASHBOARD_HTML

    html = DASHBOARD_HTML
    for heading in ("Time", "Caller", "Status", "Prompt", "Reused", "Output",
                    "Prefill t/s", "Decode t/s", "VRAM hit rate", "Duration"):
        assert "<th>" + heading + "</th>" in html
    assert '<div class="req-head">' in html
    assert 'data-dialog-open="diag"' in html
    assert 'data-dialog-open="hist"' in html
    assert 'data-ref="diag-dialog"' in html
    assert 'data-ref="hist-dialog"' in html
    assert 'var caller = r.caller || {}' in html
    assert 'upstream addresses, user agents and raw request ids' in html
    # Modal overflow containment: the diag dialogs cap at 85vh, the card
    # hides overflow and the body is the bounded scrollport, so a long
    # Sample History scrolls inside the modal instead of past the viewport.
    assert "max-height: calc(85vh - 4.5rem)" in html
    assert ".diag-modal .modal-card { overflow: hidden; }" in html
    assert ".diag-modal .table-wrap { min-height: 0; overflow: auto; }" in html


@requires_node
def test_dashboard_request_status_badges_match_native(tmp_path):
    """P1.5 status parity (owner directive): Recent requests shows native
    Strata's human-readable status badges (terminal/serve/web/app.js:767-771)
    — stop "Done", length "Max tokens", cancel "Stopped", disconnect "Closed",
    error "Error", timeout "Timeout". Done and Max tokens neutral, the stopped
    family warning, Error error, each with the coloured indicator. A missing
    reason renders an en dash; an unknown reason renders as safely set text.
    Native precision: prefill integer, decode one decimal. Badges update in
    place — rows are never rebuilt and no stale colour survives a poll."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-req-status",
                       _extract_script(_dashboard_html(True)), tmp_path)
    r = out["req"]
    by_status = {row["status"]: row for row in r["rows"]}
    assert by_status["Done"]["badgeClass"] == "req-status"
    assert by_status["Max tokens"]["badgeClass"] == "req-status"
    assert by_status["Stopped"]["badgeClass"] == "req-status req-status--warn"
    assert by_status["Closed"]["badgeClass"] == "req-status req-status--warn"
    assert by_status["Error"]["badgeClass"] == "req-status req-status--danger"
    assert by_status["Timeout"]["badgeClass"] == "req-status req-status--warn"
    assert by_status["\u2013"]["badgeClass"] == "req-status"   # missing reason
    assert by_status["weird"]["badgeClass"] == "req-status"    # unknown reason
    done = by_status["Done"]
    assert done["prefill"] == "1,000"              # native integer precision
    assert done["decode"] == "25.5"                # one decimal
    # Caller column: only the safe logical projection renders — the row that
    # carries one shows "client #thread" (the renderer reads client/thread
    # only, never a raw ip beside them); every other row is the en dash,
    # never a raw address or identifier.
    assert done["caller"] == "OpenCode #5c4284"
    assert sum(1 for row in r["rows"] if row["caller"] == "\u2013") == 7
    assert "100.78.86.28" not in json.dumps(r["rows"])
    assert r["reused_tr"]                          # the <tr> is never rebuilt
    assert r["after_change"]["status"] == "Error"
    assert (r["after_change"]["badgeClass"]
            == "req-status req-status--danger")    # no stale colour


def test_dashboard_layout_is_bounded_and_fluid():
    """P1.5 bounded layout (owner directive, 20 December): native Strata's
    .monitor/.about container — fluid to 1920 CSS px, centred, responsive
    outer padding, so extra viewport space beyond the bound becomes margin
    instead of stretched portlets. The metric grid is auto-fit with a 280px
    mobile-safe floor (six columns at the bound); worker cards auto-fit with
    an independent maximum. No forced fixed column counts remain."""
    from gateway.dashboard import DASHBOARD_HTML
    # P1.7 follow-up: the public view IS the dashboard page — one Monitor
    # implementation, so the bounded fluid layout is asserted once.
    for html in (DASHBOARD_HTML,):
        assert "max-width: min(100%, 1920px)" in html
        assert "margin: 0 auto" in html
        assert "clamp(12px, 2vw, 24px)" in html
    d = DASHBOARD_HTML
    assert "repeat(auto-fit, minmax(min(100%, 280px), 1fr))" in d
    assert "repeat(auto-fit, minmax(min(100%, 340px), 1fr))" in d
    assert "max-width: 760px" in d                 # independent worker-card cap
    assert "repeat(5, minmax(0, 1fr))" not in d    # fixed five-column grid gone
    assert "@media (max-width: 1200px)" not in d   # forced reflow gone
    assert "@media (max-width: 1100px)" not in d
    assert "@media (max-width: 800px)" in d        # proportional splits collapse


@requires_node
def test_dashboard_component_failures_are_isolated(tmp_path):
    """One broken component (a non-list series) fails alone: its card is
    marked, the failure is logged once, every sibling keeps updating, the
    meta line reports a component failure — never a failed poll — and the
    next good sample clears the marker automatically (P1.5 review)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-isolation", _extract_script(_dashboard_html(True)), tmp_path)
    iso = out["iso"]
    assert iso["marker"]                         # gpu-load card marked
    assert iso["sibling_updated"]                # VRAM + PCIe still update
    assert iso["poll_not_failed"]                # retrieval itself succeeded
    assert "1 component failed" in iso["meta"]
    assert len(iso["console_errors"]) == 1
    assert "'gpu-load'" in iso["console_errors"][0]
    rec = iso["recovered"]
    assert rec["marker_cleared"]                 # auto-clears on recovery
    assert "component failed" not in rec["meta"]


@requires_node
def test_dashboard_poll_failures_are_classified(tmp_path):
    """A failed poll names its failure category per endpoint — an HTTP
    status, invalid JSON and a network failure are different states. The
    first-load banner still shows the retry message, the failure is logged
    once per distinct signature, and one good tick clears everything
    (P1.5 review)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-poll-kinds", _extract_script(_dashboard_html(True)), tmp_path)
    k = out["kinds"]
    assert k["meta"] == ("poll failed (config HTTP 503, servers invalid JSON, "
                         "metrics network) - retrying...")
    assert k["banner"]["class"] == "bubble bubble-alert"
    assert k["banner"]["text"] == "Cannot load dashboard data - retrying..."
    assert len(k["console_errors"]) == 1
    assert "dashboard poll failed" in k["console_errors"][0]
    assert k["recovered_meta"].startswith("Updated")
    assert k["recovered_banner_class"] == "bubble bubble-config valid"


# ---------------------------------------------------------------------------
# P1.5 navigation-state persistence (owner directive, 20 December)
# ---------------------------------------------------------------------------
# The private dashboard keeps this tab's navigation state in sessionStorage:
# the selected server (stable opaque s_ label + opaque w_ worker revision —
# never the raw origin), the active detail tab and the three disclosure
# states. These tests drive the real emitted JavaScript through the harness
# with a seeded (refresh) or empty (fresh) store and prove restoration,
# persistence, per-tab independence, removal/replacement/offline handling,
# transient-failure survival, expiry clearing, graceful degradation, legacy
# origin-record migration and the absence of secrets and raw origins in the
# persisted state.

NAV_KEY = "strata-gateway.nav.v1"
ALPHA_LABEL = "s_alphaopaque0001"          # mirrors the harness fleet
BETA_LABEL = "s_betaopaque0002"
ALPHA_ORIGIN = "http://alpha.example:8080"


def _rev_for(name: str, origin: str) -> str:
    """Python mirror of the harness ``revFor`` (tests/dashboard_harness.js):
    the deterministic opaque revision token the mocked /admin/servers payload
    carries for a (name, origin) pair. Same inputs -> same token; any change
    (replacement, credential rotation) -> a different token."""
    h = 0
    for ch in name + "|" + origin:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if h == 0:
        return "w_0"
    out = ""
    while h:
        h, r = divmod(h, 36)
        out = digits[r] + out
    return "w_" + out


ALPHA_REV = _rev_for("alpha", ALPHA_ORIGIN)


def _seed(server=ALPHA_LABEL, rev=ALPHA_REV, tab="monitor",
          diag=False, hist=False, rates=False, origin=None):
    """Seed the tab's sessionStorage nav record. ``origin`` (legacy records)
    is optional and only used to simulate a pre-privacy record that carries
    the raw worker URL instead of the opaque revision."""
    rec = {"server": server, "rev": rev, "tab": tab,
           "diag": diag, "hist": hist, "rates": rates}
    if origin is not None:
        rec.pop("rev")
        rec["origin"] = origin            # legacy shape: raw origin, no rev
    return json.dumps(rec)


@requires_node
def test_nav_state_restores_selection_tab_and_disclosures(tmp_path):
    """A refresh restores the persisted navigation state BEFORE the first
    render: the saved server's detail is already mounted (no Overview flash),
    the saved tab is active, the top-level fleet-rates modal re-opens and the
    detail dialogs re-open as soon as their pane is visible. The restoring
    tick also fetches fresh telemetry (P1.5 acceptance 1-5)."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-restore", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(tab="about", diag=True, hist=True,
                                    rates=True)))
    nav = out["nav"]
    assert nav["restored"]                          # worker skeleton mounted
    assert "Server: alpha" in nav["who"]
    assert nav["panes_hidden"] == {"monitor": True, "about": False,
                                   "settings": True}   # saved tab active
    # The persisted detail dialogs must NOT open into a hidden pane: a modal
    # inside a hidden container is never rendered while the rest of the page
    # goes inert (whatwg/html#12287), and buildSumRefs runs before the
    # skeleton is mounted, where showModal() throws InvalidStateError (WHATWG
    # HTML). The restore is therefore deferred until the pane is visible.
    assert not nav["diag_open"] and not nav["hist_open"]
    assert nav["rates_open"]                        # top-level modal restores
    assert nav["console_errors"] == []
    stored = json.loads(nav["session_storage"][NAV_KEY])
    assert stored["server"] == ALPHA_LABEL          # selection survived
    # Fresh telemetry is fetched by the restoring tick (acceptance: fetch
    # fresh telemetry after restoration).
    assert "/admin/servers" in out["fetch_calls"]
    assert "/admin/metrics" in out["fetch_calls"]
    # Switching to the worker's Monitor pane completes the deferred restore:
    # both persisted dialogs open once their pane is visible, mounted and
    # connected (the strict showModal stub throws InvalidStateError when the
    # dialog tree is detached).
    after = nav["after_monitor_tab"]
    assert not after["panes_hidden"]["monitor"]
    assert after["diag_open"] and after["hist_open"]
    assert after["console_errors"] == []


@requires_node
def test_nav_state_restores_detail_dialogs_when_monitor_visible(tmp_path):
    """Refreshing on the worker's Monitor pane with both detail dialogs
    persisted re-opens them on the first render: the restore runs after
    renderDetail mounts the skeleton (showModal on a disconnected dialog
    throws InvalidStateError, WHATWG HTML) and only while the pane is
    visible (whatwg/html#12287)."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-restore", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(tab="monitor", diag=True, hist=True)))
    nav = out["nav"]
    assert nav["restored"]
    assert not nav["panes_hidden"]["monitor"]       # Monitor pane visible
    assert nav["diag_open"] and nav["hist_open"]    # restored on first render
    assert nav["console_errors"] == []


@requires_node
def test_nav_state_persists_interactions_and_clears_on_signout(tmp_path):
    """Details persists the opaque label + revision token; a tab switch
    persists the tab; each disclosure toggle persists; explicit Overview
    clears the saved selection; Sign out clears the whole state
    (acceptance 10-11)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-nav-persist",
                       _extract_script(_dashboard_html(True)), tmp_path)
    steps = out["nav"]["steps"]

    def nav(step):
        return json.loads(step[NAV_KEY])

    assert nav(steps["after_details"])["server"] == ALPHA_LABEL
    assert nav(steps["after_details"])["rev"] == ALPHA_REV
    assert nav(steps["after_details"])["tab"] == "monitor"
    assert nav(steps["after_tab"])["tab"] == "settings"
    d = nav(steps["after_disclosures"])
    assert d["diag"] is True and d["hist"] is True and d["rates"] is True
    assert nav(steps["after_overview"])["server"] is None    # Overview clears
    assert NAV_KEY not in steps["after_signout"]             # Sign out clears
    assert out["nav"]["console_errors"] == []


@requires_node
def test_nav_state_persists_no_secrets(tmp_path):
    """The persisted navigation state carries only the opaque server label,
    the opaque worker revision token, the tab and the disclosure booleans
    (including the fleet rates and Gateway Settings dialogs' open states) —
    never the raw worker origin, API keys, credentials, session cookies,
    telemetry or request content (P1.5 privacy, owner directive 20 December)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-nav-persist",
                       _extract_script(_dashboard_html(True)), tmp_path)
    stored = json.loads(out["nav"]["steps"]["after_details"][NAV_KEY])
    assert sorted(stored) == ["diag", "hist", "rates", "rev", "server",
                              "settings", "tab"]
    assert stored["server"] == ALPHA_LABEL
    assert stored["rev"] == ALPHA_REV
    # No raw worker origin anywhere in the persisted record.
    assert "origin" not in stored
    blob = json.dumps(stored)
    for secret in ("test-owner-key", BACKEND_KEY, "cookie", "10.5", "220.0",
                   ALPHA_ORIGIN, "http://", "alpha.example"):
        assert secret not in blob


@requires_node
def test_nav_state_cleared_when_server_removed(tmp_path):
    """A saved server permanently removed from the fleet returns the page to
    Overview and clears the saved selection (acceptance 9)."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-removed", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(diag=True)))
    nav = out["nav"]
    assert not nav["restored"]                       # Overview, no worker
    assert nav["console_errors"] == []
    stored = json.loads(nav["session_storage"][NAV_KEY])
    assert stored["server"] is None                  # saved selection cleared


@requires_node
def test_nav_state_cleared_when_server_replaced(tmp_path):
    """A saved server replaced under the same label (different worker
    revision) is detected via the opaque revision token: back to Overview,
    selection cleared (acceptance 9)."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-replaced", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(
            rev=_rev_for("alpha", "http://alpha-old.example:8080"))))
    nav = out["nav"]
    assert not nav["restored"]
    stored = json.loads(nav["session_storage"][NAV_KEY])
    assert stored["server"] is None


@requires_node
def test_nav_state_cleared_when_worker_replaced_live(tmp_path):
    """Live replacement during polling (acceptance 9, live path): selecting
    alpha saves the label+revision; a same-revision tick keeps the selection;
    a revision change under the SAME opaque label is caught by the revision
    token — back to Overview, saved selection cleared."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-replaced-live", _extract_script(_dashboard_html(True)),
        tmp_path, env=_harness_env())
    nav = out["nav"]
    # After Details on alpha: the pane is mounted and label+revision saved.
    assert nav["after_select"]["restored"]
    assert "Server: alpha" in nav["after_select"]["who"]
    sel = json.loads(nav["after_select"]["session_storage"][NAV_KEY])
    assert sel["server"] == ALPHA_LABEL
    assert sel["rev"] == ALPHA_REV
    # A tick with the same revision keeps the selection (not a false
    # positive).
    assert nav["after_same_origin_tick"]["restored"]
    kept = json.loads(nav["after_same_origin_tick"]["session_storage"][NAV_KEY])
    assert kept["server"] == ALPHA_LABEL
    # The replaced worker answers under the same label from a new revision:
    # the selection drops back to Overview and the saved state clears.
    assert not nav["after_replaced_tick"]["restored"]
    dropped = json.loads(nav["after_replaced_tick"]["session_storage"][NAV_KEY])
    assert dropped["server"] is None
    assert dropped["rev"] is None
    assert nav["after_replaced_tick"]["console_errors"] == []


@requires_node
def test_nav_legacy_origin_record_migrates_to_revision(tmp_path):
    """P1.5 privacy (owner directive 20 December): a pre-privacy record that
    carries the raw worker origin instead of the opaque revision is migrated
    safely — the selection still restores (the label matches), the current
    revision is adopted and persisted, and the raw origin is dropped and
    never re-persisted."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-restore", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(origin=ALPHA_ORIGIN, tab="about")))
    nav = out["nav"]
    assert nav["restored"]                          # selection restored
    assert "Server: alpha" in nav["who"]
    assert nav["panes_hidden"]["about"] is False    # tab preserved
    stored = json.loads(nav["session_storage"][NAV_KEY])
    assert stored["server"] == ALPHA_LABEL
    assert stored["rev"] == ALPHA_REV               # current revision adopted
    assert "origin" not in stored                   # raw origin dropped
    blob = json.dumps(stored)
    for secret in (ALPHA_ORIGIN, "http://", "alpha.example"):
        assert secret not in blob
    assert nav["console_errors"] == []


@requires_node
def test_nav_state_kept_when_worker_offline(tmp_path):
    """A temporarily offline worker keeps its selection: the detail pane is
    restored for it (acceptance 8)."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-offline", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(diag=True)))
    nav = out["nav"]
    assert nav["restored"]
    assert "Server: alpha" in nav["who"]
    assert nav["panes_hidden"] == {"monitor": False, "about": True,
                                   "settings": True}
    stored = json.loads(nav["session_storage"][NAV_KEY])
    assert stored["server"] == ALPHA_LABEL           # selection kept


@requires_node
def test_nav_state_survives_transient_api_failure(tmp_path):
    """A failed first poll keeps the saved selection (never cleared by a
    transient failure); the retry tick restores it (acceptance 8)."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-transient", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(diag=True)))
    before = json.loads(out["nav"]["seed_kept_after_failed_poll"][NAV_KEY])
    assert before["server"] == ALPHA_LABEL           # failure did not clear it
    rec = out["nav"]["recovered"]
    assert rec["restored"]
    assert "Server: alpha" in rec["who"]
    assert rec["panes_hidden"] == {"monitor": False, "about": True,
                                   "settings": True}


@requires_node
def test_nav_state_cleared_on_session_expiry(tmp_path):
    """A confirmed session expiry (401 on every endpoint) clears the saved
    navigation state and returns to the unlock page."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-expired", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed=_seed(diag=True)))
    nav = out["nav"]
    assert NAV_KEY not in nav["session_storage"]     # state cleared
    assert nav["redirects"]                          # back to unlock


@requires_node
def test_nav_state_independent_per_browser_tab(tmp_path):
    """Two browser tabs monitoring different servers each restore their own
    selection independently — sessionStorage is per-tab (acceptance 6-7)."""
    from gateway.app import _dashboard_html
    script = _extract_script(_dashboard_html(True))
    a = _run_harness("admin-nav-restore", script, tmp_path,
                     env=_harness_env(seed=_seed(server=ALPHA_LABEL,
                                                 rev=ALPHA_REV,
                                                 tab="monitor")))
    b = _run_harness("admin-nav-restore", script, tmp_path,
                     env=_harness_env(seed=_seed(
                         server=BETA_LABEL,
                         rev=_rev_for("beta", "http://beta.example:8080"),
                         tab="about")))
    assert a["nav"]["restored"] and "Server: alpha" in a["nav"]["who"]
    assert b["nav"]["restored"] and "Server: beta" in b["nav"]["who"]
    assert a["nav"]["panes_hidden"]["monitor"] is False   # tab A on Monitor
    assert b["nav"]["panes_hidden"]["about"] is False     # tab B on About


@requires_node
def test_nav_state_unavailable_storage_degrades_gracefully(tmp_path):
    """When sessionStorage is unavailable the page still renders normally
    with no console errors — navigation degrades to in-memory-only."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-happy", _extract_script(_dashboard_html(True)),
                       tmp_path, env=_harness_env(no_storage=True))
    assert out["banner"]["class"] == "bubble bubble-config valid"
    assert "alpha" in out["servers"]
    assert out.get("nav") is None                    # no nav activity recorded
    assert out["console_errors"] == []


@requires_node
def test_nav_state_corrupted_seed_discarded(tmp_path):
    """A corrupted (non-JSON) persisted value is discarded: the page renders
    normally, restores nothing and clears the bad value from storage."""
    from gateway.app import _dashboard_html
    out = _run_harness(
        "admin-nav-restore", _extract_script(_dashboard_html(True)), tmp_path,
        env=_harness_env(seed="{not valid json"))
    nav = out["nav"]
    assert not nav["restored"]
    assert nav["console_errors"] == []
    assert NAV_KEY not in nav["session_storage"]     # corrupted value dropped


@requires_node
def test_public_page_has_no_navigation_state(tmp_path):
    """The anonymous public view never persists navigation state (P1.7
    follow-up): the unified Monitor page ships the nav machinery, but in
    public mode nothing is written to sessionStorage — the owner's private
    navigation state never leaks to anonymous viewers, and anonymous
    browsing never overwrites it."""
    from gateway.app import _dashboard_html
    out = _run_harness("public-happy",
                       _extract_script(_dashboard_html(True,
                                                       public_mode=True)),
                       tmp_path)
    assert out["nav"]["session_storage"] == {}      # nothing written
    assert out["console_errors"] == []


async def test_admin_servers_payload_carries_opaque_label(make_config):
    """/admin/servers exposes each worker's stable opaque public label (an
    s_ token) and opaque revision token (P1.5) — the dashboard navigation
    state keys on those, never on array position, the model name or a raw
    address. Server-side upstream isolation (owner directive, 20 December
    2026): the raw origin never appears in the payload. Two servers serving
    the same model get distinct labels (P1.5 server identity)."""
    h = await stack(make_config, [
        {"name": "alpha", "origin": "{mock}", "api_key": BACKEND_KEY},
        {"name": "beta", "origin": "{mock}", "api_key": BACKEND_KEY},
    ])
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(h["priv_origin"] + "/admin/servers",
                             headers=AUTH) as resp:
                assert resp.status == 200
                body = await resp.json()
        by_name = {row["name"]: row for row in body["servers"]}
        # The label is the opaque public label keyed on the server name.
        assert by_name["alpha"]["label"] == server_label(ID_SECRET, "alpha")
        assert by_name["beta"]["label"] == server_label(ID_SECRET, "beta")
        assert by_name["alpha"]["label"].startswith("s_")
        # Distinct per server even though both serve the same model.
        assert by_name["alpha"]["label"] != by_name["beta"]["label"]
        # Isolation: no raw origin field anywhere in the payload.
        for row in body["servers"]:
            assert "origin" not in row
        assert h["mock_origin"] not in json.dumps(body)
        # The opaque revision token replaces it for replacement detection.
        expected_rev = worker_revision(ID_SECRET, "alpha", h["mock_origin"],
                                       BACKEND_KEY)
        assert by_name["alpha"]["rev"] == expected_rev
        assert by_name["alpha"]["rev"].startswith("w_")
        # Same name, same origin, different name -> distinct revision.
        assert (by_name["beta"]["rev"]
                == worker_revision(ID_SECRET, "beta", h["mock_origin"],
                                   BACKEND_KEY))
        # Both workers report the same model id (identical models).
        assert (by_name["alpha"]["models"][0]["model_id"]
                == by_name["beta"]["models"][0]["model_id"])
    finally:
        await teardown(h)


# ---------------------------------------------------------------------------
# P1.5 layout (22 December 2026): header status bubbles, the fleet rates
# modal and the light/dark/system theme control. The harness scenarios below
# exercise the emitted JavaScript against the new markup.
# ---------------------------------------------------------------------------

@requires_node
def test_fleet_rates_modal_opens_closes_and_keeps_polling_single(tmp_path):
    """The header button opens the native dialog; telemetry patches the rows
    in place while it stays open (one normal poll per tick, no extra
    monitoring requests); the backdrop and the X close it and focus returns
    to the button; the open state persists like every other disclosure
    (P1.5 layout)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-modal", _extract_script(_dashboard_html(True)),
                       tmp_path)
    m = out["modal"]
    assert m["open_initial"] is False
    assert m["open_after_click"] is True
    assert m["body_locked"] is True               # background scroll locked
    assert "10.5" in m["rows_after_poll"]         # live rate row present
    assert m["streams_after_poll"] == "Active gateway streams: 2"
    assert m["streams_class_after_poll"] == "bubble bubble-streams active"
    assert m["open_after_poll"] is True           # stays open across polls
    assert m["extra_requests"] == 3               # one normal tick, nothing extra
    assert m["open_after_backdrop"] is False      # backdrop click closes
    assert m["body_unlocked"] is True
    assert m["open_after_close"] is False         # X closes
    assert m["focus_restored"] is True            # focus returns to the button
    assert m["console_errors"] == []
    # The open state persisted while open and was cleared on close.
    assert json.loads(m["nav_after_open"][NAV_KEY])["rates"] is True
    assert json.loads(m["nav_after_close"][NAV_KEY])["rates"] is False


@requires_node
def test_public_monitoring_disabled_with_modal_open_clears_says_so(tmp_path):
    """The owner disables monitoring while the public visitor has the fleet
    rates modal open: the 401 tick closes the modal, clears every displayed
    value, removes the status containers and the monitoring control,
    releases the scroll lock, restores focus and says so on the bubble
    (P1.5 layout)."""
    from gateway.app import _dashboard_html
    out = _run_harness("public-disabled-modal",
                       _extract_script(_dashboard_html(True, public_mode=True)),
                       tmp_path)
    pre = out["pre"]
    assert pre["banner"]["text"] == "Public monitoring"   # live before 401
    assert pre["statusrow_hidden"] is False
    m = out["modal"]
    assert m["open_before"] is True
    assert m["body_locked"] is True
    assert m["open_after"] is False               # modal closed by the 401
    assert m["body_unlocked"] is True
    assert m["focus_restored"] is True
    assert m["console_errors"] == []
    # After the disabled state: the bubble says so, the containers and the
    # monitoring control are removed and every displayed value is cleared.
    assert out["banner"]["class"] == "bubble bubble-alert"
    assert out["banner"]["text"] == "Public monitoring is disabled."
    assert out["statusrow_hidden"] is True
    assert out["rates_btn_hidden"] is True
    assert out["metrics"] == ""                   # rate rows cleared
    assert out["streams"]["text"] == ""
    assert out["meta"] == ""


@requires_node
def test_theme_preference_applies_and_follows_system(tmp_path):
    """The saved browser-local preference drives data-theme; "system" (the
    default) follows the OS colour scheme live. No preference is ever
    written until the owner changes the control (P1.5 theme)."""
    from gateway.app import _dashboard_html
    html = _dashboard_html(True)
    # Default: nothing saved -> system follows the OS (light here).
    out = _run_harness("admin-happy", _extract_script(html), tmp_path)
    assert out["theme"] == "light"
    assert out["theme_storage"] == {}
    # A saved light preference wins over a dark OS.
    out = _run_harness("admin-happy", _extract_script(html), tmp_path,
                       env=_harness_env(theme="light", system_dark=True))
    assert out["theme"] == "light"
    # A saved dark preference applies even on a light OS.
    out = _run_harness("admin-happy", _extract_script(html), tmp_path,
                       env=_harness_env(theme="dark"))
    assert out["theme"] == "dark"
    # System preference follows a dark OS.
    out = _run_harness("admin-happy", _extract_script(html), tmp_path,
                       env=_harness_env(theme="system", system_dark=True))
    assert out["theme"] == "dark"
    assert out["console_errors"] == []


@requires_node
def test_theme_control_change_persists_preference(tmp_path):
    """Owner directive (23 December 2026): the segmented theme control
    ([System][Light][Dark] inside the Gateway Settings dialog) mirrors the
    saved preference as the pressed segment; picking one persists it under
    strata-gateway.theme, applies it live, and the cross-tab sync behaviour
    is unchanged (P1.5 theme)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-theme-change",
                       _extract_script(_dashboard_html(True)), tmp_path)
    t = out["theme_out"]
    assert t["initial_theme"] == "light"          # system default, light OS
    assert t["pressed"] == "system"               # segment mirrors the saved value
    assert t["pressed_class"] == "seg active"     # the pressed segment is active
    assert t["idle_class"] == "seg"               # the others are not
    assert t["storage"] == {}                     # nothing written until picked
    assert t["pressed_after_change"] == "light"
    assert t["theme_after_change"] == "light"
    assert t["storage_after_change"] == {"strata-gateway.theme": "light"}
    dark, light, system = ["dark", "dark"], ["light", "light"], ["system", "light"]
    assert t["sync"] == [dark, dark, light, system, dark, system, dark, system]
    assert out["console_errors"] == []


@requires_node
def test_settings_dialog_opens_closes_and_persists(tmp_path):
    """Owner directive (23 December 2026): the Gateway Settings dialog
    follows the fleet rates modal pattern — the header button opens it, the
    backdrop and the X close it, focus returns to the button, the
    background-scroll lock is released, polls never close or rebuild it and
    the open state persists like every other disclosure."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-settings-modal",
                       _extract_script(_dashboard_html(True)), tmp_path)
    m = out["settings_modal"]
    assert m["open_initial"] is False
    assert m["open_after_click"] is True
    assert m["body_locked"] is True               # background scroll locked
    assert m["open_after_poll"] is True           # stays open across polls
    assert m["extra_requests"] == 3               # one normal tick, nothing extra
    assert m["open_after_backdrop"] is False      # backdrop click closes
    assert m["body_unlocked"] is True
    assert m["open_after_close"] is False         # X closes
    assert m["focus_restored"] is True            # focus returns to the button
    assert m["console_errors"] == []
    # The open state persisted while open and was cleared on close.
    assert json.loads(m["nav_after_open"][NAV_KEY])["settings"] is True
    assert json.loads(m["nav_after_close"][NAV_KEY])["settings"] is False


@requires_node
def test_settings_dialog_restores_from_nav(tmp_path):
    """The saved open state restores on the first successful tick (one-shot),
    exactly like the fleet rates modal — a refresh reopens the dialog the
    owner left open."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-settings-restore",
                       _extract_script(_dashboard_html(True)), tmp_path,
                       env=_harness_env(seed='{"settings": true}'))
    m = out["settings_modal"]
    assert m["open_after_restore"] is True
    assert m["body_locked"] is True
    assert m["console_errors"] == []


@requires_node
def test_public_monitoring_checkbox_posts_state(tmp_path):
    """Owner directive (23 December 2026): the "Allow public monitoring"
    checkbox inside the Gateway Settings dialog mirrors the server-reported
    value, POSTs /admin/state on change, and a failed save reverts it with a
    private error — the server value is never assumed from the click."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-settings-toggle",
                       _extract_script(_dashboard_html(True)), tmp_path)
    t = out["toggle"]
    assert t["dialog_open"] is True               # opened via the header button
    assert t["section_hidden"] is False           # admin mode: section visible
    assert t["mirrored"] is True                  # mirrors the polled server value
    assert t["state_posts"] == 3                  # exactly the three changes
    assert t["steps"][0] == {"checked": False,
                             "msg": "Public monitoring disabled.",
                             "msg_class": "msg ok", "msg_hidden": False}
    assert t["steps"][1]["checked"] is False      # failed save reverts
    assert t["steps"][1]["msg"] == "error: disk full"
    assert t["steps"][1]["msg_class"] == "msg err"
    assert t["steps"][2]["checked"] is True       # the retry succeeds
    assert t["steps"][2]["msg"] == "Public monitoring enabled."
    assert t["console_errors"] == []


@requires_node
def test_public_settings_dialog_hides_admin_section(tmp_path):
    """Public mode: the anonymous visitor opens the same dialog — the theme
    control is present, the owner-only admin section is NOT server-rendered
    at all (absent, never exposed — security review 23 December 2026) and
    the public page never writes the tab's navigation state."""
    from gateway.app import _dashboard_html
    out = _run_harness("public-settings",
                       _extract_script(_dashboard_html(True, public_mode=True)),
                       tmp_path)
    p = out["pub_settings"]
    assert p["open"] is True
    assert p["body_locked"] is True
    assert p["section_present"] is False           # admin control not rendered
    assert p["section_hidden"] is True             # ...so never exposed
    assert p["theme_present"] is True              # theme control stays available
    assert p["closed"] is True
    assert p["body_unlocked"] is True
    assert p["focus_restored"] is True
    assert p["nav_storage"] == {}                  # public mode never persists
    assert p["console_errors"] == []


def test_dashboard_brand_and_home_link():
    from gateway.app import _dashboard_html, _unlock_html
    for public in (True, False):
        html = _dashboard_html(True, public_mode=public)
        header = html.split('<header class="topbar">')[1].split("</header>")[0]
        # Owner directive (23 December 2026): [logo][page title][status
        # bubble][Fleet rates][Gateway Settings] on the left, the
        # authentication action on the right; the theme control moved into
        # the Gateway Settings dialog.
        positions = [header.index(part) for part in (
            '<svg', '<h1>Strata Gateway</h1>', 'bubble', 'id="fleet-rates-btn"',
            'id="gateway-settings-btn"', 'topbar-actions')]
        assert positions == sorted(positions)
        assert 'id="theme-select"' not in header        # dropdown gone
        assert 'aria-haspopup="dialog"' in header       # the button opens a dialog
        assert 'theme-segmented' not in header          # controls live in the dialog
        assert 'allow-public-monitoring' not in header
        assert 'viewBox="88 194 336 126"' in header
        assert 'height: 1cap' in html
        assert 'clip-path: inset(50%)' not in html
        assert 'width: min(92vw, 760px)' in html and 'table-layout: fixed' in html
        # The Gateway Settings dialog always carries the Color theme
        # segmented control (a browser-local preference, every mode).
        dialog = html.split('<dialog id="settings-modal"')[1].split('</dialog>')[0]
        for part in ('id="theme-segmented"', 'role="radiogroup"',
                     'data-theme-pref="system"', 'data-theme-pref="light"',
                     'data-theme-pref="dark"',
                     'aria-labelledby="theme-group-label"'):
            assert part in dialog, part
        # Security review (23 December 2026): the owner-only "Allow public
        # monitoring" section with its verbatim description is server-
        # rendered ONLY on the authenticated dashboard — the public page's
        # dialog never ships the admin control, not even hidden.
        admin_parts = ('id="allow-public-monitoring"', 'id="gateway-settings"',
                       'id="gateway-msg"')
        if public:
            for part in admin_parts:
                assert part not in dialog, part
            assert 'Allow anyone to view read-only' not in dialog
        else:
            for part in admin_parts:
                assert part in dialog, part
            assert ('Allow anyone to view read-only performance metrics, worker '
                    'availability and approved model and worker names. Applies '
                    'gateway-wide to every visitor and survives restarts.'
                    in dialog)
    for error in ("", "Invalid key"):
        home = _unlock_html(error).split('<a href="/" title="Home" aria-label="Home">')[1].split('</a>')[0]
        assert '<svg viewBox="0 0 24 24"' in home and '<path' in home
        assert "strataFlow" not in home


@requires_node
def test_config_bubble_invalid_state_and_diagnostics(tmp_path):
    """P1.5 layout: an invalid reload marks the bubble (invalid state), keeps
    the last valid configuration retained and expands the diagnostics below
    the header — the backend's path-qualified message is never doubled
    (the message already carries the path; the prefix is for parse errors
    that carry none)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-cfg-invalid",
                       _extract_script(_dashboard_html(True)), tmp_path)
    assert out["banner"]["class"] == "bubble bubble-config invalid"
    assert out["banner"]["text"] == (
        "Configuration invalid · Last valid configuration retained")
    assert out["cfg_details"]["hidden"] is False
    text = out["cfg_details"]["text"]
    assert "[ERROR] Reload failed — invalid configuration." in text
    assert "servers[0]: unknown keys bogus_key" in text
    assert "servers[0]: servers[0]:" not in text      # path not doubled
    assert "[INFO] Previous configuration remains active." in text
    # the fleet stays live on the last known good configuration
    assert "alpha" in out["servers"]
    assert out["console_errors"] == []


@requires_node
def test_config_bubble_restart_required_state(tmp_path):
    """P1.5 layout: restart-required fields take the bubble (restart state)
    and say so; the base status line is preserved verbatim in the
    diagnostics below the header."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-cfg-restart",
                       _extract_script(_dashboard_html(True)), tmp_path)
    assert out["banner"]["class"] == "bubble bubble-config restart"
    assert out["banner"]["text"] == "Restart required"
    assert out["cfg_details"]["hidden"] is False
    text = out["cfg_details"]["text"]
    assert "Configuration valid · Last reload:" in text   # base line kept
    assert "[INFO] Restart required for: listen, port." in text
    assert "alpha" in out["servers"]
    assert out["console_errors"] == []


# ---------------------------------------------------------------------------
# Security review (24 December 2026): the unreachable worker's OFFLINE
# verdict. The server-side health state is the source of truth; the label is
# the exact uppercase "OFFLINE" preceded by a decorative red status dot (a
# CSS ::before — never in the accessibility tree) and named explicitly by
# aria-label. Stale telemetry never reads as live, and recovery restores the
# live phase.
# ---------------------------------------------------------------------------

@requires_node
def test_unreachable_worker_offline_label(tmp_path):
    """An unreachable worker over stale generating telemetry shows the exact
    red "OFFLINE" label on its card and in the fleet rates row — no literal
    asterisk, no frozen rate, the stale marker beside the verdict."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-offline",
                       _extract_script(_dashboard_html(True)), tmp_path)
    off = out["offline"]["offline"]
    assert off["phase"] == "OFFLINE"             # exact label, no "*" prefix
    assert "*" not in off["phase"]
    assert "wc-offline" in off["phase_class"]    # the red dot + red text
    assert off["phase_aria"] == "Status: OFFLINE"
    assert off["rate"] == "\u2013"               # en dash, never frozen
    assert off["rate_class"] == "wc-rate none"
    assert "telemetry stale" in off["health"]
    # The fleet rates row agrees: the phase cell carries the same styling.
    assert out["offline"]["rates_offline_cell"] == "OFFLINE"
    assert 'class="wc-offline"' in out["offline"]["rates"]
    assert out["offline"]["console_errors"] == []


@requires_node
def test_offline_worker_recovery_restores_live_phase(tmp_path):
    """When the worker becomes reachable again the live phase and rate
    return, the OFFLINE styling and the aria-label are dropped."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-offline-recovery",
                       _extract_script(_dashboard_html(True)), tmp_path)
    off = out["offline"]["offline"]
    assert off["phase"] == "OFFLINE"             # the offline verdict first
    rec = out["offline"]["recovered"]
    assert rec["phase"] == "idle"                # live phase restored
    assert "wc-offline" not in rec["phase_class"]
    assert rec["phase_aria"] is None             # aria-label dropped
    assert rec["rate"] == "idle \u2014 no generation"
    assert out["offline"]["recovered_rates_offline_cell"] is None


@requires_node
def test_public_offline_label(tmp_path):
    """The anonymous snapshot carries the same exact "OFFLINE" verdict,
    styling and aria-label (the Monitor components are shared)."""
    from gateway.app import _dashboard_html
    out = _run_harness("public-offline",
                       _extract_script(_dashboard_html(True, public_mode=True)),
                       tmp_path)
    off = out["offline"]
    assert off["phase"] == "OFFLINE"
    assert "*" not in off["phase"]
    assert "wc-offline" in off["phase_class"]
    assert off["phase_aria"] == "Status: OFFLINE"
    assert off["console_errors"] == []


# ---------------------------------------------------------------------------
# Owner-approved fix (27 December 2026): the dashboard's "Apply to request"
# and "Save for next start" buttons. The write path transmits only changed,
# coerced keys behind an explicit confirmation and reports every outcome
# honestly — a failed write is never shown as saved, and an uncertain write
# is never replayed.
# ---------------------------------------------------------------------------

@requires_node
def test_settings_writes_send_only_changed_keys(tmp_path):
    """The Apply/Save write path (admin-settings-writes harness scenario).

    The complete settings vocabulary renders with metadata-typed controls
    even though the worker's defaults object holds only two keys; an
    untouched form submits NOTHING; a changed numeric string opens the
    NATIVE confirmation dialog — exact title, focus on Confirm, background
    locked — and Cancel, Escape and the backdrop all close without writing
    while keeping the draft and restoring focus to the Save button (a stale
    Confirm after Escape sends nothing); Confirm then sends exactly ONE
    request carrying ONLY the changed key; the save buttons are disabled
    while that write is in flight; a 422 states its per-key problems and
    keeps the draft; a 401 redirects to the unlock page; a 409 resyncs
    instead of wedging; a network failure is reported as uncertain and never
    replayed; and the config scope stays strictly isolated — it opens its
    own exact title and sends only its own changed persisted key, never a
    shared key and never a null for an untouched field (which is what used
    to clear unrelated persisted model configuration)."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-settings-writes",
                       _extract_script(_dashboard_html(True)), tmp_path)
    w = out["writes"]

    # 1. Complete vocabulary with controls typed by their declared metadata.
    v = w["controls"]
    assert v["dialog_tag"] == "DIALOG"                     # native <dialog>
    assert v["dialog_labelledby"] == "settings-confirm-title"
    assert v["temperature_type"] == "number"               # decimals allowed
    assert v["temperature_step"] == "any" and v["temperature_kind"] == "number"
    assert v["seed_type"] == "number" and v["seed_step"] == "1"
    assert v["seed_placeholder"] == "inherited"            # absent key marked
    assert v["effort_tag"] == "SELECT"                     # enum -> select
    assert v["effort_choices"] == "low,medium,high"        # every choice
    assert v["effort_options"] == 4 and v["effort_blank"] == "inherited"
    assert v["bool_tag"] == "SELECT" and v["bool_options"] == 3
    assert v["path_type"] == "text" and v["alias_type"] == "text"
    assert v["alias_value"] == "llama,qwen"                # names form
    assert v["attn_tag"] == "SELECT" and v["attn_options"] == 4
    assert v["attn_value"] == "auto"                       # native choices

    # 2. An untouched form submits nothing at all — the dialog never opens.
    u = w["untouched"]
    assert u["msg"] == "nothing to save" and "err" in u["msg_class"]
    assert not u["dialog_open"] and u["posts"] == 0

    # 3. The dialog names the worker, the scope, old -> new and the
    #    lifetime effect, focuses Confirm, locks the background, and sends
    #    nothing before it is confirmed.
    c = w["confirm"]
    assert c["shown"] and c["posts"] == 0
    assert c["title"] == "Apply to request \u00b7 alpha \u00b7 shared defaults"
    assert "Apply to request" in c["text"] and "alpha" in c["text"]
    assert "shared defaults" in c["text"]
    assert "temperature: 0.7 \u2192 0.5" in c["text"]
    assert "subsequent requests" in c["text"]
    assert c["focus_on_confirm"] and c["body_locked"]

    # 4. Cancel: closes with no write, keeps the draft, unlocks the
    #    background and returns focus to the Save button.
    x = w["cancel"]
    assert not x["open"] and x["posts"] == 0
    assert x["draft_kept"] and x["focus_restored"] and x["body_unlocked"]

    # 5. Escape (the dialog's native cancel event): same close, and the
    #    stale Confirm button left in the closed dialog sends NOTHING.
    e = w["escape"]
    assert not e["open"] and e["posts"] == 0 and e["stale_confirm_sent"] == 0
    assert e["draft_kept"] and e["focus_restored"]

    # 6. A backdrop click cancels exactly like Cancel.
    b = w["backdrop"]
    assert not b["open"] and b["posts"] == 0
    assert b["draft_kept"] and b["focus_restored"]

    # 7. While the (delayed) write is in flight the buttons are disabled and
    #    the dialog is closed; exactly ONE request follows.
    assert w["inflight"]["save_disabled"] and not w["inflight"]["dialog_open"]
    a = w["apply"]
    assert a["posts"] == 1
    assert a["body"]["confirm"] is True and a["body"]["revision"] == 1
    # ONLY the changed key, coerced to a NUMBER (not the form string "0.5"),
    # and never a null for an untouched field.
    assert a["body"]["changes"] == {"temperature": 0.5}
    assert isinstance(a["body"]["changes"]["temperature"], float)
    assert a["msg"] == "saved revision 2: temperature"
    assert "err" not in a["msg_class"]
    assert a["save_reenabled"]

    # 8. A refused write (422) states its per-key problems, keeps the typed
    #    draft and never reports success.
    r = w["rejected"]
    assert r["posts"] == 2 and "err" in r["msg_class"]
    assert "expected a number" in r["msg"] and "temperature" in r["msg"]
    assert r["draft_kept"] and not r["dialog_open"]

    # 9. An expired session redirects to the unlock page — never "saved".
    un = w["unauthorized"]
    assert un["posts"] == 3 and un["redirected"]
    assert "session expired" in un["msg"] and "err" in un["msg_class"]

    # 10. A stale revision (409) is reported and resynced, never wedged.
    s = w["stale"]
    assert s["posts"] == 4 and "err" in s["msg_class"]
    assert "revision moved on" in s["msg"]

    # 11. A network failure is UNCERTAIN (never success) and never replayed.
    n = w["network"]
    assert n["posts"] == 5 and n["replayed"] == 0
    assert "may or may not" in n["msg"] and "err" in n["msg_class"]

    # 12. The config scope: its OWN dialog with the exact title and the
    #     next-model-start lifetime, and a request carrying ONLY its changed
    #     persisted key — no shared key, no untouched field, no scope
    #     crossover.
    cc = w["config_confirm"]
    assert cc["shown"] and cc["posts"] == 0
    assert cc["title"] == ("Save for next start \u00b7 alpha \u00b7 "
                           "persisted model configuration")
    assert "Save for next start" in cc["text"] and "alpha" in cc["text"]
    assert "persisted model configuration" in cc["text"]
    assert "NEXT model start" in cc["text"]
    assert "model_path: /models/alpha.gguf \u2192 /models/new.gguf" in cc["text"]
    cfg = w["config"]
    assert cfg["posts"] == 1
    assert cfg["body"] == {"confirm": True, "revision": 2,
                           "changes": {"model_path": "/models/new.gguf"}}
    assert "saved revision 3" in cfg["msg"] and "err" not in cfg["msg_class"]
    assert w["console_errors"] == []


@requires_node
def test_settings_typed_controls_and_explicit_reset(tmp_path):
    """Metadata-driven controls (admin-settings-controls harness scenario).

    Every declared kind renders its control — number (step any) and integer
    (step 1) inputs, enum and bool selects with every allowed choice, a
    native-choices select and a names text input — and a save submits only
    the edited keys with their COERCED types: 0.5 as a number, an explicit
    0 preserved (never null, never omitted), the enum as its word and the
    bool select as a real boolean, while the untouched inherited top_p is
    omitted from the payload. An invalid numeric value is rejected locally
    with a per-key message and ZERO requests (the dialog never opens and
    the typed text stays). An explicit Reset on a held persisted value is
    sent as null, and the config payload carries only its two edited keys —
    the untouched model_path stays out."""
    from gateway.app import _dashboard_html
    out = _run_harness("admin-settings-controls",
                       _extract_script(_dashboard_html(True)), tmp_path)
    c = out["controls"]

    # 1. Controls rendered from kind/choices metadata.
    r = c["rendered"]
    assert r["temperature"] == {"tag": "INPUT", "type": "number",
                                "step": "any"}
    assert r["top_p"]["tag"] == "INPUT" and r["top_p"]["type"] == "number"
    assert r["top_p"]["value"] == "0.9"          # held value rendered
    assert r["top_p"]["placeholder"] is None     # NOT inherited
    assert r["seed"] == {"tag": "INPUT", "type": "number", "step": "1",
                         "placeholder": "inherited"}   # absent -> inherited
    assert r["effort"]["tag"] == "SELECT"
    assert r["effort"]["options"] == ["", "low", "medium", "high"]
    assert r["effort"]["blank_label"] == "inherited"
    assert r["effort"]["value"] == "" and not r["effort"]["selected"]
    assert r["bool"]["tag"] == "SELECT"
    assert r["bool"]["options"] == ["", "true", "false"]
    assert r["bool"]["value"] == ""
    assert r["aliases"] == {"tag": "INPUT", "type": "text",
                            "value": "llama,qwen"}
    assert r["attention"]["tag"] == "SELECT"
    assert r["attention"]["options"] == ["", "auto", "sdpa", "flash"]
    assert r["attention"]["value"] == "auto"     # native choices rendered

    # 2. Coerced payload types behind the confirmation; untouched top_p
    #    omitted; nothing sent before Confirm.
    conf = c["settings_confirm"]
    assert conf["open"] and conf["posts"] == 0
    assert "temperature: 0.7 \u2192 0.5" in conf["text"]
    assert "seed: (clear / inherit) \u2192 0" in conf["text"]
    assert "reasoning_effort: (clear / inherit) \u2192 high" in conf["text"]
    assert ("experimental_speed_projection: (clear / inherit) \u2192 false"
            in conf["text"])
    w = c["settings_write"]
    assert w["posts"] == 1 and "err" not in w["msg_class"]
    body = w["body"]
    assert body["confirm"] is True and body["revision"] == 1
    changes = body["changes"]
    assert set(changes) == {"temperature", "seed", "reasoning_effort",
                            "experimental_speed_projection"}
    assert changes["temperature"] == 0.5 and isinstance(changes["temperature"],
                                                        float)
    assert changes["seed"] == 0                  # explicit zero survives
    assert isinstance(changes["seed"], int) and changes["seed"] is not None
    assert changes["reasoning_effort"] == "high"
    assert changes["experimental_speed_projection"] is False  # real boolean

    # 3. An invalid numeric value: local per-key rejection, ZERO new
    #    requests, the dialog never opens and the typed text stays.
    inv = c["invalid"]
    assert inv["posts"] == 1                     # unchanged: nothing sent
    assert "invalid value" in inv["msg"] and "expected a number" in inv["msg"]
    assert "err" in inv["msg_class"] and not inv["dialog_open"]
    assert inv["field_kept"]

    # 4. Explicit Reset clears the control in place before the save.
    assert c["reset"]["aliases_tag"] == "INPUT"
    assert c["reset"]["aliases_value"] == ""

    # 5. The config save confirms old -> new (clear/inherit labels) and
    #    sends ONLY its two edited keys: the explicit clear as null and the
    #    native-choice change; untouched model_path stays out.
    cc = c["config_confirm"]
    assert cc["open"] and cc["posts"] == 0
    assert "aliases: llama, qwen \u2192 (clear / inherit)" in cc["text"]
    assert "attention: auto \u2192 flash" in cc["text"]
    cfg = c["config_write"]
    assert cfg["posts"] == 1 and "err" not in cfg["msg_class"]
    assert cfg["body"] == {"confirm": True, "revision": 2,
                           "changes": {"aliases": None,
                                       "attention": "flash"}}
    assert c["console_errors"] == []
