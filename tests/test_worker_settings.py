"""Owner-only worker settings and persisted-config adapters (M07/M08).

Runs against an in-process stub worker that speaks the native contract:
GET/POST /settings replaces the shared defaults object wholesale, and
GET/POST /config serves runconfig keys where POST applies ``{"set": {...}}``
for the named keys only. Every write goes to the stub; no live worker, live
settings or inference is touched.
"""
import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from gateway.app import build_listeners
from gateway.metrics import MetricsCollector
from gateway.mock_server import MockModel, MockState
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from gateway.worker_settings import (Problem, WorkerSettings, check_value,
                                     safe_choices, safe_kind)
from tests.conftest import ID_SECRET, start_app, start_mock

CONFIRM = {"X-Strata-Confirm": "worker-settings"}


def stub_state():
    return {
        "defaults": {"temperature": 0.5, "top_p": 0.9},
        "keys": [
            {"key": "sampling.temperature", "value": 0.5, "help": "t", "kind": "number"},
            {"key": "mtp", "value": False, "help": "m", "kind": "bool"},
            {"key": "api_monitor", "value": None, "help": "a", "kind": "bool"},
        ],
        "posts": [],
        "auth": [],
    }


def stub_app(state):
    async def get_settings(request):
        state["auth"].append(("GET /settings", request.headers.get("Authorization")))
        return web.json_response({"shared": False, "defaults": state["defaults"]})

    async def post_settings(request):
        body = await request.json()
        state["auth"].append(("POST /settings", request.headers.get("Authorization")))
        state["posts"].append(body)
        state["defaults"] = dict(body.get("defaults") or {})
        return web.json_response({"ok": True})

    async def get_config(request):
        state["auth"].append(("GET /config", request.headers.get("Authorization")))
        return web.json_response({"file": "run.json", "keys": state["keys"],
                                 "note": "next start"})

    async def post_config(request):
        body = await request.json()
        state["auth"].append(("POST /config", request.headers.get("Authorization")))
        state["posts"].append(body)
        for entry in state["keys"]:
            if entry["key"] in (body.get("set") or {}):
                entry["value"] = body["set"][entry["key"]]
        return web.json_response({"ok": True})

    async def models(request):
        return web.json_response({"data": [{"id": "qwen4-iq3-s"}]})

    app = web.Application()
    app.router.add_get("/settings", get_settings)
    app.router.add_post("/settings", post_settings)
    app.router.add_get("/config", get_config)
    app.router.add_post("/config", post_config)
    app.router.add_get("/v1/models", models)
    return app


