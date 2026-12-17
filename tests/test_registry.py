"""Registry discovery, states, admission and the model-swap guard.

Runs against real in-process mock Strata servers (two of them, per the plan's
duplicate-ID and swap gates).
"""
import asyncio

import pytest

from gateway.mock_server import MockModel, MockState
from gateway.registry import (Registry, ServerInfo, ServerState, ServerUnavailable,
                              StaleIdentity, UnknownModel, Route)
from tests.conftest import start_broken, start_mock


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
    reg = Registry(cfg)
    try:
        snap = await reg.probe_all()
        assert set(snap.routes) == {"alpha--qwen4-iq3-s", "beta--qwen4-iq3-s"}
        route = snap.routes["alpha--qwen4-iq3-s"]
        assert route.model_id == "qwen4-iq3-s"
        assert route.context == 131072 and route.output_limit == 131064
        assert snap.server("alpha").state == ServerState.READY
        admitted = await reg.admit("alpha--qwen4-iq3-s")
        assert admitted.server == "alpha" and admitted.model_id == "qwen4-iq3-s"
    finally:
        await reg.stop()


async def test_add_remove_rename_across_two_servers(two_servers, make_config):
    (origin_a, st_a), (origin_b, st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg)
    try:
        snap = await reg.probe_all()
        assert "alpha--qwen4-iq3-s" in snap.routes

        # Add.
        st_a.models.append(MockModel("new-model", context=8192, output=8128))
        snap = await reg.probe_all()
        assert "alpha--new-model" in snap.routes
        assert snap.routes["alpha--new-model"].context == 8192

        # Remove.
        st_a.models = [m for m in st_a.models if m.id != "new-model"]
        snap = await reg.probe_all()
        assert "alpha--new-model" not in snap.routes

        # Rename.
        st_a.models[0].id = "renamed-model"
        snap = await reg.probe_all()
        assert "alpha--qwen4-iq3-s" not in snap.routes
        assert "alpha--renamed-model" in snap.routes

        # Same model id on both servers: distinct stable IDs, own limits.
        st_b.models[0].id = "qwen4-iq3-s"
        st_a.models[0].id = "qwen4-iq3-s"
        snap = await reg.probe_all()
        assert snap.routes["alpha--qwen4-iq3-s"].context == 131072
        assert snap.routes["beta--qwen4-iq3-s"].context == 262144
    finally:
        await reg.stop()


async def test_busy_worker_stays_visible_and_routable(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg)
    try:
        await reg.probe_all()
        st_a.busy = True
        st_a.phase = "generating"
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.BUSY
        assert info.busy_detail.get("phase") == "generating"
        assert "alpha--qwen4-iq3-s" in snap.routes
        await reg.admit("alpha--qwen4-iq3-s")
    finally:
        await reg.stop()


async def test_unloaded_server_loses_routes(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg)
    try:
        await reg.probe_all()
        st_a.loaded = False
        snap = await reg.probe_all()
        assert snap.server("alpha").state == ServerState.UNLOADED
        assert "alpha--qwen4-iq3-s" not in snap.routes
        with pytest.raises(UnknownModel):
            await reg.admit("alpha--qwen4-iq3-s")
    finally:
        await reg.stop()


async def test_unauthorized_keeps_visible_but_excluded(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg)
    try:
        first = await reg.probe_all()
        last_success = first.server("alpha").last_success
        st_a.unauthorized = True
        snap = await reg.probe_all()
        info = snap.server("alpha")
        assert info.state == ServerState.UNAUTHORIZED
        assert info.last_success == last_success       # visibility preserved
        assert info.consecutive_failures == 1
        assert any(r.public_id == "alpha--qwen4-iq3-s" for r in info.routes)
        assert "alpha--qwen4-iq3-s" not in snap.routes  # excluded from traffic
        with pytest.raises(ServerUnavailable):
            await reg.admit("alpha--qwen4-iq3-s")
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
    reg = Registry(cfg)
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
    reg = Registry(cfg)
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
    reg = Registry(cfg)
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
    reg = Registry(cfg)
    try:
        await reg.probe_all()
        with pytest.raises(StaleIdentity):
            await reg.admit("alpha--qwen4-iq3-s")
    finally:
        await reg.stop()

    cfg_ok = make_config([{"name": "alpha", "origin": origin_a,
                           "expected_model": "qwen4-iq3-s"}])
    reg2 = Registry(cfg_ok)
    try:
        await reg2.probe_all()
        route = await reg2.admit("alpha--qwen4-iq3-s")
        assert route.model_id == "qwen4-iq3-s"
    finally:
        await reg2.stop()


async def test_background_loop_reflects_changes(two_servers, make_config):
    (origin_a, st_a), (origin_b, _st_b) = two_servers
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}],
                      discovery_interval_seconds=0.2, probe_timeout_seconds=1.0)
    reg = Registry(cfg)
    try:
        await reg.start()
        await probe_until(reg, lambda s: "alpha--qwen4-iq3-s" in s.routes)
        st_a.models.append(MockModel("hot-added"))
        await probe_until(reg, lambda s: "alpha--hot-added" in s.routes)
    finally:
        await reg.stop()


def test_merge_collision_defense(make_config):
    cfg = make_config([{"name": "a", "origin": "http://127.0.0.1:9"},
                       {"name": "b", "origin": "http://127.0.0.1:10"}])
    reg = Registry(cfg)
    shared = Route(public_id="x--y", server="a", model_id="y")
    clash = Route(public_id="x--y", server="b", model_id="y")
    infos = [
        ServerInfo(name="a", origin="http://127.0.0.1:9", state=ServerState.READY,
                   routes=(shared,)),
        ServerInfo(name="b", origin="http://127.0.0.1:10", state=ServerState.READY,
                   routes=(clash,)),
    ]
    snap = reg._merge(infos)
    assert list(snap.routes) == ["x--y"]
    assert snap.routes["x--y"].server == "a"


async def test_empty_server_list_keeps_snapshot_serving(make_config):
    cfg = make_config([])
    reg = Registry(cfg)
    try:
        snap = await reg.probe_all()
        assert snap.routes == {}
        with pytest.raises(UnknownModel):
            await reg.admit("anything--x")
    finally:
        await reg.stop()
