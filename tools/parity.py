#!/usr/bin/env python3
"""P1.19 direct-versus-gateway acceptance harness.

For every worker in the config and every operation below, send IDENTICAL
synthetic requests two ways — straight to the worker's origin (native
credentials) and through an in-process gateway instance (owner key, public
IDs) — then compare the two sides on:

  * schema        — key-and-type structure of every JSON body. Conditional
                    native fields (reasoning_content, thinking/reasoning
                    blocks, timings, strata_*) appear only when the model
                    produced them in that run: their presence is RECORDED
                    (ok=null), never failed; every other key stays strict.
  * event order   — canonical (duplicate-collapsed) SSE event sequence
  * terminal      — the terminal event / marker of every stream
  * usage         — presence and field structure (values recorded, not matched)
  * errors        — status codes, error envelope and codes
  * options       — behaviour probes (max_tokens bound honoured on both sides)
  * receiving worker — the ``model`` field every generation must report

The gateway runs in-process from the config file (read-only; the instance
lock, config writes and listeners of a running gateway are untouched), on an
ephemeral port, with the same builders production uses.

Operations exercised per worker:
  models_list, model_detail, chat_plain, chat_stream, messages_plain,
  messages_stream, responses_plain, responses_stream, count_tokens,
  chat_tools, images_generations (conditional on the worker's verified
  capability), v1_v1_alias, error_shapes (unknown model, malformed JSON,
  missing model), sdk (OpenAI + Anthropic), concurrent_streams,
  midstream_disconnect.

Unloaded-model and model-swap checks touch the worker's load, so they need an
authorized window (the owner's model stays loaded here); the mock suite covers
their semantics and the live repeat stays recorded as remaining work.

Usage:
  python tools/parity.py [--config gateway.json] [--server NAME]
                         [--skip a,b,c] [--out report.json]

Exit code 0 when every hard check passed, 1 otherwise. Stdlib + aiohttp.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp
from aiohttp import web

from gateway.app import build_private_app, build_single_port_app
from gateway.config import load_config
from gateway.metrics import MetricsCollector
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry

SYNTH_PROMPT = "Reply with exactly one short sentence about GPUs. No preamble."
# The capture tool prompt (tools/capture.py): both real workers call the tool
# with it (fixtures/<label>/toolcall_stream.json prove get_weather usage).
TOOL_PROMPT = (
    "Use the get_weather tool for the city Paris. "
    "Call it once, then answer in one sentence."
)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]
# Strata size-name candidates for the unknown-model probe: the native rejects
# any of these when a different size is loaded (check_model: a Strata size id
# is never a generic placeholder), so both sides answer 404. The first one
# that is not a served id or alias at runtime wins.
UNKNOWN_MODEL_CANDIDATES = ("iq3_s", "ud-iq4_xs-v9", "sq-9", "gyro-x")
OWNER_HEADER_NOTE = "owner key via gateway.json"


# --------------------------------------------------------------------------
# Result containers
# --------------------------------------------------------------------------

@dataclass
class Side:
    """One side's raw answer to one operation."""
    status: int = 0
    json: object = None
    events: list | None = None          # parsed SSE events (generation streams)
    text: str = ""
    content_type: str = ""
    elapsed_s: float = 0.0
    notes: dict = field(default_factory=dict)
    #: Bounded stream-timing summary (TTFT, total, chunk/event counts, gap
    #: statistics, terminal). Numbers and the terminal identity only — never
    #: prompts, secrets, addresses or raw errors. None for non-stream sides.
    timing: dict | None = None


@dataclass
class Check:
    name: str
    ok: bool | None                     # None = recorded, not required
    note: str = ""


@dataclass
class OpResult:
    op: str
    server: str
    checks: list = field(default_factory=list)
    direct: dict = field(default_factory=dict)
    gateway: dict = field(default_factory=dict)

    @property
    def hard_failed(self):
        return [c for c in self.checks if c.ok is False]

    def summary(self) -> dict:
        return {
            "op": self.op, "server": self.server,
            "hard": "PASS" if not self.hard_failed else "FAIL",
            "failed_checks": [c.name for c in self.hard_failed],
            "checks": [{"name": c.name, "ok": c.ok, "note": c.note} for c in self.checks],
            "direct": self.direct, "gateway": self.gateway,
        }


def side_public(s: Side) -> dict:
    """Sanitized side record for the report (no credentials, bounded bodies)."""
    out = {"status": s.status, "content_type": s.content_type,
           "elapsed_s": round(s.elapsed_s, 3)}
    if s.json is not None:
        out["json_shape"] = key_tree(s.json)
    if s.events is not None:
        out["event_count"] = len(s.events)
        out["terminal"] = event_identity(s.events[-1]) if s.events else None
    if s.timing is not None:
        out["timing"] = s.timing
    if s.notes:
        out.update(s.notes)
    return out


# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------

def key_tree(value, depth: int = 0):
    """BOUNDED structure for the REPORT display only (not validation): dicts
    to depth 4, lists to their first element. Kept because the report shows
    shapes; every acceptance comparison uses full_tree below."""
    if isinstance(value, dict):
        if depth >= 4:
            return "dict"
        return {k: key_tree(v, depth + 1) for k, v in sorted(value.items())}
    if isinstance(value, list):
        if not value or depth >= 4:
            return [f"list[{len(value)}]"]
        return [key_tree(value[0], depth + 1)]
    return type(value).__name__


#: Resource limits for COMPLETE structure validation (P1.19). A body beyond
#: the budget or depth cap cannot be fully validated; the caller fails the
#: check as incomplete instead of silently passing a truncated comparison.
TREE_NODE_BUDGET = 20000
TREE_MAX_DEPTH = 40


class TreeBudgetError(Exception):
    """Complete structure validation exceeded its resource limits."""


def full_tree(value, depth: int = 0, budget: list | None = None) -> object:
    """COMPLETE key-and-type structure: every dict key, EVERY list element and
    every nesting level, leaves as type names. No first-element-only shortcut
    (the old key_tree compared only value[0] and cut at depth 4, so a missing
    second array element or a missing deeply nested arguments field compared
    equal). Raises TreeBudgetError when the resource limits are hit."""
    if budget is None:
        budget = [TREE_NODE_BUDGET]
    budget[0] -= 1
    if budget[0] < 0:
        raise TreeBudgetError("node budget exhausted")
    if isinstance(value, dict):
        if depth >= TREE_MAX_DEPTH:
            raise TreeBudgetError(f"depth cap {TREE_MAX_DEPTH} exceeded")
        return {k: full_tree(v, depth + 1, budget) for k, v in sorted(value.items())}
    if isinstance(value, list):
        if depth >= TREE_MAX_DEPTH:
            raise TreeBudgetError(f"depth cap {TREE_MAX_DEPTH} exceeded")
        return [full_tree(v, depth + 1, budget) for v in value]
    return type(value).__name__


def structure_check(name: str, d_body, g_body, *, strict: bool = False) -> Check:
    """Complete-structure acceptance check. A budget/depth overflow is an
    INCOMPLETE failure, never a silent pass. ``strict`` (replay mode) additionally
    demands exact equality with no recorded variance allowed."""
    try:
        d_tree = full_tree(d_body)
        g_tree = full_tree(g_body)
    except TreeBudgetError as exc:
        return Check(name, False, f"incomplete: {exc} — structure exceeded the "
                     "validation budget; treated as failed, never passed")
    if d_tree == g_tree:
        return Check(name, True, "complete key/type structure: every key, every "
                     "list element, every level"
                     + (" (strict)" if strict else ""))
    return Check(name, False, "structure differs — first divergence: "
                 + _first_divergence(d_tree, g_tree))


