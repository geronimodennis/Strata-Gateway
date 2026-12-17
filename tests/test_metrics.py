"""Metrics collector tests: state labels, rate windows, resets, redaction.

``apply()`` is a pure function of (payload, now), so these run without sockets.
Two integration tests exercise the polling path (with and without backend
auth) against a mock server.
"""
import json

import pytest

from gateway.config import validate_config
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import new_session
from gateway.registry import Registry
from tests.conftest import start_mock


def make_collector(**overrides):
    cfg = validate_config({
        "api_key": "k",
        "servers": [{"name": "a", "origin": "http://127.0.0.1:9"}],
        **overrides,
    }, env={})
    return MetricsCollector(cfg, None)


def live(**kw):
    base = {"state": "idle", "generated": 0, "prompt_tokens": 0}
    base.update(kw)
    return {"engine": {"version": "mock-0.1"}, "live": base, "requests": []}


# --- state labels -----------------------------------------------------------

def test_state_labels():
    c = make_collector()
    t = 1000.0
    c.apply("a", live(state="idle"), t)
    assert c.metrics_of("a").state == "idle"
    c.apply("a", live(state="generating", generated=3), t + 1)
    assert c.metrics_of("a").state == "generating"
    c.apply("a", live(state="unloaded"), t + 2)
    assert c.metrics_of("a").state == "unloaded"


def test_stale_label_after_missed_cycles():
    c = make_collector(metrics_interval_seconds=1.0)
    t = 1000.0
    c.apply("a", live(), t)
    c.apply("a", live(), t + 4.0)          # more than 3x the interval late
    assert c.metrics_of("a").state == "stale"


def test_fully_cached_prompt_labelled_cached():
    c = make_collector()
    record = {"id": "r1", "time": 999.0, "prompt_read": 0, "reused": 512,
              "output_tokens": 8, "prompt_ms": 0.0, "decode_ms": 240.0,
              "first_engine_token_s": 0.0, "finish": "stop"}
    c.apply("a", {"engine": {"version": "v"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": [record]}, 1000.0)
    assert c.metrics_of("a").state == "cached"


# --- rate windows -----------------------------------------------------------

def test_decode_rate_rolling_window():
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    assert c.metrics_of("a").live_decode_tok_s is None   # first sample: no delta
    for dt, gen in [(1.0, 10), (2.0, 25), (3.0, 40), (4.0, 55)]:
        c.apply("a", live(state="generating", generated=gen), t0 + dt)
    # Deltas 10+15+15+15 = 55 tokens over a 3.0s span.
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(55 / 3.0)


def test_window_prunes_older_than_five_seconds():
    # Interval 2.0 so the gaps below stay inside the stale threshold (3x).
    c = make_collector(metrics_interval_seconds=2.0)
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=20), t0 + 1.0)
    c.apply("a", live(state="generating", generated=40), t0 + 2.0)
    c.apply("a", live(state="generating", generated=60), t0 + 6.0)
    c.apply("a", live(state="generating", generated=80), t0 + 10.0)
    # The t+1 and t+2 deltas are pruned; only the last two survive:
    # 20+20 tokens over a 4.0s span.
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(40 / 4.0)


def test_counter_reset_never_goes_negative():
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=30), t0 + 1)
    c.apply("a", live(state="generating", generated=60), t0 + 2)
    c.apply("a", live(state="generating", generated=5), t0 + 3)   # new request
    m = c.metrics_of("a")
    assert all(delta >= 0 for _, delta in m._window)
    assert m._last_generated == 5
    c.apply("a", live(state="generating", generated=15), t0 + 4)
    assert m.live_decode_tok_s is not None


def test_prefill_rate_from_prompt_read_deltas():
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0, prompt_read=100), t0)
    assert c.metrics_of("a").live_prefill_tok_s is None
    c.apply("a", live(state="generating", generated=2, prompt_read=600), t0 + 2.0)
    # 500 newly evaluated tokens over 2.0s.
    assert c.metrics_of("a").live_prefill_tok_s == pytest.approx(250.0)


def test_rates_clear_when_not_generating():
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0, prompt_read=10), t0)
    c.apply("a", live(state="generating", generated=5, prompt_read=110), t0 + 1)
    c.apply("a", live(state="idle", generated=5), t0 + 2)
    m = c.metrics_of("a")
    assert m.live_decode_tok_s is None
    assert m.live_prefill_tok_s is None


# --- per-request phase averages ----------------------------------------------

