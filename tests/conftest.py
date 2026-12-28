"""Shared fixtures: in-process mock Strata servers on real sockets."""
from __future__ import annotations

import socket

import pytest
from aiohttp import web

from gateway.ids import public_id
from gateway.mock_server import MockModel, MockState, make_app

#: Shared secret for the test fleet (P0.6): every harness builds its Registry
#: with ``id_secret=ID_SECRET`` so tests can compute the exact opaque public
#: IDs instead of readable ``server--model`` literals.
ID_SECRET = b"strata-gateway-test-secret"


def pid(server: str, model: str) -> str:
    """The opaque public ID for a (server, model) pair under ID_SECRET."""
    return public_id(ID_SECRET, server, model)


async def start_app(app, handler_cancellation: bool = False):
    """Start any aiohttp app on an ephemeral port. Returns (runner, origin).

    ``handler_cancellation`` mirrors production: aiohttp cancels a request
    handler when its client connection is lost.
    """
    runner = web.AppRunner(app, handler_cancellation=handler_cancellation)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    addr = runner.addresses[0]
    port = addr["port"] if isinstance(addr, dict) else addr[1]
    return runner, f"http://127.0.0.1:{port}"


async def start_mock(state: MockState):
    """Start a mock server on an ephemeral port. Returns (runner, origin, state)."""
    app, st = make_app(state)
    return await start_app(app) + (st,)


def free_port() -> int:
    """A free loopback TCP port — a 'worker restart' rebinds the SAME one."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def start_mock_on_port(state: MockState, port: int):
    """Start a mock on an explicit port. Returns (runner, origin, state) —
    used to restart a worker at the same origin (A -> B through a restart)."""
    app, st = make_app(state)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner, f"http://127.0.0.1:{port}", st


async def start_broken():
    """A server whose /v1/models answers with plain text (incompatible)."""

    async def handler(request):
        return web.Response(text="hello", content_type="text/plain")

    app = web.Application()
    app.router.add_get("/v1/models", handler)
    return await start_app(app)


@pytest.fixture
async def two_servers():
    """Two mock Strata servers serving different models (duplicate-ID testbed)."""
    runner_a, origin_a, st_a = await start_mock(
        MockState(label="alpha", models=[MockModel("qwen4-iq3-s", context=131072, output=131064)]))
    runner_b, origin_b, st_b = await start_mock(
        MockState(label="beta", models=[MockModel("qwen4-iq3-s", context=262144, output=262136)]))
    yield (origin_a, st_a), (origin_b, st_b)
    await runner_a.cleanup()
    await runner_b.cleanup()


@pytest.fixture
def make_config():
    from gateway.config import validate_config

    def _make(servers, **overrides):
        data = {"api_key": "test-owner-key", "servers": servers, **overrides}
        return validate_config(data, env={})

    return _make