class _FakeStream:
    """Minimal ``aiohttp.StreamReader`` stand-in: ``read(n)`` returns up to n
    bytes and ``b""`` past the end, so the bounded reader's public-API drain
    loop is exercised exactly as against a real request (security review
    follow-up, 25 December 2026)."""

    def __init__(self, raw: bytes | None):
        self._raw = raw or b""
        self._pos = 0

    async def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._raw):
            return b""
        if n is None or n < 0:
            chunk = self._raw[self._pos:]
            self._pos = len(self._raw)
            return chunk
        chunk = self._raw[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class FakeRequest:
    """Minimal request surface for WorkerSettings.handle (query/headers/json).

    Security review (24 December 2026): the adapter reads bodies through
    ``gateway.bodylimits.read_bounded_json``, which needs the aiohttp
    request surface (``content_length`` and the ``content`` stream) — the
    fake carries both so the bounded path is exercised exactly as in
    production. The bounded reader reads ``request.content.read(n)`` (the
    PUBLIC stream API), so the fake exposes a stream rather than a byte
    ``read()``.
    """

    def __init__(self, method="GET", server=None, headers=None, body=None):
        self.method = method
        self.query = {} if server is None else {"server": server}
        self.headers = headers or {}
        self._body = body
        if body is None:
            self._raw = None
            self.content_length = None
        else:
            self._raw = json.dumps(body).encode("utf-8")
            self.content_length = len(self._raw)
        self.content = _FakeStream(self._raw)

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body

    async def read(self):
        if self._raw is None:
            raise ValueError("no body")
        return self._raw


async def make_settings(make_config):
    state = stub_state()
    runner, origin = await start_app(stub_app(state))
    cfg = make_config([{"name": "wk", "origin": origin, "api_key": "wk-key"}])
    session = aiohttp.ClientSession()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    return SimpleNamespace(ws=WorkerSettings(registry, session), registry=registry,
                           session=session, state=state, origin=origin,
                           runner=runner)


async def close(h):
    await h.runner.cleanup()
    await h.session.close()


async def test_get_publishes_fields_revision_undo_and_worker_credential(make_config):
    h = await make_settings(make_config)
    try:
        out = await h.ws.handle(FakeRequest("GET", server="wk"), "settings")
        assert out["fields"]["defaults"] == {"temperature": 0.5, "top_p": 0.9}
        assert out["revision"] == 0 and out["undo"] is None
        cfg_out = await h.ws.handle(FakeRequest("GET", server="wk"), "config")
        assert [e["key"] for e in cfg_out["fields"]["keys"]] == [
            "sampling.temperature", "mtp", "api_monitor"]
        assert cfg_out["fields"]["note"] == "next start"
        # The worker's own credential is used, never the owner key.
        assert ("GET /settings", "Bearer wk-key") in h.state["auth"]
        assert all(secret != "Bearer test-owner-key" for _, secret in h.state["auth"])
    finally:
        await close(h)


async def test_confirm_header_and_flag_gate_writes(make_config):
    h = await make_settings(make_config)
    try:
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers={},
                body={"confirm": True, "revision": 0, "changes": {"mtp": True}}),
                "config")
        assert exc.value.status == 400 and exc.value.code == "confirm_header_required"
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"revision": 0, "changes": {"mtp": True}}), "config")
        assert exc.value.status == 400 and exc.value.code == "confirm_required"
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"confirm": True, "revision": 0}), "config")
        assert exc.value.code == "changes_required"
    finally:
        await close(h)


async def test_stale_revision_rejected_then_current_revisions_apply(make_config):
    h = await make_settings(make_config)
    try:
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"confirm": True, "revision": 1, "changes": {"mtp": True}}),
                "config")
        assert exc.value.status == 409 and exc.value.code == "stale_revision"
        out = await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 0, "changes": {"mtp": True}}),
            "config")
        assert out["revision"] == 1 and out["changed"] == ["mtp"]
        assert h.state["posts"][-1]["set"] == {"mtp": True}
    finally:
        await close(h)


async def test_invalid_values_rejected_with_per_key_problems(make_config):
    h = await make_settings(make_config)
    try:
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"confirm": True, "revision": 0,
                      "changes": {"sampling.temperature": "hot", "mtp": "yes",
                                  "bogus": 1}}), "config")
        assert exc.value.status == 422 and exc.value.code == "invalid_values"
        keys = [p["key"] for p in exc.value.problems]
        # Persisted config passes unknown keys through to the worker, which
        # validates them itself; only bad types become gateway-side problems.
        assert keys == ["sampling.temperature", "mtp"]
        assert not h.state["posts"]          # nothing written on rejection
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"confirm": True, "revision": 0,
                      "changes": {"nope": 1}}), "settings")
        assert exc.value.status == 422
        assert exc.value.problems[0]["key"] == "nope"
        assert "unknown field" in exc.value.problems[0]["message"]
    finally:
        await close(h)


async def test_explicit_zero_and_false_survive_save(make_config):
    h = await make_settings(make_config)
    try:
        out = await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 0,
                  "changes": {"sampling.temperature": 0, "mtp": False}},
            ), "config")
        assert out["changed"] == ["mtp", "sampling.temperature"]
        assert h.state["posts"][-1]["set"] == {"sampling.temperature": 0,
                                              "mtp": False}
        values = {e["key"]: e["value"] for e in h.state["keys"]}
        assert values["sampling.temperature"] == 0 and values["mtp"] is False
    finally:
        await close(h)


