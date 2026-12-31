"""Metrics collector tests: state labels, rate windows, resets, redaction.

``apply()`` is a pure function of (payload, now), so these run without sockets.
Two integration tests exercise the polling path (with and without backend
auth) against a mock server.
"""
import json

import pytest

from gateway.config import validate_config
from gateway.metrics import MetricsCollector, _normalize_request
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


def test_request_caller_projection_keeps_logical_label_and_drops_transport_data():
    row = _normalize_request({
        "id": "request-secret",
        "caller": {
            "client": "OpenCode",
            "thread": "#5c4284",
            "dialect": "chat",
            "shape": "stream",
            "ip": "100.78.86.28",
            "ua": "opencode/desktop-secret",
        },
    })
    assert row["caller"] == {
        "client": "OpenCode",
        "thread": "#5c4284",
        "dialect": "chat",
        "shape": "stream",
    }
    assert "100.78.86.28" not in json.dumps(row)
    assert "opencode/desktop-secret" not in json.dumps(row)


def test_request_caller_projection_rejects_hostile_labels():
    """DESIGN.md UI security acceptance: hostile caller labels — markup,
    address-shaped values, overlong strings, control characters — never
    survive the projection, and a partially valid caller keeps only its
    valid fields."""
    hostile = [
        {"client": "<script>alert(1)</script>"},   # markup
        {"client": "100.78.86.28"},                # address-shaped label
        {"client": "x" * 65},                      # over the 64-char cap
        {"client": "evil\nX"},                     # control character
        {"thread": "#has space"},                  # not an opaque token
        {"dialect": "chat<script>"},
        {"shape": "../../etc/passwd"},
    ]
    for caller in hostile:
        row = _normalize_request({"id": "r1", "caller": caller})
        assert row["caller"] is None, caller
        assert "<script>" not in json.dumps(row)
    # A valid client beside an invalid thread keeps only the valid field.
    row = _normalize_request({"id": "r2", "caller": {
        "client": "OpenCode", "thread": "#has space"}})
    assert row["caller"] == {"client": "OpenCode"}
    assert "has space" not in json.dumps(row)


# --- state labels -----------------------------------------------------------

