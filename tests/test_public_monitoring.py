"""P1.7 follow-up: the persistent public-monitoring toggle.

Covers the owner decision of 21 December 2026:

- ``gateway/state.py`` — the gateway-managed ``gateway.state.json`` beside
  the owner's config: loaded ONCE at startup, strict boolean validation,
  missing/invalid/corrupted/unreadable fails CLOSED to disabled, atomic
  replacement, enabling persists BEFORE it applies, disabling revokes
  immediately and only then warns when the write failed.
- ``POST/GET /admin/state`` — owner-only, strict boolean body, Origin
  validation for browser changes, effective value + saved flag + warning,
  never a path or a raw traceback.
- Single-port gating — with the toggle OFF anonymous visitors get the
  disabled notice page (browsers) or 401 ``public_monitoring_disabled``
  (API clients) on the monitoring paths, while ``/health``, ``/v1/models``
  and inference authentication stay independent of the toggle;
  authenticated clients bypass the toggle. With the toggle ON the SAME
  Monitor page renders for anonymous visitors (one implementation).
- Legacy dual mode — the ONE shared ``RuntimeState`` instance gates the
  public listener too, and the toggle endpoint on the private listener
  applies gateway-wide.
"""
import json
import time

import aiohttp
import pytest

from gateway.app import build_listeners
from gateway.config import validate_config
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from gateway.state import (ALLOW_PUBLIC_MONITORING, RuntimeState,
                           state_path_for)
from tests.conftest import ID_SECRET, start_app, start_mock

AUTH = {"Authorization": "Bearer test-owner-key"}
HTML = {"Accept": "text/html,application/xhtml+xml"}
BACKEND_KEY = "backend-secret-42"


# ---------------------------------------------------------------------------
# RuntimeState unit behaviour
# ---------------------------------------------------------------------------

def test_state_path_beside_config(tmp_path):
    cfg = tmp_path / "gateway.json"
    assert state_path_for(str(cfg)) == str(tmp_path / "gateway.state.json")
    assert state_path_for("") == ""            # memory-only mode


def test_missing_state_file_fails_closed(tmp_path):
    """A missing file is the normal first run: disabled, silently."""
    st = RuntimeState(str(tmp_path / "gateway.state.json"))
    st.load()
    assert st.allow_public_monitoring is False
    assert st.load_problem is None             # missing is not a problem


def test_invalid_state_files_fail_closed(tmp_path):
    """Invalid, corrupted or wrong-typed values all fail closed to
    disabled with an actionable local warning; unknown extra keys are
    ignored (forward compatibility)."""
    path = tmp_path / "gateway.state.json"
    bad = [
        '{"allow_public_monitoring": "true"}',   # string, not boolean
        '{"allow_public_monitoring": 1}',        # int, not boolean
        '{"allow_public_monitoring": null}',     # null
        "{}",                                    # missing key
        "not json at all",                       # corrupted
        "[1, 2]",                                # not an object
        "null",                                  # not an object
    ]
    for raw in bad:
        path.write_text(raw, encoding="utf-8")
        st = RuntimeState(str(path))
        st.load()
        assert st.allow_public_monitoring is False
        assert st.load_problem, raw             # a warning is recorded
    # A valid object with an unknown extra key still applies.
    path.write_text('{"allow_public_monitoring": true, "future": 7}',
                    encoding="utf-8")
    st = RuntimeState(str(path))
    st.load()
    assert st.allow_public_monitoring is True
    assert st.load_problem is None


def test_state_persistence_roundtrip(tmp_path):
    path = str(tmp_path / "gateway.state.json")
    st = RuntimeState(path)
    st.load()
    saved, warning = st.update(True)
    assert saved and warning is None
    assert st.allow_public_monitoring is True
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == {ALLOW_PUBLIC_MONITORING: True}
    # A fresh instance sees the persisted value (restart persistence).
    st2 = RuntimeState(path)
    st2.load()
    assert st2.allow_public_monitoring is True
    saved, warning = st2.update(False)
    assert saved and warning is None
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == {ALLOW_PUBLIC_MONITORING: False}