def test_form_strings_coerce_to_declared_types():
    """A browser text field is always a STRING on the wire: the scalar kinds
    accept the string a form produces and coerce it to the declared type,
    while anything that does not parse is still rejected (coercion never
    guesses). An empty string is an explicit clear; zero/false survive."""
    # numbers
    assert check_value("number", "t", "0.7") == (True, 0.7, "")
    assert check_value("number", "t", "42") == (True, 42, "")   # stays int
    assert check_value("number", "t", " -2.5 ") == (True, -2.5, "")
    assert check_value("number", "t", "hot")[0] is False
    assert check_value("number", "t", "nan")[0] is False
    # integers reject fractional strings
    assert check_value("integer", "n", "7") == (True, 7, "")
    assert check_value("integer", "n", "7.5")[0] is False
    # booleans accept the natural tokens
    assert check_value("bool", "b", "true") == (True, True, "")
    assert check_value("bool", "b", "1") == (True, True, "")
    assert check_value("bool", "b", "false") == (True, False, "")
    assert check_value("bool", "b", "0") == (True, False, "")
    assert check_value("bool", "b", "yes")[0] is False
    # explicit clears and preserved zero/false
    assert check_value("number", "t", "") == (True, None, "")
    assert check_value("number", "t", None) == (True, None, "")
    assert check_value("number", "t", 0) == (True, 0, "")
    assert check_value("bool", "b", False) == (True, False, "")
    # enum words and the comma-separated names form
    assert check_value(["low", "high"], "e", "high") == (True, "high", "")
    assert check_value(["low", "high"], "e", "ultra")[0] is False
    assert check_value("names", "g", "a, b ,c") == (True, ["a", "b", "c"], "")


def test_reasoning_effort_uses_loaded_model_vocabulary():
    """The settings form must not offer gateway-generic effort words that the
    loaded Strata model rejects."""
    route = SimpleNamespace(effort={
        "supported": ["off", "low", "high", "xhigh"],
        "selected": None,
    })
    info = SimpleNamespace(routes=(route,))
    snapshot = SimpleNamespace(server=lambda name: info)
    registry = SimpleNamespace(snapshot=lambda: snapshot)
    ws = WorkerSettings(registry, None)
    fields = ws._shared_fields(SimpleNamespace(name="wk"))
    assert fields["reasoning_effort"] == ["off", "low", "high", "xhigh"]
    shaped = ws._shape("settings", {"defaults": {}}, fields)
    effort = next(item for item in shaped["vocabulary"]
                  if item["key"] == "reasoning_effort")
    assert effort["kind"] == ["off", "low", "high", "xhigh"]


def test_reasoning_effort_fallback_is_worker_safe_without_evidence():
    """A missing optional discovery probe still must not advertise max/medium
    values known to fail on the verified worker family."""
    registry = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(server=lambda name:
                                         SimpleNamespace(routes=())))
    ws = WorkerSettings(registry, None)
    fields = ws._shared_fields(SimpleNamespace(name="wk"))
    assert fields["reasoning_effort"] == ["off", "low", "high", "xhigh"]


async def test_string_form_values_coerce_through_the_write_path(make_config):
    """End to end: a save whose values arrived as form strings writes the
    COERCED types to the worker — "0.7" never reaches it as text."""
    h = await make_settings(make_config)
    try:
        out = await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 0,
                  "changes": {"sampling.temperature": "0.75", "mtp": "true"}},
            ), "config")
        assert out["changed"] == ["mtp", "sampling.temperature"]
        sent = h.state["posts"][-1]["set"]
        assert sent == {"sampling.temperature": 0.75, "mtp": True}
        assert isinstance(sent["sampling.temperature"], float)
        assert isinstance(sent["mtp"], bool)
        values = {e["key"]: e["value"] for e in h.state["keys"]}
        assert values["sampling.temperature"] == 0.75
        assert values["mtp"] is True
    finally:
        await close(h)