@pytest.mark.parametrize("change", ["request_id", "model", "version", "since"])
def test_new_identity_resets_rates_even_with_larger_counters(change):
    c = make_collector()
    for i in range(3):
        payload = live(state="generating", generated=10*i, prompt_read=5*i)
        group = {"request_id": "live", "since": "totals"}.get(change, "engine")
        payload.setdefault(group, {})[change] = (i // 2 + 1 if group == "totals"
                                                 else str(i // 2))
        c.apply("a", payload, 1000+i)
        m = c.metrics_of("a")
        assert m.live_decode_tok_s == (10 if i == 1 else None)
        assert m.live_prefill_tok_s == (5 if i == 1 else None)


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
    """A counter reset re-baselines at the reset sample AND discards the
    previous window (R4): the next delta is matched to the interval since
    that reset — never across the boundary, and the finished generation's
    tokens never bleed into the new one."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=30), t0 + 1)
    c.apply("a", live(state="generating", generated=60), t0 + 2)
    c.apply("a", live(state="generating", generated=5), t0 + 3)    # new request
    m = c.metrics_of("a")
    assert all(delta >= 0 for _, delta in m._window)
    assert m._last_generated == 5
    # R4: the reset discards the earlier window — it holds no stale deltas
    # from the finished generation. The reset sample re-baselines at t0+3.
    assert not m._window
    # The next delta (10 tokens) is matched to [t0+3, t0+4] only for the new
    # request — a fresh rate, never the old one's bleed-through.
    c.apply("a", live(state="generating", generated=15), t0 + 4)
    assert m.live_decode_tok_s == pytest.approx(10.0)


# --- R4 (P1): the generation boundary clears the window and resets ----------

def test_rolling_rate_clears_on_generation_boundary():
    """R4 (P1, 23 December 2026): reviewer reproduction — applying generated
    0,100,200,0,10,20 at 1 s intervals (no idle between) reported stale
    66.67, 52.5, 44 after the reset because the finished generation's window
    bled into the new one. The generation boundary clears the old window and
    resets the baseline: the rate is None at the boundary, then rebuilds
    cleanly from the new generation's deltas — None,100,100,None,10,10."""
    c = make_collector()
    t0 = 1000.0
    rates = []
    for i, gen in enumerate([0, 100, 200, 0, 10, 20]):
        c.apply("a", live(state="generating", generated=gen), t0 + i)
        rates.append(c.metrics_of("a").live_decode_tok_s)
    assert rates[0] is None                        # first sample: no delta yet
    assert rates[1] == pytest.approx(100.0)        # 100 tokens over 1 s
    assert rates[2] == pytest.approx(100.0)        # 200 tokens over 2 s
    assert rates[3] is None                        # reset: old window dropped
    assert rates[4] == pytest.approx(10.0)         # 10 tokens over 1 s
    assert rates[5] == pytest.approx(10.0)         # 20 tokens over 2 s


def test_generation_boundary_smaller_nonzero_reset():
    """R4: a reset to a smaller NON-ZERO value is still a generation boundary
    — the old window is discarded and the baseline resets to the new value;
    the new generation rebuilds cleanly."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=100), t0)
    c.apply("a", live(state="generating", generated=200), t0 + 1)
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(100.0)
    # A new generation starting at 5 (smaller, non-zero): a boundary.
    c.apply("a", live(state="generating", generated=5), t0 + 2)
    m = c.metrics_of("a")
    assert not m._window                         # old window discarded
    assert m._last_generated == 5
    assert m.live_decode_tok_s is None             # no delta yet at boundary
    # The new generation rebuilds cleanly.
    c.apply("a", live(state="generating", generated=25), t0 + 3)
    assert m.live_decode_tok_s == pytest.approx(20.0)   # 20 tokens over 1 s


def test_generation_boundary_stall_then_resume():
    """R4: a stalled generation (frozen counter) invents no delta; a reset
    after the stall drops the window and the new rate rebuilds from the new
    generation only."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=50), t0)
    c.apply("a", live(state="generating", generated=100), t0 + 1)
    # Stall: the counter is frozen for two polls.
    c.apply("a", live(state="generating", generated=100), t0 + 2)
    c.apply("a", live(state="generating", generated=100), t0 + 3)
    # A frozen counter adds no new delta; the real one is still in the window.
    assert c.metrics_of("a")._window[-1][1] == 50
    # A new generation after the stall: boundary, window dropped.
    c.apply("a", live(state="generating", generated=10), t0 + 4)
    assert not c.metrics_of("a")._window
    c.apply("a", live(state="generating", generated=30), t0 + 5)
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(20.0)


def test_generation_boundary_missing_counter():
    """R4: a missing (None) generated counter yields no rate and re-baselines
    on return — the delta is never invented across the gap, and no stale
    window survives the missing reading."""
    c = make_collector()
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=50), t0)
    c.apply("a", live(state="generating", generated=100), t0 + 1)
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(50.0)
    # Missing counter: no rate, and the window does not survive the gap.
    c.apply("a", live(state="generating", generated=None), t0 + 2)
    m = c.metrics_of("a")
    assert m.live_decode_tok_s is None
    assert not m._window
    # The counter returns: re-baseline at the new value, no delta invented.
    c.apply("a", live(state="generating", generated=120), t0 + 3)
    assert m.live_decode_tok_s is None             # re-baselined, no delta yet
    assert m._last_generated == 120
    c.apply("a", live(state="generating", generated=140), t0 + 4)
    assert m.live_decode_tok_s == pytest.approx(20.0)   # 20 tokens over 1 s


def test_generation_boundary_irregular_intervals():
    """R4: irregular poll intervals across a generation boundary — the old
    window is discarded at the boundary and the new rate uses only the new
    generation's deltas on their real spans."""
    c = make_collector(metrics_interval_seconds=2.0)
    t0 = 1000.0
    c.apply("a", live(state="generating", generated=0), t0)
    c.apply("a", live(state="generating", generated=80), t0 + 2.0)    # 40 t/s
    c.apply("a", live(state="generating", generated=200), t0 + 4.0)   # 60 t/s
    # 80 + 120 = 200 tokens over 4.0 s.
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(50.0)
    # Generation boundary at an irregular gap: window dropped, re-baseline.
    c.apply("a", live(state="generating", generated=20), t0 + 6.0)
    assert not c.metrics_of("a")._window
    # The new generation on an irregular gap: 40 tokens over 3.0 s.
    c.apply("a", live(state="generating", generated=60), t0 + 9.0)
    assert c.metrics_of("a").live_decode_tok_s == pytest.approx(40.0 / 3.0)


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


# --- R2 (P0): strict validation of the public telemetry -----------------------