def test_enable_persists_before_it_applies(tmp_path):
    """Enabling that fails to persist leaves public monitoring disabled
    and reports a warning; once the directory exists it applies."""
    st = RuntimeState(str(tmp_path / "missing" / "gateway.state.json"))
    st.load()
    saved, warning = st.update(True)
    assert saved is False
    assert warning and "could not save" in warning
    assert st.allow_public_monitoring is False   # never enabled on failure
    (tmp_path / "missing").mkdir()
    saved, warning = st.update(True)
    assert saved and warning is None
    assert st.allow_public_monitoring is True


def test_disable_revokes_immediately_then_warns(tmp_path):
    """Disabling revokes access even when the write fails; the warning
    says so and the value never comes back."""
    path = tmp_path / "gateway.state.json"
    path.write_text('{"allow_public_monitoring": true}', encoding="utf-8")
    st = RuntimeState(str(path))
    st.load()
    assert st.allow_public_monitoring is True
    import shutil
    shutil.rmtree(tmp_path)                     # the directory is gone
    saved, warning = st.update(False)
    assert saved is False
    assert st.allow_public_monitoring is False  # revoked regardless
    assert warning and "revoked" in warning


def test_memory_only_state_mode():
    """An empty path keeps the state in memory only (tests/harnesses
    never touch the disk)."""
    st = RuntimeState("")
    st.load()
    assert st.allow_public_monitoring is False
    saved, warning = st.update(True)
    assert saved and warning is None
    assert st.allow_public_monitoring is True
    with pytest.raises(TypeError):
        st.update("yes")                        # strict boolean


# ---------------------------------------------------------------------------
# Integration: single-port mode (default)
# ---------------------------------------------------------------------------

async def stack(make_config, tmp_path, dual=False, **overrides):
    """One mock backend + listeners built through the production path, with
    the runtime state persisted beside a real config path."""
    mock_runner, mock_origin, _ = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key=BACKEND_KEY))
    servers = [{"name": "alpha", "origin": mock_origin,
                "api_key": BACKEND_KEY}]
    data = {"api_key": "test-owner-key", "servers": servers, **overrides}
    if dual:
        data["public_read_only_port"] = 18085
    cfg = validate_config(data, env={})
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    config_path = str(tmp_path / "gateway.json")
    # The owner config exists (the gateway never writes it back — the test
    # below proves the toggle never touches it).
    with open(config_path, "w", encoding="utf-8") as fh:
        json.dump({"api_key": "test-owner-key",
                   "servers": [{"name": "alpha", "origin": mock_origin,
                                "api_key": BACKEND_KEY}]}, fh)
    runtime = RuntimeState(state_path_for(config_path))
    runtime.load()                              # missing -> disabled
    listeners = build_listeners(cfg, registry, metrics, proxy, session,
                                runtime)
    runners = []
    origins = []
    for app, _host, _port in listeners:
        runner, origin = await start_app(app, handler_cancellation=True)
        runners.append(runner)
        origins.append(origin)
    return dict(mock_runner=mock_runner, mock_origin=mock_origin, cfg=cfg,
                session=session, registry=registry, metrics=metrics,
                proxy=proxy, runtime=runtime, config_path=config_path,
                runners=runners, origins=origins,
                priv_origin=origins[0],
                pub_origin=origins[1] if len(origins) > 1 else None)


async def teardown(h):
    for runner in h["runners"]:
        await runner.cleanup()
    await h["mock_runner"].cleanup()
    await h["registry"].stop()
    await h["metrics"].stop()
    await h["session"].close()


def _state_file(h):
    with open(h["config_path"].replace("gateway.json",
                                       "gateway.state.json"),
              encoding="utf-8") as fh:
        return json.load(fh)


