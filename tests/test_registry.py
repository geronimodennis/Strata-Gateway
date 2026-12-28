"""Registry discovery, states, admission and the model-swap guard.

Runs against real in-process mock Strata servers (two of them, per the plan's
duplicate-ID and swap gates).
"""
import asyncio
import time
from dataclasses import replace

import aiohttp
import pytest

from gateway.mock_server import MockModel, MockState
from gateway.registry import (Registry, ServerInfo, ServerState, ServerUnavailable,
                              StaleIdentity, UnknownModel, Route, AmbiguousIdError,
                              WORKER_IDENTITY_OK, WORKER_IDENTITY_STALE,
                              WORKER_IDENTITY_UNKNOWN,
                              _effort_levels_from_template, _native_caps_from_props,
                              _selected_effort)
from tests.conftest import (ID_SECRET, free_port, pid, start_app, start_broken,
                            start_mock, start_mock_on_port)


async def probe_until(reg, predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        snap = reg.snapshot()
        if predicate(snap):
            return snap
        await asyncio.sleep(0.05)
    raise AssertionError("predicate never satisfied")


async def test_discovery_publishes_stable_ids_and_limits(two_servers, make_config):
    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert set(snap.routes) == {pid("alpha", "qwen4-iq3-s"), pid("beta", "qwen4-iq3-s")}
        route = snap.routes[pid("alpha", "qwen4-iq3-s")]
        assert route.model_id == "qwen4-iq3-s"
        assert route.context == 131072 and route.output_limit == 131064
        assert snap.server("alpha").state == ServerState.READY
        admitted, admitted_server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
        assert admitted.server == "alpha" and admitted.model_id == "qwen4-iq3-s"
        assert admitted_server.name == "alpha"       # pinned server entry
    finally:
        await reg.stop()


async def test_discovery_stores_native_entry_and_safe_label(two_servers,
                                                             make_config):
    """P1.13 revision: every route carries the worker's OWN /v1/models entry
    (sanitized server-side) and the safe human-readable native label derived
    from the native id. The raw id stays server-side on the route for
    upstream routing; no approved config label exists yet."""
    (origin_a, _st_a), (_origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        route = snap.routes[pid("alpha", "qwen4-iq3-s")]
        assert route.model_id == "qwen4-iq3-s"        # raw id routes upstream
        assert route.native is not None               # native entry stored
        assert route.native["id"] == "qwen4-iq3-s"    # native entry kept
        assert route.native["owned_by"] == "strata"
        assert route.native_label == "qwen4-iq3-s"    # safe native id
        assert route.display_name is None             # no approved label
    finally:
        await reg.stop()


async def test_infrastructure_native_id_gets_no_label(make_config):
    """P1.13 revision: a native model id that carries an upstream address
    itself never becomes a client-facing label — the owner is warned
    server-side and clients fall back to the opaque public ID. The raw id
    still routes upstream."""
    runner, origin, _state = await start_mock(
        MockState(label="alpha", models=[MockModel("10.0.0.8:8080")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        route = snap.routes[pid("alpha", "10.0.0.8:8080")]
        assert route.native_label is None             # address never labels
        assert route.model_id == "10.0.0.8:8080"      # raw id still routes
        assert route.display_name is None
    finally:
        await reg.stop()


def _case_of(override):
    """Integer index of an /status override inside the expected-outcome list:
    0=idle 1=busy 2=401 3=403 4=404 5=405 6=503 7=empty-200."""
    code, payload = override
    if code == 200:
        if payload == {}:
            return 7
        return 1 if payload.get("busy") else 0
    return {401: 2, 403: 3, 404: 4, 405: 5, 503: 6}[code]


@pytest.mark.parametrize("status_override", [
    (200, {"busy": False, "phase": "idle"}),
    (200, {"busy": True, "phase": "decode"}),
    (401, None),
    (403, None),
    (404, None),
    (405, None),
    (503, None),
    (200, {}),
])
async def test_status_probe_outcomes_are_independent_of_discovery(
        make_config, status_override):
    """P1.8: discovery proves reachability, authorization and the catalog;
    the /status answer refines the generation phase WITHOUT masking a failure
    as READY. Independent combinations of a working discovery with failed or
    absent monitoring:

    - 200 with the busy flag -> ready / busy (phase evidence kept).
    - 401 / 403 -> unauthorized state, monitoring evidence, out of routing
      until a probe confirms (an auth anomaly: discovery accepted the same
      credentials).
    - 404 / 405 -> the optional monitoring endpoint is unsupported: the
      discovery-proven routes STAY valid and routable.
    - 503 -> monitoring unavailable: inference availability is proven by
      discovery, so the worker stays routable with honest monitoring.
    - 200 without the busy flag -> honest "unknown", never a false READY
      claim of phase evidence."""
    override = status_override
    runner, origin, _state = await start_mock(
        MockState(label="alpha", models=[MockModel("qwen4-iq3-s")],
                  status_override=override))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        info = snap.server("alpha")
        expected = [
            (ServerState.READY, "ok"),          # 0: 200 idle
            (ServerState.BUSY, "ok"),           # 1: 200 busy
            (ServerState.UNAUTHORIZED, "unauthorized"),  # 2: 401
            (ServerState.UNAUTHORIZED, "forbidden"),     # 3: 403
            (ServerState.READY, "unsupported"),          # 4: 404
            (ServerState.READY, "unsupported"),          # 5: 405
            (ServerState.READY, "unavailable"),          # 6: 503
            (ServerState.READY, "unknown"),              # 7: 200 empty
        ][_case_of(override)]
        assert info.state == expected[0]
        assert info.monitoring == expected[1]
        # The catalog survives every monitoring outcome — discovery is the
        # authority for routes.
        assert pid("alpha", "qwen4-iq3-s") in [r.public_id
                                               for r in info.routes]
        # Routing safety: ready/busy/unsupported routes admit; the auth
        # anomaly does not (ServerUnavailable until a probe confirms).
        if expected[0] in (ServerState.READY, ServerState.BUSY):
            route, _server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
            assert route.public_id == pid("alpha", "qwen4-iq3-s")
        else:
            with pytest.raises(ServerUnavailable):
                await reg.admit(pid("alpha", "qwen4-iq3-s"))
        # The busy evidence is kept when the worker reports it.
        if override == (200, {"busy": True, "phase": "decode"}):
            assert info.busy_detail.get("phase") == "decode"
        # Recovery: the auth anomaly holds routing OUT until a probe
        # confirms — a subsequent healthy /status restores READY and
        # admission, and the catalog was never lost.
        if expected[0] is ServerState.UNAUTHORIZED:
            _state.status_override = (200, {"busy": False, "phase": "idle"})
            snap = await reg.probe_all()
            info = snap.server("alpha")
            assert info.state is ServerState.READY
            assert info.monitoring == "ok"
            route, _server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
            assert route.public_id == pid("alpha", "qwen4-iq3-s")
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_add_remove_rename_across_two_servers(two_servers, make_config):
    (origin_a, st_a), (origin_b, st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert pid("alpha", "qwen4-iq3-s") in snap.routes

        # Add.
        st_a.models.append(MockModel("new-model", context=8192, output=8128))
        snap = await reg.probe_all()
        assert pid("alpha", "new-model") in snap.routes
        assert snap.routes[pid("alpha", "new-model")].context == 8192

        # Remove.
        st_a.models = [m for m in st_a.models if m.id != "new-model"]
        snap = await reg.probe_all()
        assert pid("alpha", "new-model") not in snap.routes

        # Rename.
        st_a.models[0].id = "renamed-model"
        snap = await reg.probe_all()
        assert pid("alpha", "qwen4-iq3-s") not in snap.routes
        assert pid("alpha", "renamed-model") in snap.routes

        # Same model id on both servers: distinct stable IDs, own limits.
        st_b.models[0].id = "qwen4-iq3-s"
        st_a.models[0].id = "qwen4-iq3-s"
        snap = await reg.probe_all()
        assert snap.routes[pid("alpha", "qwen4-iq3-s")].context == 131072
        assert snap.routes[pid("beta", "qwen4-iq3-s")].context == 262144
    finally:
        await reg.stop()


async def test_busy_worker_stays_visible_and_routable(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        st_a.busy = True
        st_a.phase = "generating"
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.BUSY
        assert info.busy_detail.get("phase") == "generating"
        assert pid("alpha", "qwen4-iq3-s") in snap.routes
        await reg.admit(pid("alpha", "qwen4-iq3-s"))
    finally:
        await reg.stop()


async def test_transient_discovery_failure_does_not_mark_known_worker_offline(
        two_servers, make_config):
    (origin_a, _st_a), (_origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        first = await reg.probe_all()
        old = first.server("alpha")
        failed = ServerInfo(
            name="alpha",
            origin=origin_a,
            state=ServerState.UNREACHABLE,
            last_probe=time.monotonic(),
            last_error="discovery timeout",
        )
        snap = reg._merge([failed], cfg)
        info = snap.server("alpha")
        assert info.state == old.state == ServerState.READY
        assert pid("alpha", "qwen4-iq3-s") in snap.routes
        route, server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
        assert route.model_id == "qwen4-iq3-s"
        assert server.name == "alpha"
    finally:
        await reg.stop()


async def test_unloaded_server_keeps_last_known_routes(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        st_a.loaded = False
        snap = await reg.probe_all()
        assert snap.server("alpha").state == ServerState.UNLOADED
        assert pid("alpha", "qwen4-iq3-s") in snap.routes
        route, server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
        assert route.model_id == "qwen4-iq3-s"
        assert server.name == "alpha"
    finally:
        await reg.stop()


async def test_unauthorized_keeps_visible_but_excluded(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        first = await reg.probe_all()
        last_success = first.server("alpha").last_success
        st_a.unauthorized = True
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.UNAUTHORIZED
        assert info.last_success == last_success       # visibility preserved
        assert info.consecutive_failures == 1
        assert any(r.public_id == pid("alpha", "qwen4-iq3-s") for r in info.routes)
        assert pid("alpha", "qwen4-iq3-s") not in snap.routes  # excluded from traffic
        with pytest.raises(ServerUnavailable):
            await reg.admit(pid("alpha", "qwen4-iq3-s"))
        # Healthy server unaffected.
        assert snap.server("beta").state == ServerState.READY
    finally:
        await reg.stop()


async def test_unreachable_does_not_delay_healthy_server(make_config):
    runner, origin_broken = None, None
    runner_b, origin_b, st_b = await start_mock(
        MockState(label="beta", models=[MockModel("m")]))
    cfg = make_config([
        {"name": "dead", "origin": "http://127.0.0.1:1"},   # connection refused
        {"name": "beta", "origin": origin_b},
    ], probe_timeout_seconds=1.0)
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        snap = await reg.probe_all()
        # The dead server must not consume the whole timeout for the healthy one.
        assert snap.server("dead").state == ServerState.UNREACHABLE
        assert snap.server("beta").state == ServerState.READY
        assert loop.time() - t0 < 1.0 + 0.5
    finally:
        await reg.stop()
        await runner_b.cleanup()


async def test_incompatible_response(make_config):
    runner, origin = await start_broken()
    cfg = make_config([{"name": "broken", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert snap.server("broken").state == ServerState.INCOMPATIBLE
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_redirects_are_not_followed(make_config):
    """Plan: disable redirects. A backend answering 302 on /v1/models must not
    have its redirect target followed — the models behind it stay undiscovered
    and the server is reported incompatible with the raw status."""
    from aiohttp import web

    async def redirecting(request):
        return web.Response(status=302, headers={"Location": "/real/models"})

    async def real_models(request):
        return web.json_response({"object": "list", "data": [
            {"id": "behind-the-redirect", "object": "model"}]})

    app = web.Application()
    app.router.add_get("/v1/models", redirecting)
    app.router.add_get("/real/models", real_models)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    addr = runner.addresses[0]
    port = addr["port"] if isinstance(addr, dict) else addr[1]

    cfg = make_config([{"name": "redir", "origin": f"http://127.0.0.1:{port}"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        info = snap.server("redir")
        assert info.state == ServerState.INCOMPATIBLE
        assert "302" in (info.last_error or "")
        assert "behind-the-redirect" not in snap.routes
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_expected_model_guard(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a,
                        "expected_model": "some-other-model"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        with pytest.raises(StaleIdentity):
            await reg.admit(pid("alpha", "qwen4-iq3-s"))
    finally:
        await reg.stop()

    cfg_ok = make_config([{"name": "alpha", "origin": origin_a,
                           "expected_model": "qwen4-iq3-s"}])
    reg2 = Registry(cfg_ok, id_secret=ID_SECRET)
    try:
        await reg2.probe_all()
        route, pinned = await reg2.admit(pid("alpha", "qwen4-iq3-s"))
        assert route.model_id == "qwen4-iq3-s"
        assert pinned.name == "alpha"
    finally:
        await reg2.stop()


async def test_verify_worker_model_at_dispatch(two_servers, make_config):
    """P0.5: the opt-in worker check asks the worker for its CURRENTLY loaded
    model (its /health answer is produced under the model-change lock), with
    the network wait outside the registry lock. Match -> ok; a different load
    -> stale plus a discovery refresh; unloaded -> stale; a failed probe ->
    unknown."""
    (origin_a, st_a), _ = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a,
                        "expected_model": "qwen4-iq3-s"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        server = reg.server_config("alpha")

        outcome, loaded = await reg.verify_worker_model(server, "qwen4-iq3-s")
        assert (outcome, loaded) == (WORKER_IDENTITY_OK, "qwen4-iq3-s")

        st_a.models = [MockModel("other-model")]        # the worker swaps its load
        outcome, loaded = await reg.verify_worker_model(server, "qwen4-iq3-s")
        assert (outcome, loaded) == (WORKER_IDENTITY_STALE, "other-model")
        # The mismatch refreshed discovery outside the lock: the published
        # world converges on what the worker actually serves.
        await probe_until(reg, lambda s: pid("alpha", "other-model") in s.routes)

        st_a.loaded = False                             # nothing loaded
        outcome, loaded = await reg.verify_worker_model(server, "other-model")
        assert (outcome, loaded) == (WORKER_IDENTITY_STALE, None)

        st_a.unauthorized = True                        # the probe itself fails
        outcome, loaded = await reg.verify_worker_model(server, "other-model")
        assert (outcome, loaded) == (WORKER_IDENTITY_UNKNOWN, None)
    finally:
        await reg.stop()


async def test_background_loop_reflects_changes(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}],
                      discovery_interval_seconds=0.2, probe_timeout_seconds=1.0)
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.start()
        await probe_until(reg, lambda s: pid("alpha", "qwen4-iq3-s") in s.routes)
        st_a.models.append(MockModel("hot-added"))
        await probe_until(reg, lambda s: pid("alpha", "hot-added") in s.routes)
    finally:
        await reg.stop()


async def test_monitoring_auth_anomaly_after_swap_publishes_fresh_catalog(
        make_config):
    """P1.8 follow-up (28 December 2026) — the stale-catalog reproduction:
    the worker swaps A -> B while its OPTIONAL /status channel answers 401
    (discovery keeps succeeding). Discovery is the authority for routes:
    the fresh model B must reach the catalog on THIS probe and survive every
    following cycle — the retained model A must never win — while the auth
    anomaly keeps the worker out of routing until a probe confirms."""
    runner, origin, st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert pid("alpha", "model-a") in snap.routes

        # The worker loads model B; its monitoring channel rejects the
        # configured credentials (independent of discovery auth).
        st.models = [MockModel("model-b")]
        st.status_override = (401, None)
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.UNAUTHORIZED
        assert info.monitoring == "unauthorized"
        # Fresh discovery evidence replaces the retained catalog...
        assert [r.public_id for r in info.routes] == [pid("alpha", "model-b")]
        assert reg.catalog_route(pid("alpha", "model-b")) is not None
        # ... while the anomaly keeps the worker out of routing.
        assert pid("alpha", "model-b") not in snap.routes
        with pytest.raises(ServerUnavailable):
            await reg.admit(pid("alpha", "model-b"))

        # The NEXT discovery cycle must not resurrect the stale model A
        # (this is where the retained catalog used to win, indefinitely).
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert [r.public_id for r in info.routes] == [pid("alpha", "model-b")]
        assert info.consecutive_failures == 2      # the anomaly stays visible

        # Recovery: a healthy /status restores READY and admission.
        st.status_override = (200, {"busy": False, "phase": "idle"})
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state is ServerState.READY
        assert info.consecutive_failures == 0
        route, _server = await reg.admit(pid("alpha", "model-b"))
        assert route.model_id == "model-b"
        assert pid("alpha", "model-a") not in snap.routes
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_worker_restart_with_new_model_replaces_catalog(make_config):
    """A -> B through a worker restart at the SAME origin: through the
    outage the catalog keeps the last-known model (a transient failure
    never empties it), and the first successful discovery after the restart
    publishes the new model and drops the old one everywhere."""
    port = free_port()
    runner_a, origin, _st = await start_mock_on_port(
        MockState(label="alpha", models=[MockModel("model-a")]), port)
    cfg = make_config([{"name": "alpha", "origin": origin}],
                      probe_timeout_seconds=1.0)
    reg = Registry(cfg, id_secret=ID_SECRET)
    runner_b = None
    try:
        snap = await reg.probe_all()
        assert pid("alpha", "model-a") in snap.routes

        # The worker goes down (restart begins): last-known retention — the
        # catalog keeps model A and the discovery failure does not flash the
        # unchanged endpoint OFFLINE.
        await runner_a.cleanup()
        runner_a = None
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.READY         # retained routable state
        assert [r.public_id for r in info.routes] == [pid("alpha", "model-a")]
        assert pid("alpha", "model-a") in snap.routes  # still advertised
        assert info.consecutive_failures == 1          # the failure is visible
        last_success = info.last_success

        # The worker comes back with model B: the fresh catalog replaces the
        # retained one; model A leaves the list, the detail lookup and
        # admission, and the stable public ID of the surviving route is
        # unchanged.
        runner_b, _origin_b, _stb = await start_mock_on_port(
            MockState(label="alpha", models=[MockModel("model-b")]), port)
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.READY
        assert [r.public_id for r in info.routes] == [pid("alpha", "model-b")]
        assert pid("alpha", "model-a") not in snap.routes
        assert reg.catalog_route(pid("alpha", "model-a")) is None
        assert info.consecutive_failures == 0
        assert info.last_success is not None
        assert info.last_success >= last_success
        route, _server = await reg.admit(pid("alpha", "model-b"))
        assert route.model_id == "model-b"
        with pytest.raises(UnknownModel):
            await reg.admit(pid("alpha", "model-a"))
    finally:
        await reg.stop()
        for runner in (runner_a, runner_b):
            if runner is not None:
                await runner.cleanup()


async def test_catalog_probes_of_one_server_never_overlap(make_config):
    """DESIGN section 3: never two overlapping catalog probes for the same
    worker. A discovery round and an adaptive due-tick join an in-flight
    refresh probe instead of stacking a second one, a burst of refresh
    triggers costs exactly one probe, and the published catalog stays
    coherent either way."""
    runner, origin, _st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        real_probe = reg._probe_server
        counts = {"calls": 0, "active": 0, "max": 0}
        gate = asyncio.Event()

        async def counting_probe(server):
            counts["calls"] += 1
            counts["active"] += 1
            counts["max"] = max(counts["max"], counts["active"])
            try:
                if counts["calls"] == 1:
                    await gate.wait()        # hold ONLY the first probe open
                return await real_probe(server)
            finally:
                counts["active"] -= 1

        reg._probe_server = counting_probe

        # An immediate refresh is held open; a discovery round and an
        # adaptive due-tick (with the server marked stale by an identity
        # mismatch) all JOIN it instead of starting a second probe of the
        # same worker.
        refresh = asyncio.ensure_future(reg.refresh("alpha"))
        await asyncio.sleep(0.05)
        reg._mark_stale("alpha")               # catalog-identity mismatch
        discovery = asyncio.ensure_future(reg.probe_all())
        tick = asyncio.ensure_future(reg._tick())
        await asyncio.sleep(0.05)
        assert counts["calls"] == 1           # three triggers, ONE probe
        gate.set()
        await refresh
        snap = await discovery
        await tick
        assert pid("alpha", "model-a") in snap.routes

        # A burst of refresh triggers (identity mismatch, failed worker
        # check, stale admission) shares ONE probe.
        before = counts["calls"]
        await asyncio.gather(*(reg.refresh("alpha") for _ in range(5)))
        assert counts["calls"] == before + 1
        assert counts["max"] == 1             # never two at once, ever

        # The published world stays coherent with no probe left in flight.
        snap = reg.snapshot()
        assert pid("alpha", "model-a") in snap.routes
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_hot_replacement_drains_obsolete_probe_before_new_one(
        make_config):
    """Review finding 1 (28 December 2026): across config generations ONE
    worker, ONE probe — a new-generation probe cancels and DRAINS the
    obsolete old-origin probe before starting its own (the displaced task
    can never overlap its replacement or outlive ``stop()``), and the old
    generation's discovery round yields without publishing."""
    runner_a, origin_a, st_a = await start_mock(
        MockState(label="alpha", models=[MockModel("old-model")]))
    runner_b, origin_b, _st_b = await start_mock(
        MockState(label="alpha", models=[MockModel("new-model")]))
    cfg = make_config([{"name": "alpha", "origin": origin_a}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    gate = asyncio.Event()
    counts = {"calls": 0, "active": 0, "max": 0, "events": []}
    real_probe = reg._probe_server

    async def held_probe(server):
        counts["calls"] += 1
        counts["active"] += 1
        counts["max"] = max(counts["max"], counts["active"])
        call = counts["calls"]
        counts["events"].append(f"start-{call}")
        try:
            if call <= 2:
                await gate.wait()          # hold BOTH probes open
            return await real_probe(server)
        except asyncio.CancelledError:
            counts["events"].append(f"cancelled-{call}")
            raise
        finally:
            counts["active"] -= 1

    reg._probe_server = held_probe
    try:
        inflight = asyncio.create_task(reg.probe_all())   # generation 0
        await asyncio.sleep(0.05)
        assert counts["events"] == ["start-1"]            # obsolete probe held

        replacement = asyncio.create_task(reg.apply_config(
            make_config([{"name": "alpha", "origin": origin_b}])))
        await asyncio.sleep(0.1)
        # The obsolete probe was cancelled AND drained before the
        # replacement's probe started: never two at once across
        # generations, and the displaced task is already finished.
        assert counts["events"] == ["start-1", "cancelled-1", "start-2"]
        assert counts["active"] == 1                      # only the new probe
        assert counts["max"] == 1                         # never overlapping

        gate.set()
        await replacement                                 # generation 1 publishes
        yielded = await inflight                          # the old round yields
        assert pid("alpha", "old-model") not in yielded.routes
        assert counts["active"] == 0                      # both probes drained
        assert counts["max"] == 1
        assert reg._probe_tasks == {}                     # nothing left behind
        assert reg._discovery["alpha"].in_flight is False
        snap = reg.snapshot()
        assert pid("alpha", "new-model") in snap.routes   # replacement live
        assert pid("alpha", "old-model") not in snap.routes
        # Credentials stay with their own endpoint after the drain.
        route, server = await reg.admit(pid("alpha", "new-model"))
        assert server.origin == origin_b
        assert route.model_id == "new-model"
    finally:
        await reg.stop()
        await runner_a.cleanup()
        await runner_b.cleanup()


async def test_stop_drains_every_probe_across_generations(make_config):
    """Review finding 1: shutdown drains EVERY probe — the obsolete
    generation's probe at replacement time and the replacement's probe at
    ``stop()`` (plus the refresh coroutine waiting on it) — leaving no
    registered task, no running probe and no refresh behind; ``stop()``
    never hangs on a held probe."""
    runner_a, origin_a, _st_a = await start_mock(
        MockState(label="alpha", models=[MockModel("old-model")]))
    runner_b, origin_b, _st_b = await start_mock(
        MockState(label="alpha", models=[MockModel("new-model")]))
    cfg = make_config([{"name": "alpha", "origin": origin_a}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    gate = asyncio.Event()
    counts = {"calls": 0, "active": 0, "events": []}
    real_probe = reg._probe_server

    async def held_probe(server):
        counts["calls"] += 1
        counts["active"] += 1
        call = counts["calls"]
        counts["events"].append(f"start-{call}")
        try:
            await gate.wait()              # EVERY probe stays held open
            return await real_probe(server)
        except asyncio.CancelledError:
            counts["events"].append(f"cancelled-{call}")
            raise
        finally:
            counts["active"] -= 1

    reg._probe_server = held_probe
    try:
        inflight = asyncio.create_task(reg.probe_all())   # generation 0
        await asyncio.sleep(0.05)
        replacement = asyncio.create_task(reg.apply_config(
            make_config([{"name": "alpha", "origin": origin_b}])))
        await asyncio.sleep(0.1)
        # The replacement drained the obsolete probe and now waits on its
        # own held probe. A refresh coroutine joins that same probe.
        assert counts["events"] == ["start-1", "cancelled-1", "start-2"]
        reg._refresh_soon("alpha")
        await asyncio.sleep(0.05)
        assert len(reg._refresh_tasks) == 1
        assert counts["calls"] == 2                         # join, not stack

        await reg.stop()               # drains: refresh first, then probe 2
        assert counts["events"] == ["start-1", "cancelled-1",
                                    "start-2", "cancelled-2"]
        assert counts["active"] == 0                       # every probe finished
        assert reg._probe_tasks == {}                      # nothing registered
        assert reg._refresh_tasks == {}                    # no refresh left
        # Both discovery rounds complete instead of hanging on the gates.
        await inflight
        await replacement
    finally:
        await reg.stop()
        await runner_a.cleanup()
        await runner_b.cleanup()


async def test_repeated_refresh_triggers_share_one_task_and_publication(
        make_config):
    """Review finding 2 (28 December 2026): a burst of identity-failure
    triggers creates ONE refresh coroutine and ONE publication (the probe
    was already coalesced), the single-flight guard cleans itself up on
    completion AND on cancellation, and ``stop()`` drains a refresh left
    in flight."""
    runner, origin, _st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()

        gate1, gate2 = asyncio.Event(), asyncio.Event()
        held = {"n": 0}
        real_probe = reg._probe_server

        async def held_probe(server):
            held["n"] += 1
            if held["n"] == 1:
                await gate1.wait()
            elif held["n"] == 2:
                await gate2.wait()
            return await real_probe(server)

        reg._probe_server = held_probe
        runs = {"n": 0}
        merges = {"n": 0}
        real_refresh = reg._refresh
        real_merge = reg._merge

        async def counting_refresh(name):
            runs["n"] += 1
            return await real_refresh(name)

        def counting_merge(probed, config):
            merges["n"] += 1
            return real_merge(probed, config)

        reg._refresh = counting_refresh
        reg._merge = counting_merge

        # Ten identity failures in a row: ONE coroutine, ONE probe.
        for _ in range(10):
            reg._refresh_soon("alpha")
        await asyncio.sleep(0.05)
        assert runs["n"] == 1
        assert held["n"] == 1
        assert len(reg._refresh_tasks) == 1
        first = reg._refresh_tasks["alpha"]

        gate1.set()
        await first                     # completes: one publication, guard clear
        assert reg._refresh_tasks == {}
        assert runs["n"] == 1
        assert merges["n"] == 1                     # exactly one publication
        assert pid("alpha", "model-a") in reg.snapshot().routes

        # Five more triggers: ONE new coroutine again (probe 2 held).
        for _ in range(5):
            reg._refresh_soon("alpha")
        await asyncio.sleep(0.05)
        assert runs["n"] == 2
        assert len(reg._refresh_tasks) == 1
        second = reg._refresh_tasks["alpha"]

        # Cancellation cleans the guard: the next trigger starts fresh,
        # while the shielded probe keeps running and stays shared.
        second.cancel()
        await asyncio.sleep(0.05)
        assert "alpha" not in reg._refresh_tasks
        for _ in range(5):
            reg._refresh_soon("alpha")
        await asyncio.sleep(0.05)
        assert runs["n"] == 3
        third = reg._refresh_tasks["alpha"]
        assert third is not second
        assert held["n"] == 2                        # probe 2 shared, not restacked

        # stop() drains the refresh left in flight (and the probe it
        # shields), leaving nothing behind and no extra publication.
        await reg.stop()
        assert reg._refresh_tasks == {}
        assert reg._probe_tasks == {}
        assert merges["n"] == 1                     # cancelled refresh never published
    finally:
        await reg.stop()
        await runner.cleanup()


def test_merge_collision_defense(make_config):
    cfg = make_config([{"name": "a", "origin": "http://127.0.0.1:9"},
                       {"name": "b", "origin": "http://127.0.0.1:10"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    shared = Route(public_id=pid("x", "y"), server="a", model_id="y")
    clash = Route(public_id=pid("x", "y"), server="b", model_id="y")
    infos = [
        ServerInfo(name="a", origin="http://127.0.0.1:9", state=ServerState.READY,
                   routes=(shared,)),
        ServerInfo(name="b", origin="http://127.0.0.1:10", state=ServerState.READY,
                   routes=(clash,)),
    ]
    snap = reg._merge(infos, cfg)
    assert list(snap.routes) == [pid("x", "y")]
    assert snap.routes[pid("x", "y")].server == "a"
    assert snap.server("b").routes == ()


async def test_empty_server_list_keeps_snapshot_serving(make_config):
    cfg = make_config([])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert snap.routes == {}
        with pytest.raises(UnknownModel):
            await reg.admit(pid("anything", "x"))
    finally:
        await reg.stop()


# ---------------------------------------------------------------------------
# P0.2 backend identity: one revision binding routes, origins, credentials
# ---------------------------------------------------------------------------

async def test_inflight_probe_yields_to_replaced_same_name_backend(two_servers, make_config):
    """A probe in flight against an old backend must not overwrite the state
    of a newer configuration that replaced the same-name backend."""
    (origin_a, st_a), (origin_b, st_b) = two_servers
    st_a.api_key = "key-1"
    st_b.api_key = "key-2"
    st_a.models = [MockModel("old-model", context=1024, output=1000)]

    cfg = make_config([{"name": "alpha", "origin": origin_a, "api_key": "key-1"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        gate = asyncio.Event()
        first = {"done": False}
        cancelled = {"n": 0}
        real_probe = reg._probe_server

        async def slow_probe(server):
            if not first["done"]:
                first["done"] = True
                try:
                    await gate.wait()      # hold ONLY the in-flight probe open
                except asyncio.CancelledError:
                    cancelled["n"] += 1    # ... until replacement cancels it
                    raise
            return await real_probe(server)

        reg._probe_server = slow_probe
        inflight = asyncio.create_task(reg.probe_all())   # generation 0
        await asyncio.sleep(0.05)

        # Replace "alpha" with a different origin and key while probing.
        cfg2 = make_config([{"name": "alpha", "origin": origin_b, "api_key": "key-2"}])
        await reg.apply_config(cfg2)                    # generation 1
        snap = reg.snapshot()
        assert snap.server("alpha").origin == origin_b
        assert pid("alpha", "qwen4-iq3-s") in snap.routes

        # The obsolete probe was cancelled AND drained before the
        # replacement's probe started (review fix, 28 December 2026): it
        # never even reached the old backend, and no two probes of this
        # worker ran at once.
        assert cancelled["n"] == 1
        assert st_a.request_log == []

        # Releasing the gate is a no-op now; the stale round yields
        # without publishing old-backend results of its own.
        gate.set()
        yielded = await inflight
        assert pid("alpha", "old-model") not in yielded.routes  # not published
        final = reg.snapshot()
        assert pid("alpha", "old-model") not in final.routes   # stale results discarded
        assert pid("alpha", "qwen4-iq3-s") in final.routes

        # Credentials stay with their own endpoint: admission pins the NEW key.
        route, server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
        assert server.origin == origin_b and server.api_key == "key-2"
        assert route.model_id == "qwen4-iq3-s"
    finally:
        await reg.stop()


async def test_removed_server_rejects_new_work(two_servers, make_config):
    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        await reg.admit(pid("alpha", "qwen4-iq3-s"))            # routable while configured
        cfg2 = make_config([{"name": "beta", "origin": origin_b}])
        await reg.apply_config(cfg2)
        snap = reg.snapshot()
        assert [i.name for i in snap.servers] == ["beta"]
        with pytest.raises(UnknownModel):
            await reg.admit(pid("alpha", "qwen4-iq3-s"))        # removed: rejects new work
        route, server = await reg.admit(pid("beta", "qwen4-iq3-s"))
        assert server.origin == origin_b                 # untouched server unaffected
    finally:
        await reg.stop()


async def test_admit_during_replacement_discovery_keeps_coherent_old_revision(
        two_servers, make_config):
    """P0.2 reviewer reproduction, discovery path: inside apply_config the
    replacement probe is held open; admission during that window must resolve
    against one coherent revision — the old route keeps the OLD origin and
    OLD credentials, never the replacement's — and no request reaches the
    replacement for new work until publication. At publication the new
    revision takes over atomically."""
    (origin_a, st_a), (origin_b, st_b) = two_servers
    st_a.api_key = "key-1"
    st_b.api_key = "key-2"
    st_a.models = [MockModel("old-model", context=1024, output=1000)]

    cfg = make_config([{"name": "alpha", "origin": origin_a, "api_key": "key-1"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        old_pid = pid("alpha", "old-model")
        route, server = await reg.admit(old_pid)
        assert route.model_id == "old-model"
        assert server.origin == origin_a and server.api_key == "key-1"

        gate = asyncio.Event()
        held = {"done": False}
        real_probe = reg._probe_server

        async def slow_probe(server):
            if not held["done"]:
                held["done"] = True
                await gate.wait()          # hold ONLY the replacement probe
            return await real_probe(server)

        reg._probe_server = slow_probe
        replacement = asyncio.create_task(reg.apply_config(
            make_config([{"name": "alpha", "origin": origin_b,
                         "api_key": "key-2"}])))
        await asyncio.sleep(0.05)          # replacement probe now held

        # Admission during replacement discovery: coherent OLD revision.
        route, server = await reg.admit(old_pid)
        assert route.model_id == "old-model"            # old route
        assert server.origin == origin_a                # old origin, not replacement
        assert server.api_key == "key-1"                # credentials stay with endpoint
        assert reg.snapshot().server("alpha").origin == origin_a
        assert len(st_b.request_log) == 0               # nothing sent to the replacement

        gate.set()
        await replacement
        final = reg.snapshot()
        assert pid("alpha", "old-model") not in final.routes   # replacement published
        assert len(st_b.request_log) > 0                     # replacement was probed
        route, server = await reg.admit(pid("alpha", "qwen4-iq3-s"))
        assert server.origin == origin_b and server.api_key == "key-2"
        assert route.model_id == "qwen4-iq3-s"
    finally:
        await reg.stop()


async def test_failed_replacement_rejects_new_work_and_keeps_rows(
        two_servers, make_config):
    """P0.2 reviewer reproduction, failure path: when the replacement origin
    is unreachable the published world rejects new work (503) while keeping
    the old routes visible; the server entries belong to the new revision, so
    old credentials are never paired with the replacement endpoint."""
    (origin_a, _st_a), (_origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a, "api_key": "key-1"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        dead_origin = "http://127.0.0.1:1"
        await reg.apply_config(make_config(
            [{"name": "alpha", "origin": dead_origin, "api_key": "key-2"}],
            probe_timeout_seconds=2))
        info = reg.snapshot().server("alpha")
        assert info is not None
        assert info.state == ServerState.UNREACHABLE
        assert any(r.public_id == pid("alpha", "qwen4-iq3-s") for r in info.routes)
        with pytest.raises(ServerUnavailable):
            await reg.admit(pid("alpha", "qwen4-iq3-s"))     # new work rejected
        assert reg.server_config("alpha").origin == dead_origin   # new revision bound
        assert reg.server_config("alpha").api_key == "key-2"
    finally:
        await reg.stop()


async def test_removal_window_keeps_old_revision_then_rejects(two_servers, make_config):
    """P0.2 reviewer reproduction, removal path: during replacement discovery
    of a removal the old revision stays coherent (old route + old server);
    at publication the removed server's routes leave routing (404) and the
    untouched server is unaffected."""
    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        alpha_pid = pid("alpha", "qwen4-iq3-s")

        gate = asyncio.Event()
        held = {"done": False}
        real_probe = reg._probe_server

        async def slow_probe(server):
            if not held["done"]:
                held["done"] = True
                await gate.wait()
            return await real_probe(server)

        reg._probe_server = slow_probe
        removal = asyncio.create_task(
            reg.apply_config(make_config([{"name": "beta", "origin": origin_b}])))
        await asyncio.sleep(0.05)

        route, server = await reg.admit(alpha_pid)     # coherent old revision
        assert route.model_id == "qwen4-iq3-s"
        assert server.origin == origin_a

        gate.set()
        await removal
        snap = reg.snapshot()
        assert [i.name for i in snap.servers] == ["beta"]
        with pytest.raises(UnknownModel):
            await reg.admit(alpha_pid)                 # removed: rejects new work
        route, server = await reg.admit(pid("beta", "qwen4-iq3-s"))
        assert server.origin == origin_b               # untouched server unaffected
    finally:
        await reg.stop()


# ---------------------------------------------------------------------------
# Config-level model policy: exclusions and pinned aliases
# ---------------------------------------------------------------------------

async def test_disabled_model_excluded_across_rediscovery(two_servers, make_config):
    (origin_a, st_a), (_origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a, "models": [
        {"id": "qwen4-iq3-s", "enabled": False}]}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert pid("alpha", "qwen4-iq3-s") not in snap.routes   # exclusion persists
        assert snap.server("alpha").state == ServerState.UNLOADED

        # Re-registration: re-enabling restores the model on rediscovery.
        cfg2 = make_config([{"name": "alpha", "origin": origin_a, "models": [
            {"id": "qwen4-iq3-s", "enabled": True}]}])
        await reg.apply_config(cfg2)
        assert pid("alpha", "qwen4-iq3-s") in reg.snapshot().routes
    finally:
        await reg.stop()


async def test_alias_resolves_to_pinned_server_and_model(two_servers, make_config):
    (origin_a, st_a), (_origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a, "models": [
        {"id": "qwen4-iq3-s", "alias": "fast"}]}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        route, server = await reg.admit("fast")
        assert route.public_id == pid("alpha", "qwen4-iq3-s")
        assert server.name == "alpha" and server.origin == origin_a

        # Pinned: the backend stops serving the model -> retain the last-known
        # route so the request can reach Strata and report its real failure.
        st_a.models = []
        await reg.probe_all()
        route, server = await reg.admit("fast")
        assert route.model_id == "qwen4-iq3-s"
        assert server.name == "alpha"
    finally:
        await reg.stop()


# ---------------------------------------------------------------------------
# R1 (P0): the computed ID namespace is reserved — aliases never shadow a
# computed ID of a different (server, model), in either direction
# ---------------------------------------------------------------------------

def _readable(server: str, model: str) -> str:
    """The readable public ID a (server, model) route publishes under
    ID_SECRET: the mock reports no native ``name``, so the readable model
    component is the safe native id and the server component the logical
    display name (exactly what :meth:`Registry._merge` computes)."""
    from gateway.ids import readable_model_id
    return readable_model_id(ID_SECRET, server, model, model, server)


@pytest.mark.parametrize("opaque", [False, True])
async def test_alias_shadowing_reserved_id(two_servers, make_config, opaque):
    from gateway.config import ConfigError
    (a, _), (b, _) = two_servers
    key = (pid if opaque else _readable)("alpha", "qwen4-iq3-s")
    alpha = {"name": "alpha", "origin": a}
    beta = {"name": "beta", "origin": b, "models": [
        {"id": "qwen4-iq3-s", "alias": key}]}
    reg = Registry(make_config([alpha]), id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        for servers in ([alpha, beta], [beta], [beta, alpha]):
            with pytest.raises(ConfigError, match="reserved computed"):
                make_config(servers)
        assert reg.catalog_route(key).server == "alpha"
        assert (await reg.admit(key))[0].server == "alpha"
        await reg.apply_config(make_config([{"name": "beta", "origin": b}]))
        assert reg.catalog_route(key) is None
        await reg.apply_config(make_config([alpha]))
        assert reg.catalog_route(key).server == "alpha"
    finally:
        await reg.stop()


async def test_valid_alias_resolves_identically_for_detail_and_inference(
        two_servers, make_config):
    """R1 consistency: a valid (non-colliding) alias resolves to the SAME
    route for catalog detail and inference admission, and the legacy opaque
    ID keeps resolving unchanged."""
    (origin_a, _st_a), (_origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a, "models": [
        {"id": "qwen4-iq3-s", "alias": "fast"}]}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        detail = reg.catalog_route("fast")
        route, server = await reg.admit("fast")
        assert detail is route                      # one route object
        assert route.server == "alpha"
        legacy = reg.catalog_route(pid("alpha", "qwen4-iq3-s"))
        assert legacy is route                      # legacy key unchanged
        assert reg.catalog_route(_readable("alpha", "qwen4-iq3-s")) is route
    finally:
        await reg.stop()


async def test_discovery_loop_survives_ambiguous_config(two_servers, make_config):
    """R1 dynamic rediscovery: an ambiguous config must not kill the
    discovery task — the previous world stays published (empty at startup),
    the rejection is logged once, and a valid config recovers routing."""
    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    alpha_rid = _readable("alpha", "qwen4-iq3-s")
    # Exercise publication independently of the file validator.
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b, "models": [
                           {"id": "qwen4-iq3-s", "alias": "fast"}]}])
    object.__setattr__(cfg.servers[1].models[0], "alias", alpha_rid)
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.start()
        async with asyncio.timeout(5):
            while reg._last_probe_error is None:
                await asyncio.sleep(0.01)
        assert reg._task is not None and not reg._task.done()   # the loop survives
        assert reg.snapshot().routes == {}
        assert reg._last_probe_error is not None               # logged once
        # A valid config recovers the world immediately.
        cfg2 = make_config([{"name": "alpha", "origin": origin_a},
                            {"name": "beta", "origin": origin_b}])
        await reg.apply_config(cfg2)
        assert pid("alpha", "qwen4-iq3-s") in reg.snapshot().routes
    finally:
        await reg.stop()


async def test_ambiguous_hot_reload_keeps_previous_snapshot(two_servers,
                                                             tmp_path):
    """R1 hot reload: an ambiguous config rejects the whole update — the
    reloader records the apply failure, the previous valid configuration
    stays active and the published world is untouched; the next valid edit
    recovers."""
    from gateway.config import load_config
    from gateway.reload import ConfigReloader

    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    alpha_rid = _readable("alpha", "qwen4-iq3-s")
    path = tmp_path / "gateway.json"

    base = {"api_key": "owner-key",
            "servers": [{"name": "alpha", "origin": origin_a},
                        {"name": "beta", "origin": origin_b}]}
    import json
    path.write_text(json.dumps(base), encoding="utf-8")
    cfg0 = load_config(str(path))
    reg = Registry(cfg0, id_secret=ID_SECRET)
    await reg.probe_all()

    # Transactional apply like app.start_hot_reload: the previous config is
    # restored when a component rejects the new one.
    async def on_apply(new_config):
        try:
            await reg.apply_config(new_config)
        except Exception:
            await reg.apply_config(cfg0)
            raise

    reloader = ConfigReloader(cfg0, str(path), on_apply=on_apply)
    try:
        # Reserved even before the first worker probe.
        ambiguous = {"api_key": "owner-key",
                     "servers": [{"name": "alpha", "origin": origin_a},
                                 {"name": "beta", "origin": origin_b, "models": [
                                     {"id": "qwen4-iq3-s", "alias": alpha_rid}]}]}
        path.write_text(json.dumps(ambiguous), encoding="utf-8")
        assert await reloader.reload_once() is False
        status = reloader.status()
        assert status.status == "invalid"
        assert status.previous_active is True
        assert "reserved computed" in status.problems[0].message
        # The published world is the previous one, intact.
        snap = reg.snapshot()
        assert {i.name for i in snap.servers} == {"alpha", "beta"}
        route, server = await reg.admit(alpha_rid)
        assert route.server == "alpha"

        # The next valid edit recovers: the alias removed.
        fixed = {"api_key": "owner-key",
                 "servers": [{"name": "alpha", "origin": origin_a},
                             {"name": "beta", "origin": origin_b, "models": [
                                 {"id": "qwen4-iq3-s", "alias": "fast"}]}]}
        path.write_text(json.dumps(fixed), encoding="utf-8")
        assert await reloader.reload_once() is True
        status = reloader.status()
        assert status.status == "valid" and status.reloads == 1
        route, server = await reg.admit("fast")
        assert route.server == "beta" and server.origin == origin_b
    finally:
        await reg.stop()


# ---------------------------------------------------------------------------
# P1.6 empty registry during slow probes
# ---------------------------------------------------------------------------

async def test_empty_registry_clears_rows_routes_and_telemetry(two_servers, make_config):
    from gateway.metrics import MetricsCollector
    from gateway.proxy import new_session

    (origin_a, st_a), (origin_b, _st_b) = two_servers
    st_a.api_key = "key-1"
    cfg = make_config([{"name": "alpha", "origin": origin_a, "api_key": "key-1"}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    session = new_session()
    metrics = MetricsCollector(cfg, reg, session)
    try:
        await reg.probe_all()
        await reg.probe_all()
        metrics.apply("alpha", {"live": {"state": "idle", "generated": 0},
                                "engine": {"version": "0.1"}, "requests": []},
                      time.time())
        assert metrics.metrics_of("alpha") is not None

        gate = asyncio.Event()
        first = {"done": False}
        real_probe = reg._probe_server

        async def slow_probe(server):
            if not first["done"]:
                first["done"] = True
                await gate.wait()
            return await real_probe(server)

        reg._probe_server = slow_probe
        inflight = asyncio.create_task(reg.probe_all())  # slow probe in flight
        await asyncio.sleep(0.05)

        # Remove ALL servers while the probe is in flight.
        cfg_empty = make_config([])
        await reg.apply_config(cfg_empty)
        metrics.apply_config(cfg_empty)
        snap = reg.snapshot()
        assert snap.servers == ()                        # display rows clear
        assert snap.routes == {}                         # routes clear
        assert metrics.metrics_of("alpha") is None       # telemetry clears

        gate.set()
        await inflight                                   # stale probe yields
        assert reg.snapshot().servers == ()

        # Adding a server back restores discovery.
        cfg_back = make_config([{"name": "beta", "origin": origin_b}])
        await reg.apply_config(cfg_back)
        assert pid("beta", "qwen4-iq3-s") in reg.snapshot().routes
    finally:
        await reg.stop()
        await session.close()


# ---------------------------------------------------------------------------
# P0.6 public identifiers: opaque, stable across restarts and key rotation
# ---------------------------------------------------------------------------

async def test_public_ids_opaque_and_stable_across_restart(tmp_path, make_config):
    """P0.6 acceptance: public IDs are opaque tokens over a dedicated local
    secret file; the same (server, model) yields the same ID after a restart
    and after owner-key rotation, and routing resolves it identically."""
    runner, origin, _st = await start_mock(
        MockState(label="alpha", models=[MockModel("qwen4-iq3-s")]))
    secret_path = tmp_path / "gateway.json.id-secret"
    cfg = replace(make_config([{"name": "alpha", "origin": origin}]),
                  source_path=str(tmp_path / "gateway.json"))
    rotated = replace(make_config([{"name": "alpha", "origin": origin}],
                                  api_key="rotated-key"),
                      source_path=str(tmp_path / "gateway.json"))
    reg1 = Registry(cfg)                                # first run: creates secret
    reg2 = Registry(cfg)                                # restart: same file
    reg3 = Registry(rotated)                            # key rotated: same secret
    try:
        await reg1.probe_all()
        before = set(reg1.snapshot().routes)
        (public,) = before
        assert public.startswith("m_")                  # opaque token
        assert "alpha" not in public                    # no internal name
        assert "qwen4-iq3-s" not in public              # no backend model id
        assert secret_path.exists()                     # dedicated secret file

        await reg2.probe_all()
        assert set(reg2.snapshot().routes) == before    # stable across restart

        await reg3.probe_all()
        assert set(reg3.snapshot().routes) == before    # stable across key rotation

        # Routing resolves the stable ID on the restarted registry.
        route, server = await reg2.admit(public)
        assert route.public_id == public
        assert server.name == "alpha" and server.origin == origin
    finally:
        for reg in (reg1, reg2, reg3):
            await reg.stop()
        await runner.cleanup()


async def test_public_server_revision_opaque_stable_and_replacement_bound(
        tmp_path, make_config):
    """P1.5 privacy: the registry publishes an opaque worker-revision token
    per server — stable across refreshes and restarts while the config is
    unchanged, distinct for a replacement worker (same name, different
    origin or credentials), and carrying no URL, IP, port or credential."""
    runner, origin, _st = await start_mock(
        MockState(label="alpha", models=[MockModel("qwen4-iq3-s")]))
    cfg = replace(make_config([{"name": "alpha", "origin": origin}]),
                  source_path=str(tmp_path / "gateway.json"))
    replaced = replace(
        make_config([{"name": "alpha",
                      "origin": "http://127.0.0.1:1"}]),   # same name, new origin
        source_path=str(tmp_path / "gateway.json"))
    recred = replace(
        make_config([{"name": "alpha", "origin": origin,
                      "api_key": "new-backend-key"}]),
        source_path=str(tmp_path / "gateway.json"))
    reg1 = Registry(cfg)
    reg2 = Registry(cfg)                                # restart: same config
    reg3 = Registry(replaced)                           # same name, new origin
    reg4 = Registry(recred)                             # credential replacement
    try:
        await reg1.probe_all()
        rev = reg1.public_server_revision("alpha")
        assert rev is not None and rev.startswith("w_") and len(rev) == 18
        # Opaque: no origin URL, host, port or credential in the token.
        for leak in ("http", "127.0.0.1", "alpha", "8080"):
            assert leak not in rev
        # Stable across restarts while the config is unchanged.
        await reg2.probe_all()
        assert reg2.public_server_revision("alpha") == rev
        # A replacement worker (same name, different origin) changes it.
        await reg3.probe_all()
        assert reg3.public_server_revision("alpha") != rev
        # A credential replacement changes it.
        await reg4.probe_all()
        assert reg4.public_server_revision("alpha") != rev
        # An unknown name has no revision.
        assert reg1.public_server_revision("nope") is None
    finally:
        for reg in (reg1, reg2, reg3, reg4):
            await reg.stop()
        await runner.cleanup()


# --- P2.7 follow-up: native tool/reasoning discovery (21 December 2026) ------
#
# Capabilities are cached during discovery (the snapshot IS the cache — catalog
# reads never probe upstream) and invalidated on replacement: a worker swap
# republishes the NEW model's evidence with no stale capabilities.

#: The verified Qwen4 template membership check — the vocabulary source.
QWEN4_TEMPLATE = ("{%- if reasoning_effort is not none and reasoning_effort "
                  "not in ('xhigh', 'high', 'low', 'off') -%}\n"
                  "{{- raise_exception('Unexpected reasoning effort.') -}}\n"
                  "{%- endif -%}\n"
                  "{% if enable_thinking %}<think>{% else %}<think></think>{% endif %}")


def test_effort_levels_from_template_parsing():
    """The effort vocabulary comes from the template's OWN membership check:
    order preserved, duplicates collapse, mixed quoting works, and unknown
    shapes yield None — never an empty list."""
    assert _effort_levels_from_template(None) is None
    assert _effort_levels_from_template("") is None
    assert _effort_levels_from_template(42) is None
    assert _effort_levels_from_template("{mock chat template}") is None
    assert _effort_levels_from_template(
        "reasoning_effort not in ('xhigh', 'high', 'low', 'off')") == \
        ["xhigh", "high", "low", "off"]
    assert _effort_levels_from_template(
        "reasoning_effort in (\"low\", 'low', 'high', 'off')") == \
        ["low", "high", "off"]
    # A keyword mention WITHOUT the membership check is not a vocabulary.
    assert _effort_levels_from_template("set reasoning_effort to high") is None


@pytest.mark.parametrize("preserve", [True, False, None])
@pytest.mark.parametrize("generate", [True, False, None])
def test_generation_independent_of_history(preserve, generate):
    props = {"chat_template_caps": {"supports_preserve_reasoning": preserve,
                                    "supports_reasoning": generate}}
    for source in (None, "enable_thinking <think>", "{#" + QWEN4_TEMPLATE + "#}"):
        props["chat_template"] = source
        assert _native_caps_from_props(props)["reasoning"] is generate
    props["chat_template"] = QWEN4_TEMPLATE
    assert _native_caps_from_props(props)["reasoning"] is (generate is not False)


def test_native_caps_and_selected_effort_parsing():
    """Only real booleans count as capability evidence; only a non-empty
    string counts as the selected level — everything else stays unknown."""
    assert _native_caps_from_props({}) == {"tool_calling": None, "reasoning": None}
    assert _native_caps_from_props({"chat_template_caps": "nope"}) == \
        {"tool_calling": None, "reasoning": None}
    assert _native_caps_from_props({"chat_template_caps": {
        "supports_tool_calls": "yes", "supports_preserve_reasoning": 1}}) == \
        {"tool_calling": None, "reasoning": None}
    assert _native_caps_from_props({"chat_template_caps": {
        "supports_tool_calls": True}}) == {"tool_calling": True, "reasoning": None}
    assert _native_caps_from_props({"chat_template_caps": {
        "supports_tool_calls": False, "supports_preserve_reasoning": False}}) == \
        {"tool_calling": False, "reasoning": None}
    assert _selected_effort(None) is None
    assert _selected_effort({}) is None
    assert _selected_effort({"defaults": {}}) is None
    assert _selected_effort({"defaults": {"reasoning_effort": "  "}}) is None
    assert _selected_effort({"defaults": {"reasoning_effort": 7}}) is None
    assert _selected_effort({"defaults": {"reasoning_effort": " off "}}) == "off"


async def test_replacement_publishes_fresh_capabilities(make_config):
    """P2.7: a worker swap republishes the NEW model's evidence with no stale
    capabilities, and catalog reads stay local — the mutated worker answer is
    invisible until the next discovery cycle."""
    runner, origin, _state = await start_mock(
        MockState(label="alpha", models=[
            MockModel("qwen4-iq3-s",
                      caps={"supports_tool_calls": True,
                            "supports_preserve_reasoning": True},
                      chat_template=QWEN4_TEMPLATE)]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        route = snap.routes[pid("alpha", "qwen4-iq3-s")]
        assert route.capabilities["tool_calling"] is True
        assert route.capabilities["reasoning"] is True
        assert route.effort == {"supported": ["xhigh", "high", "low", "off"],
                                "selected": None}

        # The worker swaps its loaded model. The cached snapshot still shows
        # the old evidence: catalog reads never probe upstream.
        async with aiohttp.ClientSession() as s:
            async with s.post(origin + "/__control", json={
                "action": "load_model", "model": "other-model",
                "caps": {"supports_tool_calls": False,
                         "supports_preserve_reasoning": False}}) as resp:
                assert resp.status == 200
        cached = reg.snapshot()
        assert cached.routes[pid("alpha", "qwen4-iq3-s")].capabilities["tool_calling"] is True

        # Replacement: the next discovery cycle invalidates the cache and
        # publishes the new model's evidence — no stale capabilities.
        snap = await reg.probe_all()
        assert pid("alpha", "qwen4-iq3-s") not in snap.routes
        route = snap.routes[pid("alpha", "other-model")]
        assert route.capabilities["tool_calling"] is False    # fresh: explicit false
        assert route.capabilities["reasoning"] is None
        assert route.effort is None                           # no stale vocabulary
        # Routing and metadata survive the replacement unchanged.
        assert route.model_id == "other-model"
        assert route.native is not None and route.native["id"] == "other-model"
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_props_and_settings_failures_keep_catalog(make_config):
    """P2.7: the optional /props and /settings probes never gate discovery —
    a worker that answers /v1/models but not /props or /settings still gets a
    full catalog, and the tool/reasoning evidence stays unknown."""
    from aiohttp import web

    async def models(request):
        return web.json_response({"object": "list", "data": [{
            "id": "qwen4-iq3-s", "object": "model", "created": 1,
            "owned_by": "strata", "status": {"value": "loaded"},
            "max_model_len": 262144, "context_length": 262144,
            "max_context_length": 262144,
            "limit": {"context": 262144, "output": 262136},
            "meta": {"n_ctx": 262144,
                     "llamaswap": {"max_output_tokens": 262136}},
            "architecture": {"input_modalities": ["text"],
                             "output_modalities": ["text"]}}]})

    app = web.Application()
    app.router.add_get("/v1/models", models)      # no /props, no /settings
    runner, origin = await start_app(app)
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        assert snap.server("alpha").state == ServerState.READY
        route = snap.routes[pid("alpha", "qwen4-iq3-s")]
        assert route.capabilities["tool_calling"] is None
        assert route.capabilities["reasoning"] is None
        assert route.effort is None
        assert route.context == 262144 and route.output_limit == 262136
    finally:
        await reg.stop()
        await runner.cleanup()


# --- Readable public model IDs (owner decision, 21 December 2026) ------------
#
# ``{model}-{server}-{computed-id}``: the sanitized native model name and the
# approved server display name (both normalized) followed by the FULL
# secret-derived token (the m_ prefix stripped). Computed once per
# publication, advertised by the catalog; the opaque m_ token stays a valid
# routing key and lookup is by the FULL identifier only.

async def test_readable_ids_published_and_resolve_identically(two_servers,
                                                              make_config):
    """Every route publishes a readable ID composed of the native name, the
    approved worker display name and the full computed token. The readable
    table advertises the SAME route object, and both identifiers resolve
    through admission. The same model on different workers yields different
    IDs."""
    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        for server in ("alpha", "beta"):
            opaque_id = pid(server, "qwen4-iq3-s")
            route = snap.routes[opaque_id]
            assert route.readable_id == (f"qwen4-iq3-s-{server}-"
                                         + opaque_id[len("m_"):])
            assert route.server_display == server
            # The readable table advertises the same route object.
            assert snap.readable[route.readable_id] is route
            # The readable ID resolves to the same route + pinned server.
            admitted, admitted_server = await reg.admit(route.readable_id)
            assert admitted is route
            assert admitted_server.name == server
            # The opaque ID stays a valid routing key (backward compatibility).
            admitted2, admitted_server2 = await reg.admit(opaque_id)
            assert admitted2 is route and admitted_server2.name == server
        # The same model on different workers: different readable IDs.
        ra = snap.routes[pid("alpha", "qwen4-iq3-s")].readable_id
        rb = snap.routes[pid("beta", "qwen4-iq3-s")].readable_id
        assert ra != rb
    finally:
        await reg.stop()


async def test_readable_ids_differ_per_model_on_one_worker(make_config):
    """Different models on the same worker yield different readable IDs —
    the computed token is server-qualified per (server, model) pair."""
    runner, origin, _state = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a"),
                                         MockModel("model-b")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        a = snap.routes[pid("alpha", "model-a")]
        b = snap.routes[pid("alpha", "model-b")]
        assert a.readable_id == "model-a-alpha-" + pid("alpha", "model-a")[2:]
        assert b.readable_id == "model-b-alpha-" + pid("alpha", "model-b")[2:]
        assert a.readable_id != b.readable_id
        for route in (a, b):
            admitted, _server = await reg.admit(route.readable_id)
            assert admitted is route
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_fabricated_readable_ids_never_route(two_servers, make_config):
    """Lookup is by the FULL identifier only: the readable model and server
    portions are never parsed or trusted on their own. A readable-looking ID
    whose token belongs to a different pair is never silently rebound — it
    simply does not resolve."""
    (origin_a, _st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        real = snap.routes[pid("alpha", "qwen4-iq3-s")].readable_id
        # An impostor server portion carrying alpha's token: unresolved.
        impostor = "beta-" + real[len("qwen4-iq3-s-alpha-"):]
        with pytest.raises(UnknownModel):
            await reg.admit(impostor)
        # A truncated or extended token: unresolved.
        with pytest.raises(UnknownModel):
            await reg.admit(real[:-1])
        with pytest.raises(UnknownModel):
            await reg.admit(real + "-extra")
        # The bare model name is never an ID.
        with pytest.raises(UnknownModel):
            await reg.admit("qwen4-iq3-s")
        # The full identifier resolves to exactly one route.
        route, server = await reg.admit(real)
        assert (route.server, route.model_id) == ("alpha", "qwen4-iq3-s")
    finally:
        await reg.stop()


async def test_readable_ids_stable_across_republish_rotation_and_rename(
        make_config):
    """Readable IDs are deterministic per publication: the same configuration
    republishes identical IDs (restart-stable through the shared secret);
    rotating the owner key or the worker credential never changes them (the
    secret file is the input); renaming the worker republishes with the new
    display component and the old ID stops resolving; a failed probe retains
    routes with their readable IDs intact."""
    runner, origin, _state = await start_mock(
        MockState(label="alpha", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        snap = await reg.probe_all()
        first = snap.routes[pid("alpha", "qwen4-iq3-s")].readable_id
        assert first == "qwen4-iq3-s-alpha-" + pid("alpha", "qwen4-iq3-s")[2:]
        # Republish: identical IDs (deterministic, restart-stable).
        snap = await reg.probe_all()
        assert snap.routes[pid("alpha", "qwen4-iq3-s")].readable_id == first

        # Rotation: neither the owner key nor the worker credential enters the
        # derivation — the IDs survive a hot reload unchanged.
        await reg.apply_config(make_config(
            [{"name": "alpha", "origin": origin, "api_key": "rotated-key"}],
            api_key="rotated-owner-key"))
        snap = reg.snapshot()
        assert snap.routes[pid("alpha", "qwen4-iq3-s")].readable_id == first

        # Rename: the display component and the server-qualified token follow
        # the new name; the old ID stops resolving.
        await reg.apply_config(make_config([{"name": "gamma",
                                            "origin": origin}]))
        snap = reg.snapshot()
        renamed = snap.routes[pid("gamma", "qwen4-iq3-s")].readable_id
        assert renamed == ("qwen4-iq3-s-gamma-"
                           + pid("gamma", "qwen4-iq3-s")[2:])
        assert renamed != first
        assert pid("alpha", "qwen4-iq3-s") not in snap.routes
        with pytest.raises(UnknownModel):
            await reg.admit(first)

        # Retention: a failed probe keeps the routes visible with their
        # readable IDs intact (the retained path republishes unchanged).
        await reg.apply_config(make_config(
            [{"name": "gamma", "origin": "http://127.0.0.1:1"}],
            probe_timeout_seconds=2))
        snap = reg.snapshot()
        assert snap.server("gamma").state == ServerState.UNREACHABLE
        kept = [r for info in snap.servers if info.name == "gamma"
                for r in info.routes]
        assert any(r.readable_id == renamed for r in kept)
        # Known but not routable: 503-shaped ServerUnavailable, not 404.
        with pytest.raises(ServerUnavailable):
            await reg.admit(renamed)
    finally:
        await reg.stop()
        await runner.cleanup()