def test_public_live_allowlists_fields_and_types():
    """R2 (P0, 23 December 2026): the public ``live`` block carries ONLY the
    approved fields with declared types. Invalid or unexpected values are
    omitted, never passed through raw; a valid zero or false is preserved."""
    from gateway.metrics import public_live
    out = public_live({
        # Valid approved values — preserved exactly.
        "state": "idle", "phase": "idle", "queued": 0,
        "prompt_tokens": 12, "generated": 0, "max_tokens": 4096,
        "reused": 0, "tok_s": 12.5, "tok_s_mean": 12.5,
        "prefill_tok_s_mean": 30.0, "tok_s_window_s": 2.0,
        # Invalid approved values — omitted.
        "prompt_read": "12",               # string, not int
        "prompt_total": True,              # bool, not int
        "elapsed_s": float("inf"),         # non-finite
        # Unexpected values — never pass through.
        "unexpected": {"nested": {"deep": "leak"}},
        "note": "prompt text must not leak",
        "_private": "underscore keys are not approved",
    })
    assert out == {
        "state": "idle", "phase": "idle", "queued": 0,
        "prompt_tokens": 12, "generated": 0, "max_tokens": 4096,
        "reused": 0, "tok_s": 12.5, "tok_s_mean": 12.5,
        "prefill_tok_s_mean": 30.0, "tok_s_window_s": 2.0,
    }


def test_hardware_groups_strictly_typed_at_ingest():
    """R2 reviewer reproduction (unit level): the worker reports an extra
    field inside ``hardware.gpu_pcie_bottleneck`` plus wrong-typed and
    non-finite readings. Only the five approved integer fields of the
    bottleneck object pass; unknown keys and wrong-typed values are dropped;
    NaN/inf become explicit unavailable readings; zero is preserved."""
    c = make_collector()
    payload = live(state="idle")
    payload["hardware"] = {
        "gpu_util": float("nan"),           # non-finite -> unavailable
        "gpu_temp": 41.0,                   # valid preserved
        "gpu_mem_used": 0,                  # zero preserved
        "gpu_pcie_bottleneck": {
            "card": 0, "gen": 4, "width": 16,     # approved ints pass
            "gen_max": "4",                      # wrong type dropped
            "width_max": True,                   # bool dropped
            "extra": {"nested": "leak"},         # unknown key dropped
        },
        "cpu": "8.0",                        # string -> None
    }
    payload["totals"] = {"requests": 3, "prompt_tokens": "36",
                         "output_tokens": 120.0}
    c.apply("a", payload, 1000.0)
    m = c.metrics_of("a")
    hw = m.hardware
    assert hw["gpu_util"] is None
    assert hw["gpu_temp"] == 41.0
    assert hw["gpu_mem_used"] == 0
    assert hw["gpu_pcie_bottleneck"] == {"card": 0, "gen": 4, "width": 16}
    assert hw["cpu"] is None
    assert m.totals["requests"] == 3
    assert m.totals["prompt_tokens"] is None       # string -> None
    assert m.totals["output_tokens"] is None       # float, not int -> None
    # A non-dict bottleneck is unavailable, never raw.
    payload["hardware"]["gpu_pcie_bottleneck"] = "bottleneck-text"
    c.apply("a", payload, 1001.0)
    assert c.metrics_of("a").hardware["gpu_pcie_bottleneck"] is None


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


# --- Memory hardening caps (security review, 24 December 2026) --------------
# Every worker-controlled quantity is hard-capped at ingest, so a hostile or
# broken worker can never grow the retained buffers, the views or the
# responses beyond these bounds. The defaults (900 s history at a 1 s
# interval, the last-12 request rows) are unchanged; the caps only bite past
# them.

def test_worker_strings_are_truncated_at_ingest():
    """A worker answering with enormous strings is truncated at ingest: the
    engine identity, the live phase and every served view carry at most
    TEXT_MAX characters."""
    from gateway.metrics import TEXT_MAX
    c = make_collector()
    c.apply("a", {"engine": {"version": "v" * 5000, "model": "m" * 5000,
                             "kv": "k" * 5000},
                  "live": {"state": "idle", "generated": 0,
                           "phase": "p" * 5000},
                  "requests": []}, 1000.0)
    m = c.metrics_of("a")
    assert m.engine["version"] == "v" * TEXT_MAX
    assert m.engine["model"] == "m" * TEXT_MAX
    assert m.engine["kv"] == "k" * TEXT_MAX
    assert m.live["phase"] == "p" * TEXT_MAX
    assert m.engine_version == "v" * TEXT_MAX
    assert c.admin_view()[0]["engine_version"] == "v" * TEXT_MAX