async def test_disabled_by_default_blocks_anonymous_monitoring(make_config,
                                                                tmp_path):
    """Fresh gateway (no state file): public monitoring is OFF. Anonymous
    visitors get the disabled notice (browsers) or 401 (API clients) on the
    monitoring paths; discovery, health and inference stay independent."""
    h = await stack(make_config, tmp_path)
    try:
        async with aiohttp.ClientSession() as s:
            # Browser navigations: the disabled notice page.
            for path in ("/", "/dashboard"):
                async with s.get(h["priv_origin"] + path,
                                 headers=HTML) as resp:
                    assert resp.status == 200
                    text = await resp.text()
                assert "Public monitoring is disabled." in text
                assert "/admin/unlock" in text    # sign-in offered
                assert "Sign out" not in text     # anonymous visitor
            # API clients: structured 401, never a silent downgrade.
            for path in ("/public/overview", "/gateway/public/metrics"):
                async with s.get(h["priv_origin"] + path) as resp:
                    assert resp.status == 401
                    assert (await resp.json())["error"]["code"] == \
                        "public_monitoring_disabled"
            # Independent of the toggle: health and model discovery stay open.
            async with s.get(h["priv_origin"] + "/health") as resp:
                assert resp.status == 200
            async with s.get(h["priv_origin"] + "/v1/models") as resp:
                assert resp.status == 200
            # Authenticated clients bypass the toggle entirely.
            async with s.get(h["priv_origin"] + "/public/overview",
                             headers=AUTH) as resp:
                assert resp.status == 200
            async with s.get(h["priv_origin"] + "/admin/servers",
                             headers=AUTH) as resp:
                body = await resp.json()
            assert body["allow_public_monitoring"] is False
    finally:
        await teardown(h)


async def test_owner_toggle_gates_monitoring_and_persists(make_config,
                                                           tmp_path):
    """The authenticated owner flips the toggle through /admin/state: it
    applies immediately (no restart), persists into gateway.state.json and
    survives a reload of the state file."""
    h = await stack(make_config, tmp_path)
    try:
        async with aiohttp.ClientSession() as s:
            # Anonymous: blocked while disabled.
            async with s.get(h["priv_origin"] + "/public/overview") as resp:
                assert resp.status == 401
            # Owner enables it.
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers=AUTH) as resp:
                assert resp.status == 200
                body = await resp.json()
            assert body["allow_public_monitoring"] is True
            assert body["saved"] is True
            assert body["warning"] is None
            assert _state_file(h) == {"allow_public_monitoring": True}
            # Anonymous: monitoring is live, one Monitor implementation.
            async with s.get(h["priv_origin"] + "/public/overview") as resp:
                assert resp.status == 200
            async with s.get(h["priv_origin"] + "/dashboard",
                             headers=HTML) as resp:
                text = await resp.text()
            assert "var PUBLIC_MODE = true;" in text
            assert "Public monitoring" in text
            # P1.5 layout: the far-right action group carries the Sign in
            # control (single-port mode) and no sign-out control (the sign-out
            # POST form, security review 24 December 2026, is admin-only —
            # the JS selector below mentions the route in every mode, so the
            # rendered form tag is what the assertion must key on).
            assert '<a href="/admin/unlock" class="btn btn-signin">Sign in</a>' in text
            assert '<form method="post" action="/admin/logout"' not in text
            # The owner's own dashboard still renders (admin mode).
            async with s.get(h["priv_origin"] + "/admin",
                             headers=AUTH) as resp:
                text = await resp.text()
            assert "var PUBLIC_MODE = false;" in text
            assert "Allow public monitoring" in text   # the toggle card
            # Owner disables it: revoked immediately and persisted.
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": False},
                              headers=AUTH) as resp:
                body = await resp.json()
            assert body["allow_public_monitoring"] is False
            assert body["saved"] is True
            assert _state_file(h) == {"allow_public_monitoring": False}
            async with s.get(h["priv_origin"] + "/dashboard",
                             headers=HTML) as resp:
                text = await resp.text()
            assert "Public monitoring is disabled." in text
        # A restart re-reads the persisted state (loaded once at startup).
        st = RuntimeState(state_path_for(h["config_path"]))
        st.load()
        assert st.allow_public_monitoring is False
    finally:
        await teardown(h)