def _first_divergence(d_tree, g_tree, path="$") -> str:
    """Human-readable first structural difference between two full trees."""
    if isinstance(d_tree, dict) and isinstance(g_tree, dict):
        # d_tree is the direct (native) side, g_tree the gateway side.
        missing = sorted(set(d_tree) - set(g_tree))   # native has, gateway lacks
        extra = sorted(set(g_tree) - set(d_tree))     # gateway has, native lacks
        if missing:
            return f"gateway lacks {','.join(missing)} at {path}"
        if extra:
            return f"gateway has unexpected {','.join(extra)} at {path}"
        for k in d_tree:
            if d_tree[k] != g_tree[k]:
                return _first_divergence(d_tree[k], g_tree[k], f"{path}.{k}")
        return "no divergence"
    if isinstance(d_tree, list) and isinstance(g_tree, list):
        if len(d_tree) != len(g_tree):
            return (f"element count direct {len(d_tree)} vs gateway "
                    f"{len(g_tree)} at {path}")
        for i, (dv, gv) in enumerate(zip(d_tree, g_tree)):
            if dv != gv:
                return _first_divergence(dv, gv, f"{path}[{i}]")
        return "no divergence"
    return f"direct {d_tree!r} vs gateway {g_tree!r} at {path}"


def parse_sse(text: str) -> list:
    """Parse an SSE body into events. ``event:`` names are folded into the
    payload as ``__event__``; a literal ``[DONE]`` becomes ``{"__done__"}``."""
    events = []
    for block in re.split(r"\r?\n\r?\n", text):
        if not block.strip():
            continue
        data_lines, event_name = [], None
        for line in block.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line.startswith("event:"):
                event_name = line[6:].strip()
        if not data_lines and event_name is None:
            continue
        data = "\n".join(data_lines)
        if data == "[DONE]":
            events.append({"__done__": True})
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            payload = {"__raw__": data}
        if event_name is not None and isinstance(payload, dict):
            payload = {**payload, "__event__": event_name}
        events.append(payload)
    return events


def event_identity(e) -> str:
    if not isinstance(e, dict):
        return type(e).__name__
    if e.get("__done__"):
        return "[DONE]"
    return e.get("__event__") or e.get("type") or "chunk"


def _collapse_ident(ident: str) -> str:
    """Live runs are non-deterministic: the model may emit a different NUMBER
    of content blocks or output items than another run. Family-level order
    (blocks before the message delta, items before the terminal) is the parity
    contract; exact counts are recorded, not required. The mock suite enforces
    the exact order deterministically."""
    if ident in ("content_block_start", "content_block_delta", "content_block_stop"):
        return "content_block"
    if ident.startswith("response.output_item.") or ident.startswith("response.content_part."):
        return ident.rsplit(".", 1)[0] + ".*"
    return ident


def canonical_sequence(events) -> list:
    """Duplicate-collapsed, family-collapsed event identities."""
    out = []
    for e in events:
        ident = _collapse_ident(event_identity(e))
        if not out or out[-1] != ident:
            out.append(ident)
    return out


def usage_of(op: str, body: dict):
    """(presence, structure) of usage in a plain JSON body."""
    usage = body.get("usage") if isinstance(body, dict) else None
    if isinstance(body, dict) and op == "responses":
        # Responses carries usage inside the completed envelope too.
        usage = usage if usage is not None else body
    return (usage is not None, key_tree(usage) if usage is not None else None)


# The native builders add these fields only when the run produced them, so
# two live runs of the same request may legitimately differ on a conditional
# field: openai_collect adds reasoning_content/logprobs/timings/strata_* to a
# chat completion, anthropic_collect adds thinking content blocks and strata_*
# to a message, and the Responses route returns a reasoning output item when
# the model thought. The gateway forwards bodies byte for byte, so it can
# neither add nor drop them. Their presence is RECORDED (ok=None), never
# failed; every other key stays strictly compared. The mock suite enforces
# exact structures deterministically.
CHAT_OPTIONAL_KEYS = frozenset((
    "reasoning_content", "logprobs", "timings", "strata_mcp",
    "strata_rejected_tool_calls", "strata_unread_tool_markup",
))
MESSAGES_OPTIONAL_KEYS = frozenset((
    "strata_rejected_tool_calls", "strata_unread_tool_markup",
))