def test_safe_choices_and_kind_bounds():
    """Worker-published metadata is bounded before it reaches the browser:
    choices survive only as a bounded list of bounded non-empty strings, and
    a native kind only as a bounded printable word or word list — everything
    malformed is dropped, never forwarded."""
    assert safe_choices(["low", "high"]) == ["low", "high"]
    assert safe_choices([]) is None              # empty: no options to show
    assert safe_choices("low") is None           # scalar, not a list
    assert safe_choices(["low", 7]) is None      # non-string member
    assert safe_choices([""]) is None            # empty word
    assert safe_choices(["x" * 129]) is None     # oversized word
    assert safe_choices(["x"] * 65) is None      # oversized list
    assert safe_kind("number") == "number"
    assert safe_kind("float") == "float"         # unknown word: text input
    assert safe_kind("x" * 65) == ""             # oversized word dropped
    assert safe_kind("bad\nkind") == ""          # not a printable word
    assert safe_kind(42) == "" and safe_kind(None) == ""
    assert safe_kind(["none", "high"]) == ["none", "high"]
    assert safe_kind(["x" * 129]) == ""          # oversized enum dropped
    assert safe_kind([]) == ""


async def test_config_shape_allowlist_and_safe_choices(make_config):
    """Only {key, value, help, kind, choices} reaches the browser. Native
    choices survive when safe; malformed/oversized metadata is dropped; a
    reviewed key always coerces with the gateway's own kind (a reviewed
    enum's options ARE the reviewed list); extra native fields — paths,
    labels, anything — never leave the gateway."""
    h = await make_settings(make_config)
    try:
        h.state["keys"] = [
            {"key": "anthropic_thinking", "value": "model", "help": "h",
             "kind": "bogus-native", "choices": ["model", "on_request"],
             "path": "C:\\secret\\run.json", "label": "infra.example:8080"},
            {"key": "mtp", "value": False, "help": "m", "kind": "bool",
             "choices": [1, 2]},               # malformed choices dropped
            {"key": "weird", "value": 3, "help": "w",
             "kind": ["x" * 300]},             # oversized enum kind dropped
            {"key": "gpu_layers", "value": 20, "help": "n",
             "kind": "integer", "choices": ["10", "20"]},
            {"value": 1},                      # no key: skipped
            42,                                # not an entry: skipped
        ]
        out = await h.ws.handle(FakeRequest("GET", server="wk"), "config")
        entries = {e["key"]: e for e in out["fields"]["keys"]}
        assert set(entries) == {"anthropic_thinking", "mtp", "weird",
                                "gpu_layers"}
        # The allowlist: exactly the five permitted fields, never more.
        for entry in entries.values():
            assert set(entry) <= {"key", "value", "help", "kind", "choices"}
        first = entries["anthropic_thinking"]
        assert "path" not in first and "label" not in first
        # Reviewed enum: the reviewed options are the kind; the native copy
        # is not published (the reviewed list is what a save may send).
        assert first["kind"] == ["model", "on_request"]
        assert "choices" not in first
        # Reviewed scalar keeps its reviewed kind; native choices are kept
        # only when safe — malformed ones are dropped, not forwarded.
        assert entries["mtp"]["kind"] == "bool" and "choices" not in entries["mtp"]
        # Unreviewed: bounded native metadata wins; oversized kind -> "".
        assert entries["gpu_layers"]["kind"] == "integer"
        assert entries["gpu_layers"]["choices"] == ["10", "20"]
        assert entries["weird"]["kind"] == "" and "choices" not in entries["weird"]
        assert entries["weird"]["value"] == 3 and entries["weird"]["help"] == "w"
    finally:
        await close(h)