async def test_admin_state_endpoint_contract(make_config, tmp_path):
    """/admin/state: owner-only, strict boolean body, Origin validation,
    effective value + saved flag + warning — never a path or traceback."""
    h = await stack(make_config, tmp_path)
    try:
        async with aiohttp.ClientSession() as s:
            # Anonymous: 401 (API client) — the endpoint is owner-only.
            async with s.get(h["priv_origin"] + "/admin/state") as resp:
                assert resp.status == 401
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True}) as resp:
                assert resp.status == 401        # no credentials
            # Owner GET: the current value and the state file NAME (never
            # the full path).
            async with s.get(h["priv_origin"] + "/admin/state",
                             headers=AUTH) as resp:
                assert resp.status == 200
                body = await resp.json()
            assert body["allow_public_monitoring"] is False
            assert body["state_file"] == "gateway.state.json"
            assert h["config_path"] not in json.dumps(body)
            # Strict bodies.
            for bad in ({"allow_public_monitoring": "true"},
                        {"allow_public_monitoring": 1},
                        {"allow_public_monitoring": None},
                        {"other": True},
                        {}):
                async with s.post(h["priv_origin"] + "/admin/state",
                                  json=bad, headers=AUTH) as resp:
                    assert resp.status == 400, bad
                    assert (await resp.json())["error"]["code"] == \
                        "invalid_body"
            async with s.post(h["priv_origin"] + "/admin/state",
                              data="not json", headers=AUTH) as resp:
                assert resp.status == 400
            # Origin mismatch: browser state changes are Origin-validated.
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers={**AUTH, "Origin": "http://evil.example"},
                              data=None) as resp:
                assert resp.status == 403
                assert (await resp.json())["error"]["code"] == \
                    "origin_mismatch"
            # A matching Origin is accepted.
            host = h["priv_origin"]
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers={**AUTH, "Origin": host}) as resp:
                assert resp.status == 200
                assert (await resp.json())["saved"] is True
    finally:
        await teardown(h)


async def test_dual_mode_shared_state_gates_public_listener(make_config,
                                                             tmp_path):
    """Legacy dual mode: ONE shared RuntimeState instance. The toggle set
    through the private listener gates the public listener's monitoring
    surface, and the public listener never offers unlock."""
    h = await stack(make_config, tmp_path, dual=True)
    try:
        async with aiohttp.ClientSession() as s:
            # Public listener while disabled: notice page, no unlock.
            async with s.get(h["pub_origin"] + "/dashboard",
                             headers=HTML) as resp:
                assert resp.status == 200
                text = await resp.text()
            assert "Public monitoring is disabled." in text
            assert "/admin/unlock" not in text    # read-only, no unlock
            async with s.get(h["pub_origin"] + "/public/overview") as resp:
                assert resp.status == 401
            # Discovery stays open on the public listener regardless.
            async with s.get(h["pub_origin"] + "/v1/models") as resp:
                assert resp.status == 200
            # Owner enables through the PRIVATE listener.
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers=AUTH) as resp:
                assert (await resp.json())["saved"] is True
            # The public listener now serves the unified Monitor page.
            async with s.get(h["pub_origin"] + "/dashboard",
                             headers=HTML) as resp:
                text = await resp.text()
            assert "var PUBLIC_MODE = true;" in text
            # P1.5 layout: the status bubble carries the public-monitoring
            # indicator; the legacy public listener offers no unlock, so the
            # action group renders no authentication control at all.
            assert "Public monitoring" in text
            assert '<a href="/admin/unlock" class="btn btn-signin">Sign in</a>' not in text
            assert '<form method="post" action="/admin/logout"' not in text
            async with s.get(h["pub_origin"] + "/public/overview") as resp:
                assert resp.status == 200
            # And the private listener keeps reporting the shared value.
            async with s.get(h["priv_origin"] + "/admin/servers",
                             headers=AUTH) as resp:
                body = await resp.json()
            assert body["allow_public_monitoring"] is True
    finally:
        await teardown(h)


