"""P1.19 harness regression: conditional native fields are recorded, not failed.

The native builders add reasoning_content / thinking blocks / reasoning items /
timings / strata_* only when the model produced them in THAT run (Strata
``openai_collect``, ``anthropic_collect``, the Responses route). Two live runs
of the same request may therefore differ on a conditional field — the gateway
forwards bodies byte for byte and cannot add or drop them. The harness must
record the difference (ok=None) and keep every other key strictly compared.
"""
from tools.parity import (Side, _first_divergence, _stream_id_checks,
                          compare_stream, conditional_check, error_checks,
                          key_tree, prune_conditional)

CHAT_DIRECT = {
    "id": "chatcmpl-x", "object": "chat.completion", "created": 1, "model": "m",
    "choices": [{"index": 0, "finish_reason": "tool_calls",
                 "message": {"role": "assistant", "content": None,
                             "reasoning_content": "thought",
                             "tool_calls": [{"id": "1", "type": "function",
                                            "function": {"name": "f",
                                                         "arguments": "{}"}}]}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    "timings": {"prompt_n": 1},
}
CHAT_GATEWAY = {
    "id": "chatcmpl-y", "object": "chat.completion", "created": 1, "model": "m",
    "choices": [{"index": 0, "finish_reason": "tool_calls",
                 "message": {"role": "assistant", "content": None,
                             "tool_calls": [{"id": "1", "type": "function",
                                            "function": {"name": "f",
                                                         "arguments": "{}"}}]}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    "timings": {"prompt_n": 1},
}


def test_chat_conditional_reasoning_is_recorded_not_failed():
    d_pruned, d_cond = prune_conditional("chat", CHAT_DIRECT)
    g_pruned, g_cond = prune_conditional("chat", CHAT_GATEWAY)
    assert sorted(d_cond) == ["reasoning_content", "timings"]
    assert sorted(g_cond) == ["timings"]
    # The conditional field is gone from both bodies; everything else strict.
    assert key_tree(d_pruned) == key_tree(g_pruned)
    check = conditional_check("chat", d_cond, g_cond)
    assert check.ok is None                       # recorded variance
    assert check.name == "conditional_fields"


def test_chat_identical_conditional_presence_passes():
    body = {"choices": [{"message": {"role": "assistant", "content": "hi",
                                     "reasoning_content": "t"}}],
            "usage": {}, "timings": {}}
    d_pruned, d_cond = prune_conditional("chat", body)
    g_pruned, g_cond = prune_conditional("chat", dict(body))
    assert sorted(d_cond) == sorted(g_cond) == ["reasoning_content", "timings"]
    assert conditional_check("chat", d_cond, g_cond).ok is True
    assert key_tree(d_pruned) == key_tree(g_pruned)


def test_chat_stays_strict_on_non_optional_difference():
    body_a = {"choices": [{"message": {"role": "assistant", "content": "hi"}}],
              "usage": {}}
    body_b = {"choices": [{"message": {"role": "assistant", "content": "hi",
                                       "extra_field": 1}}], "usage": {}}
    a, _ = prune_conditional("chat", body_a)
    b, _ = prune_conditional("chat", body_b)
    assert key_tree(a) != key_tree(b)             # non-optional keys strict


def test_messages_prunes_thinking_blocks():
    direct = {"id": "msg", "type": "message", "role": "assistant",
              "content": [{"type": "thinking", "thinking": "t"},
                          {"type": "text", "text": "hi"}],
              "stop_reason": "end_turn",
              "usage": {"input_tokens": 1, "output_tokens": 2}}
    gateway = {"id": "msg", "type": "message", "role": "assistant",
               "content": [{"type": "text", "text": "hi"}],
               "stop_reason": "end_turn",
               "usage": {"input_tokens": 1, "output_tokens": 2}}
    d_pruned, d_cond = prune_conditional("messages", direct)
    g_pruned, g_cond = prune_conditional("messages", gateway)
    assert d_cond == ["thinking"]
    assert g_cond == []
    assert key_tree(d_pruned) == key_tree(g_pruned)
    assert conditional_check("messages", d_cond, g_cond).ok is None


def test_responses_prunes_reasoning_items():
    direct = {"id": "resp", "object": "response", "status": "completed",
              "output": [{"id": "rs_1", "type": "reasoning",
                          "content": [{"type": "reasoning_text", "text": "t"}]},
                         {"id": "msg_1", "type": "message",
                          "content": [{"type": "output_text", "text": "hi"}]}],
              "usage": {"input_tokens": 1, "output_tokens": 2}}
    gateway = {"id": "resp", "object": "response", "status": "completed",
               "output": [{"id": "msg_1", "type": "message",
                          "content": [{"type": "output_text", "text": "hi"}]}],
               "usage": {"input_tokens": 1, "output_tokens": 2}}
    d_pruned, d_cond = prune_conditional("responses", direct)
    g_pruned, g_cond = prune_conditional("responses", gateway)
    assert d_cond == ["reasoning"]
    assert g_cond == []
    assert key_tree(d_pruned) == key_tree(g_pruned)
    assert conditional_check("responses", d_cond, g_cond).ok is None


def test_prune_conditional_passes_through_non_dict():
    assert prune_conditional("chat", None) == (None, [])
    assert prune_conditional("chat", "text") == ("text", [])


def test_stream_id_checks_return_one_check_and_compare_stream_appends():
    """P1.19 regression: ``_stream_id_checks`` returns ONE Check; every caller
    must append it. ``checks += _stream_id_checks(...)`` raised
    TypeError("'Check' object is not iterable") on every live stream op."""
    ev = [{"id": "evt_1", "type": "response.created"},
          {"id": "evt_2", "type": "response.completed"}]
    single = _stream_id_checks("responses", ev, "gateway")
    assert single.name == "gateway_ids_non_empty" and single.ok is True
    checks = compare_stream("responses", Side(status=200, events=list(ev)),
                            Side(status=200, events=list(ev)),
                            "response.completed")
    names = [c.name for c in checks]
    assert "gateway_ids_non_empty" in names
    assert "direct_ids_non_empty" in names


def test_stream_id_checks_fail_on_empty_required_id():
    ev = [{"id": "", "type": "response.created"},
          {"id": "evt_2", "type": "response.completed"}]
    checks = compare_stream("responses", Side(status=200, events=list(ev)),
                            Side(status=200, events=list(ev)), "response.completed")
    id_checks = [c for c in checks if c.name.endswith("_ids_non_empty")]
    assert id_checks and all(c.ok is False for c in id_checks)


def test_error_envelope_documented_divergences_are_recorded_not_failed():
    """P1.19 regression: the native's model errors carry ``param`` and the
    gateway's structured errors always carry ``code``. These documented
    divergences must be recorded (ok=None), never failed; the core
    message/type strings are required on both sides."""
    native = Side(status=404,
                  json={"error": {"message": "m", "type": "invalid_request_error",
                                  "param": "model", "code": "model_not_found"}})
    gateway = Side(status=404,
                   json={"error": {"message": "m", "type": "gateway_error",
                                   "code": "unknown_model"}})
    checks = error_checks(native, gateway, expect_status=404)
    by_name = {c.name: c for c in checks}
    assert by_name["status_expected"].ok is True
    assert by_name["error_envelope_core_fields"].ok is True
    assert by_name["error_envelope_extras_recorded"].ok is None
    # The explicit code expectation still validates both sides.
    codes = [c for c in checks if c.name == "error_codes_recorded"]
    assert codes and codes[0].ok is None


def test_error_envelope_core_fields_required_on_both_sides():
    native = Side(status=400, json={"error": {"message": "m",
                                              "type": "invalid_request_error"}})
    gateway = Side(status=400, json={"error": {"message": 42, "type": "x",
                                               "code": "c"}})
    checks = error_checks(native, gateway, expect_status=400)
    by_name = {c.name: c for c in checks}
    assert by_name["error_envelope_core_fields"].ok is False


def test_first_divergence_direction():
    """P1.19 regression: the missing/extra sets were swapped relative to their
    labels — a native-only key must report 'gateway lacks <key>' and a
    gateway-only key 'gateway has unexpected <key>'."""
    assert "gateway lacks architecture" in _first_divergence(
        {"object": "model", "architecture": {}}, {"object": "model"})
    assert "gateway has unexpected capabilities" in _first_divergence(
        {"object": "model"}, {"object": "model", "capabilities": {}})