async def test_settings_scope_merges_defaults_and_null_removes_key(make_config):
    h = await make_settings(make_config)
    try:
        await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 0, "changes": {"temperature": 0}}),
            "settings")
        assert h.state["posts"][-1]["defaults"] == {"temperature": 0, "top_p": 0.9}
        await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 1, "changes": {"top_p": None}}),
            "settings")
        assert h.state["posts"][-1]["defaults"] == {"temperature": 0}
    finally:
        await close(h)


async def test_rollback_restores_only_changed_keys(make_config):
    h = await make_settings(make_config)
    try:
        await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 0,
                  "changes": {"sampling.temperature": 0}}), "config")
        out = await h.ws.handle(FakeRequest("GET", server="wk"), "config")
        assert out["undo"]["values"] == {"sampling.temperature": 0.5}
        await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 1, "rollback": True}), "config")
        assert h.state["posts"][-1]["set"] == {"sampling.temperature": 0.5}
        values = {e["key"]: e["value"] for e in h.state["keys"]}
        assert values["sampling.temperature"] == 0.5
        assert values["api_monitor"] is None        # untouched key stays inherited
    finally:
        await close(h)


async def test_rollback_without_backup_and_after_replacement(make_config):
    h = await make_settings(make_config)
    try:
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"confirm": True, "revision": 0, "rollback": True}), "config")
        assert exc.value.status == 404 and exc.value.code == "no_backup"
        await h.ws.handle(FakeRequest(
            "POST", server="wk", headers=CONFIRM,
            body={"confirm": True, "revision": 0, "changes": {"mtp": True}}),
            "config")
        # Simulate a replaced worker: same name, different endpoint.
        from dataclasses import replace
        h.registry._by_name["wk"] = replace(h.registry.server_config("wk"),
                                            origin="http://127.0.0.1:9")
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest(
                "POST", server="wk", headers=CONFIRM,
                body={"confirm": True, "revision": 1, "rollback": True}), "config")
        assert exc.value.status == 409 and exc.value.code == "worker_replaced"
    finally:
        await close(h)


async def test_missing_server_unknown_scope_and_unknown_server(make_config):
    h = await make_settings(make_config)
    try:
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest("GET"), "settings")
        assert exc.value.status == 400 and exc.value.code == "missing_server"
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest("GET", server="ghost"), "settings")
        assert exc.value.status == 404 and exc.value.code == "unknown_server"
        with pytest.raises(Problem) as exc:
            await h.ws.handle(FakeRequest("GET", server="wk"), "other")
        assert exc.value.status == 404 and exc.value.code == "unknown_scope"
    finally:
        await close(h)


async def test_settings_routes_require_owner_key(make_config):
    """End to end through the production single-port listener: anonymous is
    refused before any upstream call; the owner key passes authentication and
    reaches the worker (the mock serves no /config: structured 404)."""
    mock_runner, mock_origin, _ = await start_mock(
        MockState(label="mock", models=[MockModel("qwen4-iq3-s")]))
    cfg = make_config([{"name": "wk", "origin": mock_origin, "api_key": ""}])
    session = new_session()
    registry = Registry(cfg, session, id_secret=ID_SECRET)
    await registry.probe_all()
    metrics = MetricsCollector(cfg, registry, session)
    proxy = Proxy(cfg, registry, session)
    listeners = build_listeners(cfg, registry, metrics, proxy, session)
    assert len(listeners) == 1                     # single-port mode (P1.7)
    app, _host, _port = listeners[0]
    app_runner, app_origin = await start_app(app, handler_cancellation=True)
    try:
        async with aiohttp.ClientSession() as client:
            anonymous = await client.get(app_origin + "/admin/worker/config?server=wk")
            assert anonymous.status == 401
            owner = await client.get(app_origin + "/admin/worker/config?server=wk",
                                     headers={"Authorization": "Bearer test-owner-key"})
            assert owner.status == 404
            body = await owner.json()
            assert body["error"]["code"] == "unavailable"
    finally:
        await app_runner.cleanup()
        await mock_runner.cleanup()
        await registry.stop()
        await metrics.stop()
        await session.close()