async def test_public_overview_strictly_validates_worker_payload(make_config,
                                                                 tmp_path):
    """R2 (P0, 23 December 2026): reviewer reproduction — an extra field in
    ``hardware.gpu_pcie_bottleneck`` reached anonymous ``/public/overview``
    in BOTH listener modes. Now every approved nested field and type is
    strictly validated over the shared sample: the bottleneck object keeps
    only its approved integer fields (unknown keys and wrong-typed values
    are dropped), wrong-typed live fields are omitted, non-finite readings
    become explicit unavailable values, and the safe names and valid
    monitoring stay intact — in single-port AND legacy dual mode."""
    for dual in (False, True):
        h = await stack(make_config, tmp_path, dual=dual)
        try:
            # The owner enables public monitoring through the toggle.
            async with aiohttp.ClientSession() as s:
                async with s.post(h["priv_origin"] + "/admin/state",
                                  json={"allow_public_monitoring": True},
                                  headers=AUTH) as resp:
                    assert (await resp.json())["saved"] is True
            # A deterministic worker sample: the harness does not run the
            # metrics poller, so apply() is the only writer of the sample.
            h["metrics"].apply("alpha", {
                "engine": {"model": "qwen4-iq3-s", "max_context": 131072,
                           "version": "mock-0.1", "kv": "int8", "gen": 1,
                           "drafting": "leak", "cvec": 0, "spec": 5},
                "requests": [{"time": 10, "id": "leak", "finish": "leak",
                              # The safe caller projection must stay PRIVATE:
                              # if any of this reached the public entry the
                              # "leak" assertion below would fire.
                              "caller": {"client": "leak-client",
                                         "ip": "10.0.0.leak"}},
                             {"time": float("inf"), "finish": "stop"}],
                "live": {
                    "state": "idle", "phase": "leak", "queued": 0,
                    "prompt_tokens": 12, "generated": 0, "max_tokens": 4096,
                    "reused": 0, "elapsed_s": 0.0, "tok_s": 12.5,
                    "tok_s_mean": 12.5, "prefill_tok_s_mean": 30.0,
                    "tok_s_window_s": 2.0,
                    # Wrong-typed approved fields — omitted, never raw.
                    "prompt_read": "12",           # string, not int
                    "prompt_total": True,          # bool, not int
                    # Unexpected values — never pass through.
                    "unexpected": {"nested": {"deep": "leak"}},
                    "note": "prompt text must not leak",
                },
                "hardware": {
                    "gpu_util": float("nan"),      # non-finite -> unavailable
                    "gpu_temp": 41.0, "gpu_power": 12.0,
                    "gpu_power_limit": 100.0,
                    "gpu_mem_used": 1024, "gpu_mem_total": 2048,
                    "gpu_pcie_bottleneck": {
                        "card": 0, "gen": 4, "width": 16,   # approved ints
                        "gen_max": "4",                     # wrong type
                        "width_max": True,                  # bool
                        "extra": {"nested": "leak"},        # unknown key
                    },
                    "cpu": 7.0, "ram_used": 4096, "ram_total": 8192,
                },
                "totals": {"requests": 3, "prompt_tokens": 36,
                           "output_tokens": 120, "prompt_ms": 900.0,
                           "decode_ms": 12000.0},
                "conversation_cache": {"enabled": True, "parked": 0,
                                       "bytes": 0, "last_event": "leak"},
            }, time.time())
            # The anonymous monitoring surface: the single-port listener
            # serves it directly; in legacy dual mode the PUBLIC listener
            # serves it (the private listener keeps the admin surface).
            origins = [h["pub_origin"]] if dual else [h["priv_origin"]]
            for origin in origins:
                async with aiohttp.ClientSession() as s:
                    async with s.get(origin + "/public/overview") as resp:
                        assert resp.status == 200
                        data = await resp.json()
                    async with s.get(origin + "/gateway/public/metrics") as resp:
                        assert resp.status == 200
                        assert "leak" not in await resp.text()
                entry = data["servers"][0]
                assert entry["engine"]["cvec"] == 0
                assert entry["engine"]["spec"] == 5
                assert entry["last_request"]["time"] == 10
                # Safe names and valid monitoring stay intact.
                assert entry["name"] == "alpha"
                assert entry["health"] == "ready"
                assert entry["models"][0]["id"]
                # The live block: valid values preserved, invalid omitted.
                live = entry["live"]
                assert live["state"] == "idle"
                assert live["tok_s"] == 12.5
                assert live["prompt_tokens"] == 12
                assert "prompt_read" not in live
                assert "prompt_total" not in live
                assert "unexpected" not in live
                assert "note" not in live
                # The hardware block: strictly typed at ingest.
                hw = entry["hardware"]
                assert hw["gpu_util"] is None            # NaN unavailable
                assert hw["gpu_temp"] == 41.0
                assert hw["gpu_pcie_bottleneck"] == {"card": 0, "gen": 4,
                                                    "width": 16}
                # Totals and cache: typed and bounded.
                assert entry["totals"]["requests"] == 3
                assert entry["conversation_cache"]["enabled"] is True
                # No raw leak anywhere in the entry.
                assert "leak" not in json.dumps(entry)
        finally:
            await teardown(h)