def test_request_rows_are_capped_at_ingest_and_view():
    """An absurd request list is cut at the inbound cap before normalization;
    the default sample serves the last rows and the expanded (requests-all)
    sample never serves more than the retained cap."""
    from gateway.metrics import (DEFAULT_REQUEST_ROWS, MAX_INBOUND_REQUEST_ROWS,
                                 REQUESTS_CAP)
    records = [{"id": f"r{i}", "time": 2000.0 - i, "finish": "stop",
                "prompt_read": 10, "reused": 0, "output_tokens": 5,
                "prompt_ms": 100.0, "decode_ms": 50.0,
                "first_engine_token_s": 0.1}
               for i in range(MAX_INBOUND_REQUEST_ROWS + 500)]
    c = make_collector()
    c.apply("a", {"engine": {"version": "v"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": records}, 1000.0)
    assert len(c.metrics_of("a").requests) == DEFAULT_REQUEST_ROWS
    c.set_requests_all(True)
    c.apply("a", {"engine": {"version": "v"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": records}, 1001.0)
    assert len(c.metrics_of("a").requests) == REQUESTS_CAP


def test_request_id_set_and_row_ids_are_bounded():
    """The duplicate-detection id set never grows past its cap (cleared
    wholesale) and every served row carries a bounded id."""
    from gateway.metrics import REQUEST_IDS_CAP, REQUEST_ID_MAX
    c = make_collector()
    for i in range(REQUEST_IDS_CAP + 5):
        record = {"id": "x" * 300 + str(i), "time": 900.0 + i,
                  "finish": "stop", "prompt_read": 10, "reused": 0,
                  "output_tokens": 5, "prompt_ms": 100.0, "decode_ms": 50.0}
        c.apply("a", {"engine": {"version": "v"},
                      "live": {"state": "idle", "generated": 0},
                      "requests": [record]}, 1000.0 + i)
    m = c.metrics_of("a")
    assert len(m._request_ids) <= REQUEST_IDS_CAP
    for row in m.requests:
        assert len(row["id"]) <= REQUEST_ID_MAX


def test_last_request_timing_id_and_finish_are_capped():
    """The retained last-request timing carries the SAME bounded id/finish
    strings as every other ingest path — ``REQUEST_ID_MAX`` on the id and
    ``TEXT_MAX`` on the finish reason — so a worker cannot retain or serve an
    oversized pair through ``last_request`` while the request rows are capped
    (security review follow-up, 25 December 2026)."""
    from gateway.metrics import REQUEST_ID_MAX, TEXT_MAX
    c = make_collector()
    c.apply("a", {"engine": {"version": "v"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": [{"id": "x" * 5000, "time": 1000.0,
                                "finish": "stop" * 2000,
                                "prompt_read": 10, "reused": 0,
                                "output_tokens": 5, "prompt_ms": 100.0,
                                "decode_ms": 50.0}]}, 1000.0)
    m = c.metrics_of("a")
    assert m.last_request is not None
    assert len(m.last_request.id) <= REQUEST_ID_MAX
    assert m.last_request.finish is not None
    assert len(m.last_request.finish) <= TEXT_MAX
    # The admin view exposes the same bounded pair.
    row = c.admin_view()[0]
    assert len(row["last_request"]["id"]) <= REQUEST_ID_MAX
    assert row["last_request"]["finish"] is not None
    assert len(row["last_request"]["finish"]) <= TEXT_MAX


def test_public_request_row_drops_id_and_allowlists_finish():
    """The public last-request row carries no identifier and only allowlisted
    finish reasons; the bounded id/finish from ``_request_timing`` are
    anonymized for anonymous viewers."""
    from gateway.metrics import RequestTiming, _public_request_row

    def timing(finish):
        return RequestTiming(id="x" * 200, time=1000.0, finish=finish,
                             prompt_read=10, reused=0, output_tokens=5,
                             prompt_ms=100.0, decode_ms=50.0,
                             first_token_s=0.1, prefill_tok_s=100.0,
                             decode_tok_s=100.0, drafts_offered=1,
                             drafts_accepted=1)

    row = _public_request_row(timing("stop"))
    assert row is not None
    assert "id" not in row                       # identifier never public
    assert row["finish"] == "stop"               # allowlisted finish kept
    assert _public_request_row(timing("leak"))["finish"] is None   # dropped
    assert _public_request_row(None) is None


def test_public_overview_is_version_cached():
    """The full public snapshot is built once per change and shared read-only;
    a new sample, the requests-all toggle or a config swap invalidates it
    exactly — no per-request rebuild (security review follow-up)."""
    c = make_collector()
    c.apply("a", live(), 1000.0)
    p1 = c.public_overview()
    p2 = c.public_overview()
    assert p1 is p2                              # same cached object
    c.apply("a", live(state="generating", generated=5), 1001.0)
    p3 = c.public_overview()
    assert p3 is not p1                          # new sample invalidates
    c.set_requests_all(True)
    p4 = c.public_overview()
    assert p4 is not p3                          # toggle invalidates
    c.apply_config(validate_config(
        {"api_key": "k",
         "servers": [{"name": "a", "origin": "http://127.0.0.1:9"}]}, env={}))
    p5 = c.public_overview()
    assert p5 is not p4                          # config swap invalidates


def test_public_overview_invalidates_on_registry_republish():
    """A registry republished with a NEW timestamp but the SAME generation (an
    admission-state transition without a config change) invalidates the cached
    public snapshot — the generation alone does not move on a state transition,
    so the published timestamp is part of the cache identity."""
    from gateway.registry import RegistrySnapshot, ServerInfo, ServerState
    cfg = validate_config({"api_key": "k",
                           "servers": [{"name": "a",
                                        "origin": "http://127.0.0.1:9"}]},
                          env={})
    registry = Registry(cfg, None, id_secret=ID_SECRET)
    info = ServerInfo(name="a", origin="http://127.0.0.1:9",
                      state=ServerState.READY, routes=(), monitoring="ok")
    registry._publish(RegistrySnapshot(published_at=100.0, servers=(info,),
                                       routes={}), cfg, registry.generation())
    c = MetricsCollector(cfg, registry)
    p1 = c.public_overview()
    p2 = c.public_overview()
    assert p1 is p2                              # cached: same gen + published_at
    assert p1[0]["health"] == "ready"
    assert p1[0]["server"]                       # opaque label present
    # Republish with a new timestamp, SAME generation: a state transition.
    registry._publish(RegistrySnapshot(published_at=200.0, servers=(info,),
                                       routes={}), cfg, registry.generation())
    p3 = c.public_overview()
    assert p3 is not p1                          # published_at moved: rebuilt


def test_history_ring_is_hard_capped():
    """Even an absurd history window cannot retain more than the hard cap."""
    from gateway.metrics import HISTORY_SAMPLES_CAP
    c = make_collector(metrics_interval_seconds=1.0, history_seconds=1e6)
    for i in range(HISTORY_SAMPLES_CAP + 50):
        c.apply("a", live(), 1000.0 + i)
    assert len(c.metrics_of("a").history) == HISTORY_SAMPLES_CAP


def test_series_values_are_capped_newest_last():
    """A trend series larger than the cap keeps its newest values only."""
    from gateway.metrics import SERIES_CAP
    c = make_collector()
    c.apply("a", {"engine": {"version": "v"},
                  "live": {"state": "idle", "generated": 0},
                  "requests": [],
                  "history": {"gpu_util": list(range(SERIES_CAP + 200)),
                              "tok_s": [float(i) for i in range(SERIES_CAP + 200)]}},
            1000.0)
    m = c.metrics_of("a")
    assert len(m.series["gpu_util"]) == SERIES_CAP
    assert m.series["gpu_util"][-1] == SERIES_CAP + 199   # newest kept
    assert len(m.series["tok_s"]) == SERIES_CAP


async def test_oversized_metrics_response_is_skipped():
    """The /metrics read is bounded BEFORE parsing: an absurd response is
    skipped whole (never buffered), an at-or-under-bound one is read."""
    from gateway.metrics import MAX_METRICS_RESPONSE_BYTES, _read_capped

    class FakeStream:
        def __init__(self, data):
            self._data = data

        async def read(self, n):
            chunk, self._data = self._data[:n], self._data[n:]
            return chunk

    over = await _read_capped(
        FakeStream(b"x" * (MAX_METRICS_RESPONSE_BYTES + 1)),
        MAX_METRICS_RESPONSE_BYTES)
    assert over is None
    exact = await _read_capped(
        FakeStream(b"y" * MAX_METRICS_RESPONSE_BYTES),
        MAX_METRICS_RESPONSE_BYTES)
    assert exact == b"y" * MAX_METRICS_RESPONSE_BYTES


def test_views_are_version_cached_and_invalidated():
    """The admin and public views are rebuilt once per sample/config change
    and shared read-only between callers; a new sample or the requests-all
    toggle invalidates the cache exactly."""
    c = make_collector()
    c.apply("a", live(), 1000.0)
    v1 = c.admin_view()
    assert c.admin_view() is v1                  # same cached object
    p1 = c.public_view()
    assert c.public_view() is p1
    c.apply("a", live(generated=1), 1001.0)
    v2 = c.admin_view()
    p2 = c.public_view()
    assert v2 is not v1                          # new sample invalidates
    assert p2 is not p1
    c.set_requests_all(True)
    v3 = c.admin_view()
    assert v3 is not v2                          # the toggle invalidates too
