"""Registry discovery, states, admission and the model-swap guard.

Runs against real in-process mock Strata servers (two of them, per the plan's
duplicate-ID and swap gates).
"""
import asyncio
import time
from dataclasses import replace

import pytest

from gateway.mock_server import MockModel, MockState
from gateway.registry import (Registry, ServerInfo, ServerState, ServerUnavailable,
                              StaleIdentity, UnknownModel, Route,
                              WORKER_IDENTITY_OK, WORKER_IDENTITY_STALE,
                              WORKER_IDENTITY_UNKNOWN)
from tests.conftest import ID_SECRET, pid, start_broken, start_mock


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


async def test_unloaded_server_loses_routes(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    try:
        await reg.probe_all()
        st_a.loaded = False
        snap = await reg.probe_all()
        assert snap.server("alpha").state == ServerState.UNLOADED
        assert pid("alpha", "qwen4-iq3-s") not in snap.routes
        with pytest.raises(UnknownModel):
            await reg.admit(pid("alpha", "qwen4-iq3-s"))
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
    snap = reg._merge(infos)
    assert list(snap.routes) == [pid("x", "y")]
    assert snap.routes[pid("x", "y")].server == "a"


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
        real_probe = reg._probe_server

        async def slow_probe(server):
            if not first["done"]:
                first["done"] = True
                await gate.wait()          # hold ONLY the in-flight probe open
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

        # Release the stale probe: its old-backend results must yield.
        gate.set()
        yielded = await inflight
        assert yielded is reg.snapshot()                # returned, not published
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

        # Pinned: the backend stops serving the model -> stale, never rebound.
        st_a.models = []
        await reg.probe_all()
        with pytest.raises(StaleIdentity):
            await reg.admit("fast")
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