async def test_public_overview_route_reflects_new_samples(make_config,
                                                          tmp_path):
    """The public route serves the CACHED snapshot (``public_overview``): a new
    metrics sample invalidates it and the next poll reflects the new data — no
    stale payload, and no per-request full rebuild (security review follow-up,
    25 December 2026)."""
    h = await stack(make_config, tmp_path)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers=AUTH) as resp:
                assert (await resp.json())["saved"] is True
        # Sample A: idle.
        h["metrics"].apply("alpha", {
            "engine": {"version": "mock-0.1"},
            "live": {"state": "idle", "generated": 0, "prompt_tokens": 0},
            "requests": []}, time.time())
        async with aiohttp.ClientSession() as s:
            async with s.get(h["priv_origin"] + "/public/overview") as resp:
                data = await resp.json()
        assert data["servers"][0]["state"] == "idle"
        assert data["servers"][0]["health"] == "ready"
        # Sample B: generating — the cached snapshot must invalidate.
        h["metrics"].apply("alpha", {
            "engine": {"version": "mock-0.1"},
            "live": {"state": "generating", "generated": 42,
                     "prompt_tokens": 10},
            "requests": []}, time.time())
        async with aiohttp.ClientSession() as s:
            async with s.get(h["priv_origin"] + "/public/overview") as resp:
                data = await resp.json()
        entry = data["servers"][0]
        assert entry["state"] == "generating"
        assert entry["live"]["generated"] == 42
    finally:
        await teardown(h)


async def test_toggle_state_is_gateway_wide_not_per_session(make_config,
                                                             tmp_path):
    """Every browser session and listener sees the SAME state: a second
    session polling /admin/servers reports the value the owner just set,
    and browser storage is never the authoritative source (the payload
    carries it)."""
    h = await stack(make_config, tmp_path)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(h["priv_origin"] + "/admin/state",
                              json={"allow_public_monitoring": True},
                              headers=AUTH) as resp:
                assert (await resp.json())["saved"] is True
            async with aiohttp.ClientSession() as s2:   # a second session
                async with s2.get(h["priv_origin"] + "/admin/servers",
                                  headers=AUTH) as resp:
                    body = await resp.json()
                assert body["allow_public_monitoring"] is True
        # The state file is the only persistence: no gateway.json write.
        with open(h["config_path"], encoding="utf-8") as fh:
            assert "allow_public_monitoring" not in fh.read()
    finally:
        await teardown(h)