def test_request_phase_averages():
    c = make_collector()
    record = {"id": "req-1", "time": 999.0, "finish": "stop",
              "prompt_read": 1000, "reused": 200, "output_tokens": 50,
              "prompt_ms": 2000.0, "decode_ms": 1000.0,
              "first_engine_token_s": 2.1,
              "drafts_offered": 30, "drafts_accepted": 20}
    c.apply("a", {"engine": {"version": "0.1.80"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": [record]}, 1000.0)
    m = c.metrics_of("a")
    assert m.engine_version == "0.1.80"
    t = m.last_request
    assert t.id == "req-1"
    assert t.prompt_read == 1000 and t.reused == 200 and t.output_tokens == 50
    assert t.first_token_s == pytest.approx(2.1)
    assert t.prefill_tok_s == pytest.approx(500.0)    # 1000 tokens / 2.0s
    assert t.decode_tok_s == pytest.approx(50.0)      # 50 tokens / 1.0s
    assert t.drafts_offered == 30 and t.drafts_accepted == 20


def test_engine_restart_counted():
    c = make_collector()
    t = 1000.0
    c.apply("a", {"engine": {"version": "v1"}, "live": {"state": "idle"},
                  "requests": []}, t)
    c.apply("a", {"engine": {"version": "v2"}, "live": {"state": "idle"},
                  "requests": []}, t + 1)
    assert c.metrics_of("a").restarts == 1


def test_metrics_missing_on_busy_without_timing():
    c = make_collector()
    record = {"id": "req-1", "time": 999.0, "finish": "stop",
              "prompt_read": None, "reused": 0, "output_tokens": None,
              "prompt_ms": None, "decode_ms": None, "first_engine_token_s": None}
    c.apply("a", {"engine": {"version": "v"},
                  "live": {"state": "generating", "generated": 10},
                  "requests": [record]}, 1000.0)
    assert c.metrics_of("a").metrics_missing is True


def test_history_bounded():
    c = make_collector(metrics_interval_seconds=1.0, history_seconds=5.0)
    t = 1000.0
    for i in range(12):
        c.apply("a", live(), t + i)
    assert len(c.metrics_of("a").history) == 5


# --- redaction -----------------------------------------------------------------

def test_public_view_redacts_ids_versions_and_content():
    c = make_collector()
    record = {"id": "secret-req-id", "time": 999.0, "finish": "stop",
              "prompt_read": 100, "reused": 0, "output_tokens": 10,
              "prompt_ms": 1000.0, "decode_ms": 500.0,
              "first_engine_token_s": 1.0,
              "prompt": "the actual prompt text",
              "tail": "generated text fragment"}
    c.apply("a", {"engine": {"version": "hidden-version", "model": "secret-model"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": [record]}, 1000.0)
    row = c.public_view()[0]
    assert set(row) == {"server", "health", "decode_tok_s", "prefill_tok_s",
                        "first_token_latency_s", "updated"}
    blob = json.dumps(row)
    for secret in ("secret-req-id", "hidden-version", "the actual prompt text",
                   "generated text fragment", "secret-model"):
        assert secret not in blob


def test_admin_view_keeps_detail():
    c = make_collector()
    record = {"id": "req-1", "time": 999.0, "finish": "stop", "prompt_read": 10,
              "reused": 0, "output_tokens": 5, "prompt_ms": 100.0,
              "decode_ms": 50.0, "first_engine_token_s": 0.1}
    c.apply("a", {"engine": {"version": "v9"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": [record]}, 1000.0)
    row = c.admin_view()[0]
    assert row["engine_version"] == "v9"
    assert row["last_request"]["id"] == "req-1"


# --- polling integration --------------------------------------------------------

async def test_poll_once_samples_backend_with_key(make_config):
    runner, origin, _state = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key="backend-secret"))
    session = new_session()
    try:
        cfg = make_config([{"name": "alpha", "origin": origin,
                            "api_key": "backend-secret"}])
        registry = Registry(cfg, session)
        await registry.probe_all()
        metrics = MetricsCollector(cfg, registry, session)
        await metrics.poll_once()
        m = metrics.metrics_of("alpha")
        assert m is not None                     # the key was sent correctly
        assert m.engine_version == "mock-0.1"
        assert m.state in ("idle", "generating")
        await metrics.stop()
        await registry.stop()
    finally:
        await session.close()
        await runner.cleanup()


async def test_poll_once_auth_failure_leaves_no_metrics(make_config):
    runner, origin, _state = await start_mock(
        MockState(label="m", models=[MockModel("qwen4-iq3-s")],
                  api_key="backend-secret"))
    session = new_session()
    try:
        cfg = make_config([{"name": "alpha", "origin": origin,
                            "api_key": "wrong-secret"}])
        registry = Registry(cfg, session)
        await registry.probe_all()               # UNAUTHORIZED at discovery
        metrics = MetricsCollector(cfg, registry, session)
        await metrics.poll_once()
        assert metrics.metrics_of("alpha") is None
        await metrics.stop()
        await registry.stop()
    finally:
        await session.close()
        await runner.cleanup()