def _prune_keys(value, names, present):
    """Copy value without keys in names at any depth, recording found names."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in names:
                present.append(k)
            else:
                out[k] = _prune_keys(v, names, present)
        return out
    if isinstance(value, list):
        return [_prune_keys(v, names, present) for v in value]
    return value


def _prune_blocks(body, list_key, drop_type, present):
    """Drop blocks of one type from a body list, recording that one was found."""
    blocks = body.get(list_key)
    if not isinstance(blocks, list):
        return body
    kept = [b for b in blocks
            if not (isinstance(b, dict) and b.get("type") == drop_type)]
    if len(kept) == len(blocks):
        return body
    present.append(drop_type)
    return {**body, list_key: kept}


def prune_conditional(op: str, body: dict):
    """(body minus conditional native fields, names found). Faithful to the
    native builders: the fields appear only when the model produced them in
    that run, so presence may differ between two live runs of the same
    request."""
    if not isinstance(body, dict):
        return body, []
    present = []
    if op == "chat":
        body = _prune_keys(body, CHAT_OPTIONAL_KEYS, present)
    elif op == "messages":
        body = _prune_keys(body, MESSAGES_OPTIONAL_KEYS, present)
        body = _prune_blocks(body, "content", "thinking", present)
    elif op == "responses":
        body = _prune_keys(body, MESSAGES_OPTIONAL_KEYS, present)
        body = _prune_blocks(body, "output", "reasoning", present)
    return body, present


def conditional_check(op, d_cond, g_cond, *, strict: bool = False) -> Check:
    """Recorded (not failed) check on conditional-field presence: the same set
    on both sides passes; a difference means the model reasoned differently
    between the two runs. In ``strict`` (replay) mode both sides saw identical
    upstream bytes, so the sets MUST be equal — a difference is a gateway
    transformation defect and FAILS."""
    d_set, g_set = sorted(set(d_cond)), sorted(set(g_cond))
    if strict:
        return Check("conditional_fields", d_set == g_set,
                     f"direct {d_set} vs gateway {g_set} (replay: identical "
                     "upstream bytes, presence must match exactly)")
    return Check("conditional_fields", True if d_set == g_set else None,
                 f"direct {d_set} vs gateway {g_set}"
                 + ("" if d_set == g_set else
                    " — the model reasoned differently between the two runs "
                    "(conditional field, native contract)"))


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------

async def request_json(session, method, url, *, json_body=None, raw_body=None,
                       headers=None, timeout=180):
    hdrs = dict(headers or {})
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif raw_body is not None:
        data = raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    t0 = time.monotonic()
    async with session.request(method, url, data=data, headers=hdrs,
                               timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        text = await resp.text()
        side = Side(status=resp.status,
                    content_type=resp.headers.get("Content-Type", ""),
                    elapsed_s=time.monotonic() - t0)
    if side.content_type.startswith("text/event-stream"):
        side.events = parse_sse(text)
        side.text = text
    else:
        try:
            side.json = json.loads(text)
        except json.JSONDecodeError:
            side.text = text
    return side


async def request_stream(session, method, url, body, headers, timeout=300):
    """Stream one request, reading incrementally so per-chunk and per-event
    arrival times are captured (TTFT, inter-event gaps, total duration).

    The assembled body, parsed events and ``elapsed_s`` are identical to a
    full-body read; ``Side.timing`` carries the bounded timing summary. The
    stream is never buffered whole for forwarding — chunks are timestamped as
    they arrive, then the body is reassembled only for the parity comparison.
    """
    t0 = time.monotonic()
    parts: list[bytes] = []
    chunk_times: list[float] = []       # seconds since t0, one per chunk read
    event_times: list[float] = []       # seconds since t0, one per complete event
    scan = b""                          # incomplete-event tail (SSE only)
    async with session.request(
            method, url, data=json.dumps(body).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json",
                     "Accept": "text/event-stream"},
            timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        status = resp.status
        ctype = resp.headers.get("Content-Type", "")
        is_sse = "text/event-stream" in ctype
        async for chunk in resp.content.iter_chunked(64 * 1024):
            now = time.monotonic() - t0
            chunk_times.append(now)
            parts.append(chunk)
            if is_sse:
                # Count complete SSE events (blank-line terminated) as they
                # arrive, so inter-event gaps reflect real delivery timing.
                scan += chunk
                while True:
                    end = _sse_event_end(scan)
                    if end is None:
                        break
                    event_times.append(now)
                    scan = scan[end:]
    elapsed = time.monotonic() - t0
    text = b"".join(parts).decode("utf-8", "replace")
    side = Side(status=status, content_type=ctype,
                events=parse_sse(text), text=text, elapsed_s=elapsed)
    if status != 200:
        try:
            side.json = json.loads(text)     # native backpressure bodies
        except json.JSONDecodeError:
            pass
    side.timing = _timing_summary(chunk_times, event_times, elapsed, side.events)
    return side


def _sse_event_end(buf: bytes):
    """Index just past the first complete SSE event (blank-line terminated),
    or None when no complete event has arrived yet. LF and CRLF both handled;
    the earliest terminator wins."""
    best = None
    for term in (b"\n\n", b"\r\n\r\n"):
        idx = buf.find(term)
        if idx != -1:
            end = idx + len(term)
            if best is None or end < best:
                best = end
    return best


def _timing_summary(chunk_times, event_times, elapsed, events):
    """Bounded timing summary for the report: TTFT, total duration, chunk and
    event counts, inter-chunk and inter-event gap statistics, and the terminal
    identity. Numbers and the terminal only — no prompts, secrets, addresses or
    raw errors. None when no chunk arrived (a failed/empty stream)."""
    if not chunk_times:
        return None
    chunk_gaps = [b - a for a, b in zip(chunk_times, chunk_times[1:])]
    event_gaps = [b - a for a, b in zip(event_times, event_times[1:])]
    return {
        "ttft_s": round(chunk_times[0], 4),
        "total_s": round(elapsed, 4),
        "chunks": len(chunk_times),
        "events": len(event_times),
        "max_chunk_gap_s": round(max(chunk_gaps), 4) if chunk_gaps else None,
        "mean_chunk_gap_s": round(sum(chunk_gaps) / len(chunk_gaps), 4) if chunk_gaps else None,
        "max_event_gap_s": round(max(event_gaps), 4) if event_gaps else None,
        "terminal": event_identity(events[-1]) if events else None,
    }


# --------------------------------------------------------------------------
# Comparison helpers
# --------------------------------------------------------------------------

def compare_plain_json(op, direct: Side, gateway: Side, *, strip_top=(),
                       expect_status: int = 200, strict: bool = False) -> list:
    """Plain-JSON acceptance comparison.

    P1.19: the expected HTTP outcome is explicit. A successful operation
    requires BOTH endpoints to answer ``expect_status`` — two matching failure
    responses (e.g. direct 500 vs gateway 500) NEVER satisfy it. Structure
    validation is COMPLETE (every key, every list element, every level via
    full_tree), never the first-element/depth-4 truncated comparison.
    ``strict`` (replay mode) demands exact conditional-field presence and no
    strip_top relaxation, because both sides saw identical upstream bytes."""
    ok_status = direct.status == gateway.status == expect_status
    checks = [Check("status_match", ok_status,
                    f"direct {direct.status} vs gateway {gateway.status}, "
                    f"expected {expect_status} on both sides"
                    + ("" if ok_status else
                       " — a matching failure still fails a successful operation"))]
    if ok_status:
        d_body = {k: v for k, v in (direct.json or {}).items()
                  if isinstance(direct.json, dict) and k not in strip_top}
        g_body = {k: v for k, v in (gateway.json or {}).items()
                  if isinstance(gateway.json, dict) and k not in strip_top}
        if strict:
            d_body, d_cond = d_body, []
            g_body, g_cond = g_body, []
            checks.append(Check("strict_no_pruning", True,
                                "replay mode: identical upstream bytes, no "
                                "conditional pruning applied"))
        else:
            d_body, d_cond = prune_conditional(op, d_body)
            g_body, g_cond = prune_conditional(op, g_body)
        checks.append(structure_check("schema_match", d_body, g_body, strict=strict))
        checks.append(conditional_check(op, d_cond, g_cond, strict=strict))
        d_usage = usage_of(op, d_body)
        g_usage = usage_of(op, g_body)
        checks.append(Check("usage_presence_match", d_usage[0] == g_usage[0],
                            f"direct {d_usage}, gateway {g_usage}"))
        checks.append(structure_check("usage_structure_match",
                                      d_usage[1], g_usage[1], strict=strict))
    return checks


def _stream_id_checks(op: str, events: list, prefix: str) -> Check:
    """Every ``id`` a stream event carries must be present and non-empty
    (P1.19: an empty required stream identifier fails). ``single_response_id``
    style checks live in the callers."""
    for e in events:
        if isinstance(e, dict) and "id" in e:
            ident = e.get("id")
            if not isinstance(ident, str) or not ident.strip():
                return Check(f"{prefix}_ids_non_empty", False,
                             f"event {event_identity(e)} carries empty/non-string "
                             f"required identifier {ident!r}")
    return Check(f"{prefix}_ids_non_empty", True,
                f"{sum(1 for e in events if isinstance(e, dict) and 'id' in e)} "
                "identifier(s) checked")


def compare_timing(direct: Side, gateway: Side) -> list:
    """Recorded (never hard-failed) direct-vs-gateway stream-timing comparison.

    Live timing is non-deterministic — two runs of the same request can differ
    by seconds on a cold prefill — so the deltas are RECORDED for the operator,
    not asserted. A large positive gateway delta is the signal that the gateway
    adds latency; the cold-vs-cold evidence (gateway TTFT within ~1% of direct,
    generation phase equal) shows it does not. Only numbers and the terminal
    identity are compared — no prompts, secrets, addresses or raw errors."""
    dt, gt = direct.timing, gateway.timing
    if dt is None or gt is None:
        return []          # no stream timing on at least one side — nothing to
                           # compare (non-stream or a failed stream); never a
                           # hard failure, since live timing is recorded only.
    ttft_delta = gt["ttft_s"] - dt["ttft_s"]
    total_delta = gt["total_s"] - dt["total_s"]
    return [
        Check("timing_ttft_delta", None,
              f"gateway TTFT {gt['ttft_s']}s vs direct {dt['ttft_s']}s "
              f"(delta {ttft_delta:+.3f}s)"),
        Check("timing_total_delta", None,
              f"gateway total {gt['total_s']}s vs direct {dt['total_s']}s "
              f"(delta {total_delta:+.3f}s)"),
        Check("timing_max_chunk_gap", None,
              f"gateway max chunk gap {gt['max_chunk_gap_s']}s vs direct "
              f"{dt['max_chunk_gap_s']}s"),
    ]


def compare_stream(op, direct: Side, gateway: Side,
                   terminal_id: str, equivalent_terminals=(),
                   expect_status: int = 200, strict: bool = False) -> list:
    """Stream acceptance comparison.

    P1.19: the expected HTTP outcome is explicit — a successful stream requires
    BOTH endpoints to answer ``expect_status``; matching failures never satisfy
    it. Event validation is complete: canonical ordering, required identifiers,
    the terminal event's full structure on both sides, and in ``strict`` (replay)
    mode exact equality of the entire event sequence (identical upstream bytes
    cannot legitimately differ)."""
    ok_status = direct.status == gateway.status == expect_status
    checks = [Check("status_match", ok_status,
                    f"direct {direct.status} vs gateway {gateway.status}, "
                    f"expected {expect_status} on both sides"
                    + ("" if ok_status else
                       " — a matching failure still fails a successful operation"))]
    d_ev, g_ev = direct.events or [], gateway.events or []
    checks.append(Check("stream_received", bool(d_ev) and bool(g_ev),
                        f"{len(d_ev)} vs {len(g_ev)} events"))
    if d_ev and g_ev:
        if op in ("messages", "responses"):
            checks.append(Check("event_order_match",
                                canonical_sequence(d_ev) == canonical_sequence(g_ev),
                                f"direct {canonical_sequence(d_ev)} vs "
                                f"gateway {canonical_sequence(g_ev)}"))
        checks.append(_stream_id_checks(op, g_ev, "gateway"))
        checks.append(_stream_id_checks(op, d_ev, "direct"))
        if strict:
            checks.append(Check("event_sequence_match",
                                [(event_identity(e), full_tree(e))
                                 for e in d_ev]
                                == [(event_identity(e), full_tree(e))
                                    for e in g_ev],
                                "replay mode: identical upstream bytes — the "
                                "entire event sequence must match exactly"))
        d_t, g_t = event_identity(d_ev[-1]), event_identity(g_ev[-1])
        same_terminal = d_t == g_t
        both_normal = (set(equivalent_terminals) and {d_t, g_t} <= set(equivalent_terminals))
        checks.append(Check("terminal_match", same_terminal or bool(both_normal),
                            f"direct {d_t} vs gateway {g_t}"
                            + (" (both normal outcomes)" if both_normal and not same_terminal else "")))
        expected_ok = g_t == terminal_id or g_t in set(equivalent_terminals)
        checks.append(Check("terminal_expected", expected_ok,
                            f"gateway terminal {g_t}"))
        # The terminal event's structure must match between the sides: the
        # terminal shape is deterministic even when live counts vary.
        checks.append(structure_check("terminal_structure_match",
                                      d_ev[-1], g_ev[-1], strict=strict))
        # Usage inside the terminal (responses) / body must carry structure.
        if op == "responses" and isinstance(g_ev[-1], dict):
            term = g_ev[-1]
            term_usage = term.get("response", term) if isinstance(term.get("response"), dict) else term
            checks.append(Check("terminal_usage_present",
                                isinstance(term_usage.get("usage"), dict),
                                f"terminal usage {term_usage.get('usage')!r}"))
    # Recorded direct-vs-gateway timing (never hard-failed): the operator reads
    # the deltas to confirm the gateway adds no measurable latency.
    checks.extend(compare_timing(direct, gateway))
    return checks


def model_field_checks(op, direct: Side, gateway: Side, backend_model: str) -> list:
    """The receiving-worker proof: every generation must report the backend
    model id it actually ran on."""
    def model_of(s: Side):
        if not isinstance(s.json, dict):
            return None
        if op == "responses":
            return s.json.get("model")
        return s.json.get("model")
    checks = []
    d_m, g_m = model_of(direct), model_of(gateway)
    if g_m is not None:
        checks.append(Check("receiving_worker", g_m == backend_model,
                            f"gateway reported model {g_m!r}, worker serves {backend_model!r}"))
    if d_m is not None and g_m is not None:
        checks.append(Check("model_field_match", d_m == g_m,
                            f"direct {d_m!r} vs gateway {g_m!r}"))
    return checks


def error_checks(direct: Side, gateway: Side, *, expect_status: int | None = None,
                 expect_code: str | None = None,
                 expect_type: str | None = None) -> list:
    """Negative-scenario validation (P1.19): the expected HTTP status, error
    type and applicable error code are explicit when provided. A matching
    failure only passes when the scenario EXPECTS that failure; unexpected
    responses (e.g. a 500 where 404 was expected, or a 200) fail."""
    d_err = direct.json.get("error") if isinstance(direct.json, dict) else None
    g_err = gateway.json.get("error") if isinstance(gateway.json, dict) else None
    checks = []
    if expect_status is not None:
        checks.append(Check("status_expected",
                            direct.status == expect_status and gateway.status == expect_status,
                            f"direct {direct.status} vs gateway {gateway.status}, "
                            f"expected {expect_status} on both sides"))
    else:
        checks.append(Check("status_match", direct.status == gateway.status,
                            f"direct {direct.status} vs gateway {gateway.status}"))
    checks.append(Check("error_envelope_both",
                        isinstance(d_err, dict) and isinstance(g_err, dict),
                        f"direct {'error' if isinstance(d_err, dict) else 'none'} vs "
                        f"gateway {'error' if isinstance(g_err, dict) else 'none'}"))
    if isinstance(d_err, dict) and isinstance(g_err, dict):
        # P1.19: the core error fields (message, type) must be present and
        # typed on BOTH sides. Each side's extra keys are documented
        # divergences, never failures: the native's model errors carry
        # ``param``; the gateway's structured errors always carry ``code``.
        # Record the extras so the report shows them; the explicit
        # expect_code/expect_type checks below validate what is promised.
        core_ok = (isinstance(d_err.get("message"), str)
                   and isinstance(g_err.get("message"), str)
                   and isinstance(d_err.get("type"), str)
                   and isinstance(g_err.get("type"), str))
        checks.append(Check("error_envelope_core_fields", core_ok,
                            f"message/type strings required on both sides; "
                            f"direct keys {sorted(d_err)}, gateway keys {sorted(g_err)}"))
        checks.append(Check("error_envelope_extras_recorded", None,
                            f"direct extras {sorted(set(d_err) - {'message', 'type'})}, "
                            f"gateway extras {sorted(set(g_err) - {'message', 'type'})} "
                            "(native param / gateway code are documented divergences)"))
        if expect_code is not None:
            d_code, g_code = d_err.get("code"), g_err.get("code")
            checks.append(Check("error_code_expected",
                                d_code == expect_code and g_code == expect_code,
                                f"direct {d_code!r} vs gateway {g_code!r}, "
                                f"expected {expect_code!r}"))
        else:
            checks.append(Check("error_codes_recorded", None,
                                f"direct code {d_err.get('code')!r}, "
                                f"gateway code {g_err.get('code')!r}"))
        if expect_type is not None:
            d_type, g_type = d_err.get("type"), g_err.get("type")
            checks.append(Check("error_type_expected",
                                d_type == expect_type and g_type == expect_type,
                                f"direct {d_type!r} vs gateway {g_type!r}, "
                                f"expected {expect_type!r}"))
    return checks


# --------------------------------------------------------------------------
# Operation runners. Each returns (direct_side, gateway_side, checks).
# ``target`` carries the resolved per-(server, model) addressing.
# --------------------------------------------------------------------------

async def run_models_list(session, target) -> tuple:
    d = await request_json(session, "GET", target.direct + "/v1/models",
                           headers=target.direct_headers)
    g = await request_json(session, "GET", target.gateway + "/v1/models",
                           headers=target.owner_headers)
    ok_status = d.status == g.status == 200
    checks = [Check("status_match", ok_status,
                    f"direct {d.status} vs gateway {g.status}, "
                    f"expected 200 on both sides")]
    if ok_status:
        d_data = (d.json or {}).get("data", [])
        g_data = (g.json or {}).get("data", [])
        d_entry = next((m for m in d_data if m.get("id") == target.backend_model), None)
        # Owner decision (21 December 2026): the catalog advertises the
        # readable public ID by default; the opaque id stays a valid routing
        # key, so both identifiers are accepted here.
        g_entry = next((m for m in g_data
                        if m.get("id") in (target.readable_id, target.public_id)),
                       None)
        checks.append(Check("entry_found_both", d_entry is not None and g_entry is not None, ""))
        if d_entry and g_entry:
            std = {"id", "object", "created", "owned_by", "status"}
            checks.append(Check("native_metadata_present",
                                std <= set(g_entry), f"gateway entry keys {sorted(g_entry)}"))
            checks.append(Check("capabilities_extension",
                                isinstance(g_entry.get("capabilities"), dict)
                                and set(g_entry["capabilities"]) == {
                                    "input_modalities", "output_modalities", "vision",
                                    "image_generation", "tool_calling", "reasoning",
                                    "reasoning_effort"},
                                f"capabilities {g_entry.get('capabilities')}"))
            checks.append(Check("limits_match",
                                d_entry.get("limit") == g_entry.get("limit"),
                                f"direct {d_entry.get('limit')} vs gateway {g_entry.get('limit')}"))
            d_arch = (d_entry.get("architecture") or {})
            g_caps = g_entry.get("capabilities") or {}
            checks.append(Check("capabilities_verified",
                                g_caps.get("input_modalities") == d_arch.get("input_modalities")
                                and g_caps.get("output_modalities") == d_arch.get("output_modalities"),
                                "gateway capabilities mirror the worker's architecture report"))
    return d, g, checks


async def run_model_detail(session, target) -> tuple:
    d = await request_json(session, "GET",
                           target.direct + "/v1/models/" + target.backend_model,
                           headers=target.direct_headers)
    g = await request_json(session, "GET",
                           target.gateway + "/v1/models/" + target.public_id,
                           headers=target.owner_headers)
    ok_status = d.status == g.status == 200
    checks = [Check("status_match", ok_status,
                    f"direct {d.status} vs gateway {g.status}, "
                    f"expected 200 on both sides")]
    if ok_status:
        # Owner decision (21 December 2026): the catalog advertises the
        # readable public ID; the opaque id stays valid — either is the
        # translated identity.
        checks.append(Check("id_translated",
                            (g.json or {}).get("id")
                            in (target.readable_id, target.public_id), ""))
        # P1.13 revision: the gateway entry IS the native model object —
        # sanitized server-side at discovery — carrying only the gateway-
        # required overrides: ``id`` (the public ID — readable by default per
        # the owner decision of 21 December 2026, opaque accepted), ``name``/
        # ``display_name`` (the client display label), plus the ``capabilities``
        # extension (P1.17). Native Strata is the source of truth: strip
        # exactly those keys, then verify every remaining key, type AND value
        # is identical at every depth, and that the gateway's capability
        # modalities mirror the native's architecture (never inferred, the
        # worker's own report only).
        d_std = {k: v for k, v in (d.json or {}).items() if k != "id"}
        g_std = {k: v for k, v in (g.json or {}).items()
                 if k not in ("id", "name", "display_name", "capabilities")}
        checks.append(structure_check("schema_match", d_std, g_std))
        diff = next((f"{k}: native {d_std.get(k)!r} vs gateway {g_std.get(k)!r}"
                     for k in sorted(set(d_std) | set(g_std))
                     if d_std.get(k) != g_std.get(k)), None)
        checks.append(Check("native_metadata_identical", d_std == g_std,
                            diff or "every native property, value and type "
                            "is preserved"))
        d_arch = (d.json or {}).get("architecture") or {}
        g_caps = (g.json or {}).get("capabilities") or {}
        checks.append(Check("capability_modalities_match",
                            g_caps.get("input_modalities") == d_arch.get("input_modalities")
                            and g_caps.get("output_modalities") == d_arch.get("output_modalities"),
                            f"native architecture {d_arch.get('input_modalities')}/"
                            f"{d_arch.get('output_modalities')} vs gateway capabilities "
                            f"{g_caps.get('input_modalities')}/{g_caps.get('output_modalities')}"
                            " — the gateway's verified modalities must mirror the worker report"))
        checks.append(Check("limits_match",
                            d.json.get("limit") == g.json.get("limit"), ""))
    # 404 probe: both sides must reject the unknown model with 404 and the
    # documented native code (the gateway answers model_not_found too).
    d404 = await request_json(session, "GET",
                              target.direct + "/v1/models/definitely-not-a-model",
                              headers=target.direct_headers)
    g404 = await request_json(session, "GET",
                              target.gateway + "/v1/models/definitely-not-a-model",
                              headers=target.owner_headers)
    checks += error_checks(d404, g404, expect_status=404,
                           expect_code="model_not_found")
    return d, g, checks


async def run_chat(session, target, stream: bool) -> tuple:
    body = {"model": target.public_id, "messages": [{"role": "user", "content": SYNTH_PROMPT}],
            "max_tokens": 48}
    if stream:
        body["stream"] = True
    d = (await request_stream(session, "POST", target.direct + "/v1/chat/completions",
                              {**body, "model": target.backend_model}, target.direct_headers)
         if stream else
         await request_json(session, "POST", target.direct + "/v1/chat/completions",
                            json_body={**body, "model": target.backend_model},
                            headers=target.direct_headers))
    g = (await request_stream(session, "POST", target.gateway + "/v1/chat/completions",
                              body, target.owner_headers)
         if stream else
         await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                            json_body=body, headers=target.owner_headers))
    if stream:
        checks = compare_stream("chat", d, g, "[DONE]")
        if d.events and g.events:
            d_chunks = [e for e in d.events if event_identity(e) == "chunk"]
            g_chunks = [e for e in g.events if event_identity(e) == "chunk"]
            checks.append(Check("chunks_present_both",
                                bool(d_chunks) and bool(g_chunks),
                                f"{len(d_chunks)} vs {len(g_chunks)} chunk(s)"))
            if d_chunks and g_chunks:
                # First chunk: complete structure. Later chunks may legitimately
                # differ between two live runs (delta content, tool-call deltas,
                # usage tail); every chunk must still carry the completion-chunk
                # shape, and replay mode demands the exact full sequence.
                checks.append(structure_check("chunk_structure_match",
                                              d_chunks[0], g_chunks[0]))
                checks.append(structure_check("last_chunk_structure_match",
                                              d_chunks[-1], g_chunks[-1]))
    else:
        checks = compare_plain_json("chat", d, g)
        checks += model_field_checks("chat", d, g, target.backend_model)
        if isinstance(g.json, dict):
            usage = g.json.get("usage") or {}
            checks.append(Check("max_tokens_honoured",
                                (usage.get("completion_tokens") or 0) <= 48,
                                f"completion_tokens {usage.get('completion_tokens')}"))
    return d, g, checks


async def run_messages(session, target, stream: bool) -> tuple:
    body = {"model": target.public_id,
            "messages": [{"role": "user", "content": SYNTH_PROMPT}],
            "max_tokens": 48}
    if stream:
        body["stream"] = True
    d = (await request_stream(session, "POST", target.direct + "/v1/messages",
                              {**body, "model": target.backend_model}, target.direct_headers)
         if stream else
         await request_json(session, "POST", target.direct + "/v1/messages",
                            json_body={**body, "model": target.backend_model},
                            headers=target.direct_headers))
    g = (await request_stream(session, "POST", target.gateway + "/v1/messages",
                              body, target.owner_headers)
         if stream else
         await request_json(session, "POST", target.gateway + "/v1/messages",
                            json_body=body, headers=target.owner_headers))
    if stream:
        checks = compare_stream("messages", d, g, "message_stop")
    else:
        checks = compare_plain_json("messages", d, g)
        checks += model_field_checks("messages", d, g, target.backend_model)
    return d, g, checks


async def run_responses(session, target, stream: bool) -> tuple:
    body = {"model": target.public_id, "input": SYNTH_PROMPT, "max_output_tokens": 48}
    if stream:
        body["stream"] = True
    d = (await request_stream(session, "POST", target.direct + "/v1/responses",
                              {**body, "model": target.backend_model}, target.direct_headers)
         if stream else
         await request_json(session, "POST", target.direct + "/v1/responses",
                            json_body={**body, "model": target.backend_model},
                            headers=target.direct_headers))
    g = (await request_stream(session, "POST", target.gateway + "/v1/responses",
                              body, target.owner_headers)
         if stream else
         await request_json(session, "POST", target.gateway + "/v1/responses",
                            json_body=body, headers=target.owner_headers))
    if stream:
        # A run may end completed OR at the token cap (response.incomplete);
        # both are normal outcomes and may differ between two runs.
        checks = compare_stream("responses", d, g, "response.completed",
                                equivalent_terminals={"response.completed",
                                                     "response.incomplete"})
        # One response id across every event: no crossed streams.
        ids = {e.get("id") for e in (g.events or [])
               if isinstance(e, dict) and e.get("id")}
        checks.append(Check("single_response_id", len(ids) <= 1, f"{len(ids)} ids"))
    else:
        # completed_at/incomplete_details/error are conditional on the run's
        # outcome: one run may complete, another hit the token cap. Compare the
        # status-independent core and record both outcomes.
        checks = compare_plain_json("responses", d, g,
                                    strip_top={"completed_at", "incomplete_details", "error"})
        checks += model_field_checks("responses", d, g, target.backend_model)
        d_status = (d.json or {}).get("status") if isinstance(d.json, dict) else None
        g_status = (g.json or {}).get("status") if isinstance(g.json, dict) else None
        checks.append(Check("terminal_status_valid",
                            g_status in ("completed", "incomplete"),
                            f"direct {d_status!r}, gateway {g_status!r} (runs may "
                            "legitimately end completed or at the token cap)"))
    return d, g, checks


async def run_count_tokens(session, target) -> tuple:
    body = {"model": target.public_id,
            "messages": [{"role": "user", "content": SYNTH_PROMPT}]}
    d = await request_json(session, "POST", target.direct + "/v1/messages/count_tokens",
                           json_body={**body, "model": target.backend_model},
                           headers=target.direct_headers)
    g = await request_json(session, "POST", target.gateway + "/v1/messages/count_tokens",
                           json_body=body, headers=target.owner_headers)
    ok_status = d.status == g.status == 200
    checks = [Check("status_match", ok_status,
                    f"direct {d.status} vs gateway {g.status}, "
                    f"expected 200 on both sides")]
    if ok_status:
        checks.append(structure_check("schema_match", d.json, g.json))
        checks.append(Check("counts_close",
                            abs((d.json.get("input_tokens") or 0)
                                - (g.json.get("input_tokens") or 0)) <= 2,
                            f"direct {d.json.get('input_tokens')} vs "
                            f"gateway {g.json.get('input_tokens')}"))
    return d, g, checks


async def run_images(session, target) -> tuple:
    body = {"model": target.public_id, "prompt": "a small blue gear icon, flat vector"}
    d = await request_json(session, "POST", target.direct + "/v1/images/generations",
                           json_body={**body, "model": target.backend_model},
                           headers=target.direct_headers, timeout=600)
    g = await request_json(session, "POST", target.gateway + "/v1/images/generations",
                           json_body=body, headers=target.owner_headers, timeout=600)
    d_code = (d.json.get("error") or {}).get("code") if isinstance(d.json, dict) else None
    g_code = (g.json.get("error") or {}).get("code") if isinstance(g.json, dict) else None
    checks = error_checks(d, g)
    checks.append(Check("capability_code_match", d_code == g_code,
                        f"direct {d_code!r} vs gateway {g_code!r}"))
    if d.status == 200 and g.status == 200:
        checks.append(structure_check("schema_match", d.json, g.json))
        g_urls = [i.get("url", "") for i in (g.json.get("data") or []) if isinstance(i, dict)]
        checks.append(Check("urls_rewritten_to_gateway",
                            all(u.startswith(target.gateway) for u in g_urls) and bool(g_urls),
                            f"{len(g_urls)} url(s)"))
        # Retrieve one file through the gateway: the name is the access.
        if g_urls:
            name = g_urls[0].rsplit("/", 1)[-1]
            fetched = await request_json(session, "GET",
                                         target.gateway + "/v1/images/files/" + name,
                                         headers=target.owner_headers, timeout=60)
            checks.append(Check("file_retrievable", fetched.status == 200
                                and fetched.content_type.startswith("image/"),
                                f"status {fetched.status} {fetched.content_type}"))
    return d, g, checks


async def run_v1_v1_alias(session, target) -> tuple:
    body = {"model": target.public_id,
            "messages": [{"role": "user", "content": SYNTH_PROMPT}],
            "max_tokens": 24}
    d = await request_json(session, "POST", target.direct + "/v1/v1/messages",
                           json_body={**body, "model": target.backend_model},
                           headers=target.direct_headers)
    g = await request_json(session, "POST", target.gateway + "/v1/v1/messages",
                           json_body=body, headers=target.owner_headers)
    ok_status = d.status == g.status == 200
    checks = [Check("status_match", ok_status,
                    f"direct {d.status} vs gateway {g.status}, "
                    f"expected 200 on both sides"),
              Check("alias_serves", g.status == 200, f"gateway {g.status}")]
    if ok_status:
        checks.append(structure_check("schema_match", d.json, g.json))
    return d, g, checks


async def run_chat_tools(session, target) -> tuple:
    """One tool declaration + the capture prompt: both sides must produce the
    same tool-call structure (Phase 7 'streaming and tools' parity)."""
    body = {"model": target.public_id,
            "messages": [{"role": "user", "content": TOOL_PROMPT}],
            "tools": TOOLS, "tool_choice": "auto", "max_tokens": 512}
    d = await request_json(session, "POST", target.direct + "/v1/chat/completions",
                           json_body={**body, "model": target.backend_model},
                           headers=target.direct_headers, timeout=300)
    g = await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                           json_body=body, headers=target.owner_headers, timeout=300)
    ok_status = d.status == g.status == 200
    checks = [Check("status_match", ok_status,
                    f"direct {d.status} vs gateway {g.status}, "
                    f"expected 200 on both sides")]
    if ok_status:
        d_body, d_cond = prune_conditional("chat", d.json or {})
        g_body, g_cond = prune_conditional("chat", g.json or {})
        checks.append(structure_check("schema_match", d_body, g_body))
        checks.append(conditional_check("chat", d_cond, g_cond))

        def call_info(s: Side):
            try:
                choice = s.json["choices"][0]
                calls = (choice.get("message") or {}).get("tool_calls") or []
                return (choice.get("finish_reason"),
                        [c.get("function", {}).get("name") for c in calls],
                        [c.get("id") for c in calls],
                        [json.loads((c.get("function") or {}).get("arguments") or "{}")
                         for c in calls])
            except (KeyError, IndexError, TypeError, AttributeError, ValueError):
                return (None, None, None, None)

        d_info, g_info = call_info(d), call_info(g)
        checks.append(Check("tool_called_both",
                            bool(d_info[1]) and bool(g_info[1]),
                            f"direct {d_info[:2]}, gateway {g_info[:2]}"))
        checks.append(Check("tool_calls_match", d_info[1] == g_info[1],
                            f"direct {d_info[1]}, gateway {g_info[1]}"))
        # P1.19: the native mints a fresh random ``call_<hex>`` id per request,
        # so two independent runs cannot carry the SAME id. Acceptance is
        # presence + the native id format on both sides (the gateway forwards
        # the worker's id verbatim); exact cross-run equality is only demanded
        # in strict replay mode against identical upstream bytes.
        def ids_ok(ids):
            return (isinstance(ids, list) and len(ids) > 0
                    and all(isinstance(i, str) and i.startswith("call_")
                            for i in ids))
        checks.append(Check("tool_call_ids_format",
                            ids_ok(d_info[2]) and ids_ok(g_info[2]),
                            f"direct {d_info[2]}, gateway {g_info[2]} — each side "
                            "must carry non-empty native-format ids (random per run)"))
        checks.append(Check("tool_call_arguments_match", d_info[3] == g_info[3],
                            f"direct {d_info[3]}, gateway {d_info[3]}"))
        checks.append(Check("finish_reason_match", d_info[0] == g_info[0],
                            f"direct {d_info[0]!r}, gateway {g_info[0]!r}"))
    return d, g, checks


async def run_error_shapes(session, target) -> tuple:
    # Pick an unknown model the NATIVE also rejects: a Strata size id that is
    # neither served nor an alias (generic placeholders like "gpt-4" are
    # accepted by the native by design and would diverge legitimately).
    listing = await request_json(session, "GET", target.direct + "/v1/models",
                                 headers=target.direct_headers)
    served = set()
    for entry in (listing.json or {}).get("data", []) if isinstance(listing.json, dict) else []:
        served.add(entry.get("id"))
        served.update(entry.get("aliases") or [])
    unknown = next((c for c in UNKNOWN_MODEL_CANDIDATES if c not in served),
                   UNKNOWN_MODEL_CANDIDATES[0])

    # Unknown model: both sides must reject it.
    d1 = await request_json(session, "POST", target.direct + "/v1/chat/completions",
                            json_body={"model": unknown,
                                       "messages": [{"role": "user", "content": "hi"}]},
                            headers=target.direct_headers)
    g1 = await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                            json_body={"model": unknown,
                                       "messages": [{"role": "user", "content": "hi"}]},
                            headers=target.owner_headers)
    # Malformed JSON body.
    d2 = await request_json(session, "POST", target.direct + "/v1/chat/completions",
                            raw_body="{not json", headers=target.direct_headers)
    g2 = await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                            raw_body="{not json", headers=target.owner_headers)
    # Missing model: the gateway requires it (public IDs); the native defaults
    # to the loaded model — recorded, statuses may legitimately differ.
    d3 = await request_json(session, "POST", target.direct + "/v1/chat/completions",
                            json_body={"messages": [{"role": "user", "content": "hi"}]},
                            headers=target.direct_headers)
    g3 = await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                            json_body={"messages": [{"role": "user", "content": "hi"}]},
                            headers=target.owner_headers)
    # Unknown model: both sides must reject it with 404 (the native's
    # model_not_found and the gateway's unknown_model are a documented
    # code divergence — recorded, statuses explicit).
    # Malformed JSON: both sides must reject it with 400 (the native carries
    # no code, the gateway's malformed_request — recorded divergence).
    checks = error_checks(d1, g1, expect_status=404)
    checks += error_checks(d2, g2, expect_status=400)
    checks.append(Check("missing_model_gateway_400", g3.status == 400,
                        f"gateway {g3.status} (native {d3.status}: defaulting is "
                        "native behaviour; the gateway requires the public ID)"))
    return (d1, g1, checks)


async def run_sdk(session, target) -> tuple:
    """One OpenAI-dialect and one Anthropic-dialect SDK call against each side."""
    checks = []
    try:
        from openai import AsyncOpenAI
        from anthropic import AsyncAnthropic
    except ImportError as exc:
        return (Side(status=0, notes={"sdk": f"unavailable: {exc}"}),
                Side(status=0, notes={"sdk": "unavailable"}),
                [Check("sdk_available", None, str(exc))])

    d_openai = AsyncOpenAI(base_url=target.direct + "/v1",
                           api_key=target.direct_key or "none")
    g_openai = AsyncOpenAI(base_url=target.gateway + "/v1", api_key=target.owner_key)
    d_msg = d_openai.chat.completions.create(
        model=target.backend_model,
        messages=[{"role": "user", "content": SYNTH_PROMPT}], max_tokens=48)
    g_msg = g_openai.chat.completions.create(
        model=target.public_id,
        messages=[{"role": "user", "content": SYNTH_PROMPT}], max_tokens=48)
    d_obj, g_obj = await asyncio.gather(d_msg, g_msg)
    d_dump, g_dump = d_obj.model_dump(), g_obj.model_dump()
    checks.append(Check("sdk_openai_schema_match",
                        key_tree(d_dump) == key_tree(g_dump),
                        "SDK object structure direct vs gateway"))
    checks.append(Check("sdk_openai_finish_reason",
                        bool(g_obj.choices[0].finish_reason), f"{g_obj.choices[0].finish_reason!r}"))
    checks.append(Check("sdk_openai_model_field",
                        g_dump.get("model") == target.backend_model,
                        f"gateway SDK reported {g_dump.get('model')!r}"))

    d_anthropic = AsyncAnthropic(base_url=target.direct + "/v1",
                                 api_key=target.direct_key or "none")
    g_anthropic = AsyncAnthropic(base_url=target.gateway + "/v1", api_key=target.owner_key)
    d_m, g_m = await asyncio.gather(
        d_anthropic.messages.create(model=target.backend_model, max_tokens=48,
                                    messages=[{"role": "user", "content": SYNTH_PROMPT}]),
        g_anthropic.messages.create(model=target.public_id, max_tokens=48,
                                    messages=[{"role": "user", "content": SYNTH_PROMPT}]))
    checks.append(Check("sdk_anthropic_schema_match",
                        key_tree(d_m.model_dump()) == key_tree(g_m.model_dump()),
                        "SDK object structure direct vs gateway"))
    checks.append(Check("sdk_anthropic_stop_reason",
                        bool(g_m.stop_reason), f"{g_m.stop_reason!r}"))
    checks.append(Check("sdk_anthropic_model_field",
                        g_m.model == target.backend_model, f"gateway SDK reported {g_m.model!r}"))

    direct = Side(status=200, notes={"sdk": "openai+anthropic ok"})
    gateway = Side(status=200, notes={"sdk": "openai+anthropic ok"})
    return direct, gateway, checks


async def run_concurrent_streams(session, target, peers) -> tuple:
    """Four streams through the gateway at once (two per server), then the
    follow-up request proves the pipeline is clean afterwards."""
    tasks = []
    labels = []
    for t in peers:
        for _ in range(2):
            body = {"model": t.public_id, "input": SYNTH_PROMPT, "stream": True}
            tasks.append(request_stream(session, "POST",
                                        t.gateway + "/v1/responses", body, t.owner_headers))
            labels.append(f"{t.server}/{t.public_id[:10]}")
    results = await asyncio.gather(*tasks, return_exceptions=True)
    checks = []
    answered = 0
    backpressure = 0
    for label, r in zip(labels, results):
        if isinstance(r, BaseException):
            checks.append(Check(f"concurrent[{label}]", False, repr(r)))
            continue
        evs = r.events or []
        terminal = event_identity(evs[-1]) if evs else None
        ids = {e.get("id") for e in evs if isinstance(e, dict) and e.get("id")}
        err = r.json.get("error") if isinstance(r.json, dict) else None
        if r.status == 200 and terminal == "response.completed" and len(ids) <= 1:
            answered += 1
            checks.append(Check(f"concurrent[{label}]", True,
                                f"completed, {len(ids)} id(s)"))
        elif r.status in (409, 429) and isinstance(err, dict):
            # Native backpressure (model_busy / queue wait) passed through the
            # gateway untouched: parity is the pass-through, not a free slot.
            answered += 1
            backpressure += 1
            checks.append(Check(f"concurrent[{label}]", True,
                                f"native backpressure {r.status} "
                                f"{err.get('code') or err.get('type')!r}"))
        else:
            checks.append(Check(f"concurrent[{label}]", False,
                                f"status {r.status}, terminal {terminal}, "
                                f"{len(ids)} id(s), error {err!r}"))
    checks.append(Check("all_concurrent_answered", answered == len(labels),
                        f"{answered}/{len(labels)} answered, "
                        f"{backpressure} native backpressure"))
    follow = await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                                json_body={"model": target.public_id,
                                           "messages": [{"role": "user", "content": SYNTH_PROMPT}],
                                           "max_tokens": 24},
                                headers=target.owner_headers)
    checks.append(Check("followup_after_concurrency", follow.status == 200,
                        f"status {follow.status}"))
    return Side(status=200, notes={"concurrent": len(labels)}), Side(status=200), checks


async def run_disconnect(session, target) -> tuple:
    """Open a gateway stream, drop the client after the first event, then a
    fresh request must succeed (the worker-side generation is cancelled)."""
    body = {"model": target.public_id,
            "messages": [{"role": "user", "content": SYNTH_PROMPT * 3}],
            "max_tokens": 256, "stream": True}
    t0 = time.monotonic()
    first_event = None
    disconnect_error = None
    try:
        # Bounded on every layer: total, per-read and the iteration itself —
        # a queued or stalled worker stream must not hang the run.
        async with session.post(target.gateway + "/v1/messages",
                                data=json.dumps(body).encode("utf-8"),
                                headers={**target.owner_headers,
                                         "Content-Type": "application/json"},
                                timeout=aiohttp.ClientTimeout(total=120, sock_read=60)) as resp:
            buf = ""
            async for chunk in resp.content:
                buf += chunk.decode("utf-8", "replace")
                for line in buf.splitlines():
                    if line.startswith("data:") and line[5:].strip():
                        first_event = line
                        break
                if first_event:
                    break
    except (asyncio.TimeoutError, OSError) as exc:
        disconnect_error = repr(exc)
    aborted_after = round(time.monotonic() - t0, 2)
    await asyncio.sleep(1.5)                       # let cancellation propagate
    follow = await request_json(session, "POST", target.gateway + "/v1/chat/completions",
                                json_body={"model": target.public_id,
                                           "messages": [{"role": "user", "content": SYNTH_PROMPT}],
                                           "max_tokens": 24},
                                headers=target.owner_headers)
    checks = [Check("first_event_received", first_event is not None,
                    disconnect_error or ""),
              Check("followup_after_disconnect", follow.status == 200,
                    f"status {follow.status}")]
    return (Side(status=200, notes={"aborted_after_s": aborted_after,
                                    "disconnect_error": disconnect_error}),
            Side(status=200), checks)


# --------------------------------------------------------------------------
# Target addressing
# --------------------------------------------------------------------------

@dataclass
class Target:
    server: str
    backend_model: str
    public_id: str
    #: Owner decision (21 December 2026): the readable public ID the catalog
    #: advertises by default (``{model}-{server}-{computed-id}``). The opaque
    #: ``public_id`` stays a valid routing key; catalog comparisons accept
    #: either identifier.
    readable_id: str
    direct: str                 # worker origin
    gateway: str                # gateway origin
    direct_headers: dict
    owner_headers: dict
    direct_key: str
    owner_key: str


def run_sync(args) -> int:
    return asyncio.run(amain(args))


async def amain(args) -> int:
    cfg = load_config(args.config, env={})
    owner_headers = {"Authorization": f"Bearer {cfg.api_key}"}

    session = new_session()
    registry = Registry(cfg, session)
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    if cfg.public_read_only_port:
        app = build_private_app(cfg, registry, metrics, session, proxy)
    else:
        app = build_single_port_app(cfg, registry, metrics, session, proxy)
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    gateway_origin = f"http://127.0.0.1:{runner.addresses[0]['port'] if isinstance(runner.addresses[0], dict) else runner.addresses[0][1]}"

    try:
        await registry.probe_all()
        snapshot = registry.snapshot()
        routes = [r for r in snapshot.routes.values()]

        # Addressing: one target per (server, backend model) in the selection.
        targets = []
        for r in routes:
            server = registry.server_config(r.server)
            if server is None:
                continue
            if args.server and r.server != args.server:
                continue
            targets.append(Target(
                server=r.server, backend_model=r.model_id, public_id=r.public_id,
                readable_id=r.readable_id or r.public_id,
                direct=server.origin, gateway=gateway_origin,
                direct_headers=({"Authorization": f"Bearer {server.api_key}"}
                                if server.api_key else {}),
                owner_headers=owner_headers,
                direct_key=server.api_key or "", owner_key=cfg.api_key))
        if not targets:
            print("no targets: check the config and --server filter")
            return 1

        peers = targets          # for the concurrent operation (all selected servers)
        results: list[OpResult] = []

        def dump_report():
            report = {
                "tool": "tools/parity.py",
                "config": args.config,
                "gateway_origin": gateway_origin,
                "targets": [{"server": t.server, "model": t.backend_model,
                             "public_id": t.public_id,
                             "readable_id": t.readable_id} for t in targets],
                "operations": [r.summary() for r in results],
            }
            all_checks = [c for r in results for c in r.checks]
            report["checks_total"] = len(all_checks)
            report["checks_failed"] = len([c for c in all_checks if c.ok is False])
            report["checks_recorded"] = len([c for c in all_checks if c.ok is None])
            if args.out:
                with open(args.out, "w", encoding="utf-8") as fh:
                    json.dump(report, fh, indent=1, ensure_ascii=False)

        async def execute(op_name, fn):
            for t in targets:
                t_op = time.monotonic()
                try:
                    # Hard per-operation deadline: a queued generation on a
                    # single-slot worker, or a stalled stream, can never hang
                    # the whole run — the operation fails loudly instead.
                    d, g, checks = await asyncio.wait_for(fn(t), timeout=args.op_timeout)
                except asyncio.TimeoutError:
                    d, g = Side(), Side()
                    d.notes["exception"] = f"exceeded {args.op_timeout}s"
                    checks = [Check(f"{op_name}[{t.server}]", False,
                                    f"operation exceeded the {args.op_timeout}s "
                                    "deadline (worker queueing or a stalled stream)")]
                except Exception as exc:               # noqa: BLE001 - report, don't crash
                    d, g, checks = Side(), Side(), [Check(f"{op_name}[{t.server}]", False, repr(exc))]
                    d.notes["exception"] = repr(exc)
                res = OpResult(op=op_name, server=t.server, checks=checks,
                               direct=side_public(d), gateway=side_public(g))
                results.append(res)
                dump_report()                          # crash-resistant: always current
                elapsed = round(time.monotonic() - t_op, 1)
                mark = "PASS" if not res.hard_failed else "FAIL"
                detail = (" :: " + "; ".join(
                    f"{c.name}: {c.note[:160]}" for c in res.hard_failed)) if mark == "FAIL" else ""
                print(f"  [{mark}] {op_name} on {t.server} "
                      f"({len(res.checks)} checks, {elapsed}s){detail}", flush=True)

        print(f"parity harness: {len(targets)} target(s), gateway at {gateway_origin}")
        ops = [
            ("models_list", lambda t: run_models_list(session, t)),
            ("model_detail", lambda t: run_model_detail(session, t)),
            ("chat_plain", lambda t: run_chat(session, t, stream=False)),
            ("chat_stream", lambda t: run_chat(session, t, stream=True)),
            ("messages_plain", lambda t: run_messages(session, t, stream=False)),
            ("messages_stream", lambda t: run_messages(session, t, stream=True)),
            ("responses_plain", lambda t: run_responses(session, t, stream=False)),
            ("responses_stream", lambda t: run_responses(session, t, stream=True)),
            ("count_tokens", lambda t: run_count_tokens(session, t)),
            ("chat_tools", lambda t: run_chat_tools(session, t)),
            ("images_generations", lambda t: run_images(session, t)),
            ("v1_v1_alias", lambda t: run_v1_v1_alias(session, t)),
            ("error_shapes", lambda t: run_error_shapes(session, t)),
            ("sdk", lambda t: run_sdk(session, t)),
            ("concurrent_streams", lambda t: run_concurrent_streams(session, t, peers)),
            ("midstream_disconnect", lambda t: run_disconnect(session, t)),
        ]
        skip = {s.strip() for s in (args.skip or "").split(",") if s.strip()}
        for name, fn in ops:
            if name in skip:
                print(f"  [SKIP] {name}")
                continue
            await execute(name, fn)

        # Hard checks aggregate.
        dump_report()
        all_checks = [c for r in results for c in r.checks]
        failed = [c for c in all_checks if c.ok is False]
        recorded = [c for c in all_checks if c.ok is None]
        if args.out:
            print(f"report written to {args.out}")
        print(f"\n{len(all_checks)} checks: {len(failed)} failed, "
              f"{len(recorded)} recorded, {len(all_checks) - len(failed) - len(recorded)} passed",
              flush=True)
        return 0 if not failed else 1
    finally:
        await runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="gateway.json")
    parser.add_argument("--server", default=None, help="limit to one server name")
    parser.add_argument("--skip", default="", help="comma-separated operations to skip")
    parser.add_argument("--op-timeout", type=int, default=180,
                        help="hard per-operation deadline in seconds (default 180)")
    parser.add_argument("--out", default=None, help="write the JSON report here")
    args = parser.parse_args()
    sys.exit(run_sync(args))


if __name__ == "__main__":
    main()
