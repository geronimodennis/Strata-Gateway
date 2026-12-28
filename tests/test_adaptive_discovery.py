"""Adaptive per-server discovery (DESIGN section 3, 28 December 2026).

Scheduling, bounded backoff, jitter, offline recovery probes and catalog
coherence. Every timing assertion drives the injected monotonic clock
(``Registry._clock``) and the pinned jitter source (``Registry._random``),
so the schedule is proven exactly in milliseconds — no test waits real
discovery seconds. Probes run against real in-process mock Strata servers.
"""
import asyncio
import random

import pytest

from gateway.mock_server import MockModel, MockState
from gateway.registry import (Registry, ServerInfo, ServerState, UnknownModel,
                              WORKER_IDENTITY_STALE)
from tests.conftest import ID_SECRET, pid, start_mock


class PinnedJitter:
    """A deterministic random source: ``random()`` always returns ``u``
    (0.5 -> factor 1.0, 0.0 -> 0.8, 1.0 -> 1.2)."""

    def __init__(self, u: float = 0.5):
        self.u = u

    def random(self) -> float:
        return self.u


class FakeClock:
    """A monotonic clock the test advances by hand."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


def counting_probes(reg, counter=None):
    """Wrap ``_probe_server`` with a per-server call counter."""
    counter = {} if counter is None else counter
    real = reg._probe_server

    async def counting(server):
        counter[server.name] = counter.get(server.name, 0) + 1
        return await real(server)

    reg._probe_server = counting
    return counter


async def test_healthy_worker_skips_the_old_fixed_poll_rate(make_config):
    """A healthy worker is probed at the LONGER catalog interval (three
    times the 10 s base = 30 s), not at the old fixed 10 s all-worker
    rate: due-ticks at 10 s, 20 s and 29 s probe nothing, the tick at
    30 s probes exactly once — and the full per-server discovery state
    (attempt/success/failure/stale/identities/in-flight) is recorded."""
    runner, origin, _st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    clock = FakeClock()
    reg._clock = clock
    reg._random = PinnedJitter(0.5)             # factor exactly 1.0
    counter = counting_probes(reg)
    try:
        snap = await reg.probe_all()            # startup discovery at t=1000
        assert pid("alpha", "model-a") in snap.routes
        assert counter == {"alpha": 1}
        state = reg._discovery["alpha"]
        assert state.last_attempt == 1000.0
        assert state.last_success == 1000.0
        assert state.consecutive_failures == 0
        assert state.stale is False
        assert state.in_flight is False
        assert state.identities == ("model-a",)
        assert state.next_probe_at == 1030.0     # 3x the 10 s base, jittered
        assert reg._next_wake_in() == 30.0

        # The old fixed schedule would re-probe every 10 s; adaptive does not.
        for at in (1010.0, 1020.0, 1029.9):
            clock.now = at
            snap = await reg._tick()
            assert counter == {"alpha": 1}       # no probe at the old rate
            assert pid("alpha", "model-a") in snap.routes

        clock.now = 1030.0
        snap = await reg._tick()                 # one healthy re-probe
        assert counter == {"alpha": 2}
        assert pid("alpha", "model-a") in snap.routes
        assert reg._discovery["alpha"].next_probe_at == 1060.0
        assert reg._next_wake_in() == 30.0
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_failing_worker_backs_off_without_blocking_healthy(make_config):
    """A failing worker backs off exponentially from the base (10 -> 20 ->
    40 s, bounded by the maximum) and is probed ONLY on its own backoff
    schedule, while the healthy worker keeps its steady 30 s cadence —
    one worker's failures never delay, duplicate or starve the other's
    probing, and its last-known catalog stays visible throughout."""
    runner_a, origin_a, st_a = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    runner_b, origin_b, _st_b = await start_mock(
        MockState(label="beta", models=[MockModel("model-b")]))
    cfg = make_config([{"name": "alpha", "origin": origin_a},
                       {"name": "beta", "origin": origin_b}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    clock = FakeClock()
    reg._clock = clock
    reg._random = PinnedJitter(0.5)             # factor exactly 1.0
    counter = counting_probes(reg)
    try:
        await reg.probe_all()                   # t=1000, both healthy
        assert counter == {"alpha": 1, "beta": 1}
        st_a.unauthorized = True                # alpha's discovery fails (401)

        alpha_gaps = []
        # t=1030: both due on the healthy cadence; alpha fails once.
        clock.now = 1030.0
        snap = await reg._tick()
        assert counter == {"alpha": 2, "beta": 2}
        info = snap.server("alpha")
        assert info.state == ServerState.UNAUTHORIZED
        assert [r.model_id for r in info.routes] == ["model-a"]  # retained
        assert pid("alpha", "model-a") not in snap.routes        # not routed
        assert pid("beta", "model-b") in snap.routes
        state = reg._discovery["alpha"]
        assert state.consecutive_failures == 1
        alpha_gaps.append(state.next_probe_at - clock.now)       # 10 s base

        # Between schedules nobody probes: the failing worker waits its
        # backoff and the healthy worker waits its catalog interval.
        clock.now = 1035.0
        await reg._tick()
        assert counter == {"alpha": 2, "beta": 2}

        # t=1040: only alpha is due — its probe never touches beta.
        clock.now = 1040.0
        await reg._tick()
        assert counter == {"alpha": 3, "beta": 2}
        state = reg._discovery["alpha"]
        assert state.consecutive_failures == 2
        alpha_gaps.append(state.next_probe_at - clock.now)       # 20 s

        # t=1060: both due again; alpha's backoff keeps growing.
        clock.now = 1060.0
        snap = await reg._tick()
        assert counter == {"alpha": 4, "beta": 3}
        state = reg._discovery["alpha"]
        assert state.consecutive_failures == 3
        alpha_gaps.append(state.next_probe_at - clock.now)       # 40 s
        assert snap.server("beta").consecutive_failures == 0

        # t=1090: alpha still backs off — the healthy worker alone is
        # probed on its own steady cadence.
        clock.now = 1090.0
        snap = await reg._tick()
        assert counter == {"alpha": 4, "beta": 4}
        assert pid("beta", "model-b") in snap.routes
        assert [r.model_id for r in snap.server("alpha").routes] == ["model-a"]

        assert alpha_gaps == [10.0, 20.0, 40.0]   # exponential, bounded
        assert all(g <= 300.0 for g in alpha_gaps)
    finally:
        await reg.stop()
        await runner_a.cleanup()
        await runner_b.cleanup()


async def test_offline_worker_gets_slow_bounded_recovery_probes(make_config):
    """An unreachable worker is excluded from normal catalog discovery and
    receives only slow, bounded recovery probes: the backoff doubles from
    the base and caps at the configured maximum (10 -> 20 -> 40 -> 80 ->
    160 -> 300 -> 300 s), no probe fires before its due time, and the
    first probe that succeeds publishes the new complete catalog and
    resets the schedule to the healthy cadence."""
    runner, origin, st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    clock = FakeClock()
    reg._clock = clock
    reg._random = PinnedJitter(0.5)             # factor exactly 1.0
    counter = counting_probes(reg)
    try:
        await reg.probe_all()                   # t=1000, healthy
        st.unauthorized = True                  # the worker goes dark

        clock.now = 1030.0                      # due on the healthy cadence
        await reg._tick()                       # failure 1
        assert counter == {"alpha": 2}
        now = clock.now
        for failures, delay in enumerate((10.0, 20.0, 40.0, 80.0, 160.0,
                                          300.0, 300.0), start=1):
            # Excluded from normal discovery: no probe before the recovery
            # probe is due...
            clock.now = now + delay - 0.01
            await reg._tick()
            assert counter["alpha"] == failures + 1
            # ...and exactly one slow recovery probe at its due time.
            clock.now = now + delay
            await reg._tick()
            assert counter["alpha"] == failures + 2
            state = reg._discovery["alpha"]
            assert state.consecutive_failures == failures + 1
            expected_next = min(10.0 * 2 ** failures, 300.0)
            assert state.next_probe_at == clock.now + expected_next
            now = clock.now
        assert counter["alpha"] == 9            # 1 startup + 8 failures
        assert reg._discovery["alpha"].consecutive_failures == 8

        # The worker comes back with a NEW catalog; the next scheduled
        # recovery probe publishes it completely and resets the schedule.
        st.unauthorized = False
        st.models = [MockModel("model-b"), MockModel("model-c")]
        clock.now = now + 300.0
        snap = await reg._tick()
        assert counter["alpha"] == 10
        assert pid("alpha", "model-b") in snap.routes
        assert pid("alpha", "model-c") in snap.routes
        assert pid("alpha", "model-a") not in snap.routes
        state = reg._discovery["alpha"]
        assert state.consecutive_failures == 0
        assert state.stale is False
        assert state.identities == ("model-b", "model-c")
        assert state.last_success == clock.now
        assert state.next_probe_at == clock.now + 30.0   # healthy again
    finally:
        await reg.stop()
        await runner.cleanup()


def test_jitter_bounds_are_exact_and_deterministic(make_config):
    """The +/-20% jitter of every scheduled delay: exact with an injected
    source, in-bounds and non-uniform with a real seeded source, and
    applied by the outcome scheduler itself to healthy and backoff delays."""
    cfg = make_config([{"name": "alpha", "origin": "http://127.0.0.1:1"}])
    reg = Registry(cfg, id_secret=ID_SECRET)

    # Pinned source: the exact factor bounds of DISCOVERY_JITTER.
    for u, factor in ((0.0, 0.8), (0.5, 1.0), (1.0, 1.2)):
        reg._random = PinnedJitter(u)
        assert reg._jitter(30.0) == pytest.approx(30.0 * factor)

    # A real seeded source stays inside the bounds on every draw and
    # actually varies — workers can never drift into lockstep.
    reg._random = random.Random(20261228)
    draws = [reg._jitter(30.0) for _ in range(200)]
    assert all(24.0 <= d <= 36.0 for d in draws)
    assert len(set(draws)) > 1

    # The scheduler applies the jitter to BOTH cadences.
    reg._clock = lambda: 500.0
    healthy = ServerInfo(name="alpha", origin="http://127.0.0.1:1",
                         state=ServerState.READY)
    failed = ServerInfo(name="alpha", origin="http://127.0.0.1:1",
                        state=ServerState.UNREACHABLE)
    reg._random = PinnedJitter(0.0)             # factor 0.8
    reg._note_outcome("alpha", healthy)
    assert reg._discovery["alpha"].next_probe_at == pytest.approx(524.0)
    reg._note_outcome("alpha", failed)
    assert reg._discovery["alpha"].next_probe_at == pytest.approx(508.0)
    reg._random = PinnedJitter(1.0)             # factor 1.2
    reg._note_outcome("alpha", failed)
    # second failure: base 10 s doubled to 20 s, scaled by 1.2 -> +24 s
    assert reg._discovery["alpha"].next_probe_at == pytest.approx(524.0)


async def test_identity_mismatch_triggers_one_immediate_coalesced_refresh(
        make_config):
    """A model-identity mismatch (the worker swapped A -> B) marks the
    catalog stale, makes the server due at once and triggers exactly ONE
    coalesced probe — even when the periodic due-tick fires while the
    refresh is still in flight. The fresh catalog publishes, the stale
    flag clears and the schedule returns to the healthy cadence."""
    runner, origin, st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    clock = FakeClock()
    reg._clock = clock
    reg._random = PinnedJitter(0.5)
    try:
        await reg.probe_all()                   # t=1000, model A published
        assert pid("alpha", "model-a") in reg.snapshot().routes

        # The worker swaps to model B; hold the first re-probe open.
        st.models = [MockModel("model-b")]
        gate = asyncio.Event()
        counter = {"n": 0}
        real = reg._probe_server

        async def held(server):
            counter["n"] += 1
            if counter["n"] == 1:
                await gate.wait()
            return await real(server)

        reg._probe_server = held
        marked = []
        real_mark = reg._mark_stale

        def mark(name):                          # record the stale trigger
            marked.append(name)
            real_mark(name)

        reg._mark_stale = mark

        # The P0.5 dispatch-time identity check observes the swap.
        server = reg._by_name["alpha"]
        outcome, loaded = await reg.verify_worker_model(server, "model-a")
        assert (outcome, loaded) == (WORKER_IDENTITY_STALE, "model-b")
        await asyncio.sleep(0.05)                # the refresh probe starts
        assert marked == ["alpha"]               # stale recorded once
        assert counter["n"] == 1
        assert reg._discovery["alpha"].stale is True
        assert reg._discovery["alpha"].in_flight is True

        # The periodic due-tick fires while the refresh is in flight: it
        # JOINS the same probe instead of stacking a second one.
        tick = asyncio.ensure_future(reg._tick())
        await asyncio.sleep(0.05)
        assert counter["n"] == 1                 # still ONE probe total

        gate.set()
        snap = await tick
        assert pid("alpha", "model-b") in snap.routes   # fresh catalog
        assert pid("alpha", "model-a") not in snap.routes
        state = reg._discovery["alpha"]
        assert counter["n"] == 1                 # the whole burst: one probe
        assert state.stale is False
        assert state.in_flight is False
        assert state.consecutive_failures == 0
        assert state.identities == ("model-b",)
        assert state.last_success == clock.now
        assert state.next_probe_at == clock.now + 30.0  # healthy cadence
    finally:
        await reg.stop()
        await runner.cleanup()


async def test_last_known_catalog_is_fully_replaced_after_recovery(
        make_config):
    """The published catalog is only ever replaced by a COMPLETE successful
    discovery response: through a discovery outage every failing tick keeps
    the last-known models exactly as they were (list, detail and last
    success unchanged), and the first successful probe after recovery
    publishes the worker's new catalog wholesale — the old models leave
    list, detail and admission together, nothing merges."""
    runner, origin, st = await start_mock(
        MockState(label="alpha", models=[MockModel("model-a"),
                                         MockModel("model-a2")]))
    cfg = make_config([{"name": "alpha", "origin": origin}])
    reg = Registry(cfg, id_secret=ID_SECRET)
    clock = FakeClock()
    reg._clock = clock
    reg._random = PinnedJitter(0.5)
    counting_probes(reg)
    try:
        snap = await reg.probe_all()            # t=1000: [a, a2]
        assert [r.model_id for r in snap.server("alpha").routes] == [
            "model-a", "model-a2"]
        # ServerInfo timestamps are real monotonic time (the schedule uses
        # the injected clock); retention must keep the startup success.
        startup_success = snap.server("alpha").last_success
        assert startup_success is not None
        st.unauthorized = True                  # discovery outage begins
        st.models = [MockModel("model-b")]      # catalog swaps while dark

        # Three failing ticks on the backoff schedule (1030 -> 1040 -> 1060):
        # the last-known catalog survives COMPLETE and untouched.
        for at, failures in ((1030.0, 1), (1040.0, 2), (1060.0, 3)):
            clock.now = at
            snap = await reg._tick()
            info = snap.server("alpha")
            assert [r.model_id for r in info.routes] == ["model-a",
                                                         "model-a2"]
            assert info.last_success == startup_success
            assert info.consecutive_failures == failures
            state = reg._discovery["alpha"]
            assert state.last_success == 1000.0     # schedule keeps history
            assert state.identities == ("model-a", "model-a2")
            assert state.consecutive_failures == failures

        # Recovery: one successful probe publishes [b] WHOLESALE.
        st.unauthorized = False
        clock.now = 1100.0                      # due after the 40 s backoff
        snap = await reg._tick()
        info = snap.server("alpha")
        assert [r.model_id for r in info.routes] == ["model-b"]
        assert info.last_success is not None
        assert info.last_success >= startup_success
        assert info.consecutive_failures == 0
        assert pid("alpha", "model-b") in snap.routes
        assert pid("alpha", "model-a") not in snap.routes
        assert pid("alpha", "model-a2") not in snap.routes
        assert reg.catalog_route(pid("alpha", "model-a")) is None
        assert reg.catalog_route(pid("alpha", "model-a2")) is None
        state = reg._discovery["alpha"]
        assert state.identities == ("model-b",)
        assert state.last_success == 1100.0
        assert state.next_probe_at == 1130.0
        route, _server = await reg.admit(pid("alpha", "model-b"))
        assert route.model_id == "model-b"
        with pytest.raises(UnknownModel):
            await reg.admit(pid("alpha", "model-a"))
    finally:
        await reg.stop()
        await runner.cleanup()

