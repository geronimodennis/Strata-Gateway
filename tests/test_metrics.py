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
from tests.conftest import ID_SECRET, start_mock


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


def test_reading_state_preserved_not_collapsed_to_idle():
    """The native engine reports live.state "reading" while prefilling a prompt
    (fixtures/ally/metrics_after.json; terminal/serve/web/app.js renderMonitor).
    It must survive as "reading", not collapse to "idle" — otherwise the
    dashboard's state indicator reads idle while Strata's own Monitor shows
    Reading (owner report, 19 December 2026)."""
    c = make_collector()
    c.apply("a", live(state="reading", prompt_tokens=148952), 1000.0)
    m = c.metrics_of("a")
    assert m.state == "reading"
    assert m.live["state"] == "reading"          # the raw live state is kept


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
    """P1.9: every delta is matched to its ACTUAL elapsed interval. The
    baseline is captured at the first sample (t0), so the window spans from
    the first interval's start to the last sample — never an off-by-one span."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    assert c.metrics_of("a").live_decode_tok_s is None   # first sample: no delta
    for dt, gen in [(1.0, 10), (2.0, 25), (3.0, 40), (4.0, 55)]:
        c.apply("a", live(state="generating", generated=gen), t0 + dt)
    # Deltas 10+15+15+15 = 55 tokens over the 4.0s from the first interval's
    # start (t0) to the last sample (t0+4).
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(55 / 4.0)


def test_constant_rate_reports_constant():
    """P1.9 reviewer reproduction: a constant actual rate of 10 t/s must
    report 10.0 t/s — not 20.0, 15.0, 13.3, 12.5 from an off-by-one span."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    for dt in range(1, 6):
        c.apply("a", live(state="generating", generated=10 * dt), t0 + dt)
        assert c.metrics_of("a").live_decode_tok_s == pytest.approx(10.0), \
            f"step {dt}"


def test_zero_progress_reports_no_rate():
    """A frozen counter (no progress) invents no delta: the rate is the sum
    of real deltas over the real span, and never divides by zero progress."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=10), t0)
    c.apply("a", live(state="generating", generated=10), t0 + 1)
    c.apply("a", live(state="generating", generated=10), t0 + 2)
    # No delta at all: no rate.
    assert c.metrics_of("a").live_decode_tok_s is None
    # One real delta after the freeze: 10 tokens over the interval since the
    # baseline was captured (t0..t0+3) — the frozen span is part of it.
    c.apply("a", live(state="generating", generated=20), t0 + 3)
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(10 / 3.0)


def test_counter_reset_uses_the_new_baseline_span():
    """A counter reset re-baselines at the reset sample; the next delta is
    matched to the interval since that reset — never across the boundary."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=30), t0 + 1)
    c.apply("a", live(state="generating", generated=60), t0 + 2)
    c.apply("a", live(state="generating", generated=5), t0 + 3)    # new request
    m = c.metrics_of("a")
    assert all(delta >= 0 for _, delta in m._window)
    assert m._last_generated == 5
    # The reset sample re-baselines at t0+3; the next delta (10 tokens) is
    # matched to [t0+3, t0+4] only for the new request — the window still
    # holds the earlier real deltas, each on its own interval.
    c.apply("a", live(state="generating", generated=15), t0 + 4)
    assert m.live_decode_tok_s is not None


def test_variable_sampling_intervals_match_their_spans():
    """Irregular poll gaps: each delta keeps its own interval, so the rate
    is sum(deltas) / (last sample - first interval start)."""
    c = make_collector(metrics_interval_seconds=3.0)
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=30), t0 + 0.5)   # 60 t/s
    c.apply("a", live(state="generating", generated=40), t0 + 4.0)   # 2.5 t/s
    # 30+10 = 40 tokens over 4.0s.
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(40 / 4.0)


def test_window_prunes_older_than_five_seconds():
    # Interval 2.0 so the gaps below stay inside the stale threshold (3x).
    c = make_collector(metrics_interval_seconds=2.0)
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=20), t0 + 1.0)
    c.apply("a", live(state="generating", generated=40), t0 + 2.0)
    c.apply("a", live(state="generating", generated=60), t0 + 6.0)
    c.apply("a", live(state="generating", generated=80), t0 + 10.0)
    # The t0 and t0+1 interval starts are pruned (older than the 5s window);
    # the surviving entry covers [t0+6, t0+10]: 20 tokens over 4.0s.
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(20 / 4.0)


def test_prefill_rate_from_prompt_read_deltas():
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0, prompt_read=100), t0)
    assert c.metrics_of("a").live_prefill_tok_s is None
    c.apply("a", live(state="generating", generated=2, prompt_read=600), t0 + 2.0)
    # 500 newly evaluated tokens over 2.0s.
    assert c.metrics_of("a").live_prefill_tok_s == pytest.approx(250.0)


def test_live_prefill_rate_during_reading():
    """The gateway's prompt-read estimate covers the reading phase too: while
    prefilling, prompt_read climbs and the delta over the poll span is the
    true instantaneous prefill rate. It exists so the dashboard can show a
    clearly labelled gateway estimate when the worker reports no native
    prefill measurement (owner directive, 20 December)."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="reading", prompt_read=100), t0)
    assert c.metrics_of("a").live_prefill_tok_s is None   # first sample: no delta
    c.apply("a", live(state="reading", prompt_read=600), t0 + 2.0)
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
    assert set(row) == {"name", "server", "health", "decode_tok_s",
                        "prefill_tok_s", "first_token_latency_s", "updated"}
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
        registry = Registry(cfg, session, id_secret=ID_SECRET)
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
        registry = Registry(cfg, session, id_secret=ID_SECRET)
        await registry.probe_all()               # UNAUTHORIZED at discovery
        metrics = MetricsCollector(cfg, registry, session)
        await metrics.poll_once()
        assert metrics.metrics_of("alpha") is None
        await metrics.stop()
        await registry.stop()
    finally:
        await session.close()
        await runner.cleanup()