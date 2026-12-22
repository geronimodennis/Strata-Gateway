"""Hot-reload behaviour: watching, debouncing, validation, atomic apply.

Covers the spec requirements for the reload mechanism:
- a valid change swaps into the running components (owner-key rotation,
  backend set, intervals) without touching the file;
- an invalid change rejects the entire update and the last known good
  configuration stays active, with human-readable problems (path, line,
  column) and automatic recovery on the next valid change;
- listener fields are flagged "Restart required" instead of half-applied;
- a burst of filesystem events collapses into one reload (debounce);
- atomic saves (temp + os.replace) are detected;
- the polling fallback works when native watching is unavailable;
- stopping releases the watcher thread and the reload task cleanly.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from gateway.config import validate_config
from gateway.reload import (ConfigReloader, _PollingWatcher, _problem_from_exc,
                            ConfigError)
from tests.conftest import ID_SECRET


def base_config(**overrides) -> dict:
    data = {
        "api_key": "owner-key-1",
        "port": 18080,
        "public_read_only_port": 18085,
        "servers": [{"name": "alpha", "origin": "http://127.0.0.1:19001"}],
    }
    data.update(overrides)
    return data


def write_json(path, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    return str(path)


def make_reloader(path, **kwargs):
    from gateway.config import load_config
    config = load_config(path)
    return ConfigReloader(config, path, **kwargs)


# ---------------------------------------------------------------------------
# Validation and atomic apply
# ---------------------------------------------------------------------------

async def test_valid_change_applies_and_rotates_owner_key(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    applied: list = []
    reloader = make_reloader(str(path), on_apply=applied.append)

    assert reloader.current().api_key == "owner-key-1"
    assert reloader.status().status == "valid"

    write_json(path, base_config(api_key="owner-key-2",
                                 servers=[{"name": "beta",
                                           "origin": "http://127.0.0.1:19002"}]))
    assert await reloader.reload_once() is True

    assert reloader.current().api_key == "owner-key-2"          # key rotated
    assert [s.name for s in reloader.current().servers] == ["beta"]
    assert len(applied) == 1 and applied[0].api_key == "owner-key-2"
    status = reloader.status()
    assert status.status == "valid" and status.reloads == 1 and status.failures == 0
    assert status.previous_active is False
    # The file is never written back by the reload mechanism.
    assert json.loads(path.read_text(encoding="utf-8"))["api_key"] == "owner-key-2"


async def test_invalid_change_keeps_last_known_good(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    reloader = make_reloader(str(path))
    good = reloader.current()

    # An invalid edit: unknown key plus a bad server entry.
    write_json(path, base_config(port=0, servers=[{"name": "alpha"}]))
    assert await reloader.reload_once() is False

    assert reloader.current() is good                            # untouched
    status = reloader.status()
    assert status.status == "invalid"
    assert status.previous_active is True                        # last good active
    assert status.failures == 1 and status.reloads == 0
    assert status.problems and status.problems[0].message
    assert status.last_failure is not None

    # Recovery: the next valid change applies immediately.
    write_json(path, base_config(api_key="owner-key-3"))
    assert await reloader.reload_once() is True
    status = reloader.status()
    assert status.status == "valid"
    assert status.previous_active is False
    assert reloader.current().api_key == "owner-key-3"
    assert status.problems == ()


async def test_json_syntax_error_reports_line_and_column(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    reloader = make_reloader(str(path))

    path.write_text('{\n  "api_key": "k",\n  "port": ,\n}\n', encoding="utf-8")
    assert await reloader.reload_once() is False
    problem = reloader.status().problems[0]
    assert problem.line == 3 and problem.column is not None
    assert "line 3" in problem.format()


async def test_problem_extraction_never_leaks_secrets(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    reloader = make_reloader(str(path))
    write_json(path, {"api_key": "x", "port": 70000})     # out of range
    await reloader.reload_once()
    problems = reloader.status().problems
    assert problems
    assert all("owner-key-1" not in p.message for p in problems)


async def test_listener_changes_flag_restart_required(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    reloader = make_reloader(str(path))

    write_json(path, base_config(port=18081, public_read_only_port=18086))
    assert await reloader.reload_once() is True
    status = reloader.status()
    assert status.status == "valid"
    assert set(status.restart_required) == {"port", "public_read_only_port"}

    # A change that does not touch listeners clears the flag.
    write_json(path, base_config(port=18081, public_read_only_port=18086,
                                 api_key="owner-key-4"))
    assert await reloader.reload_once() is True
    assert reloader.status().restart_required == ()


async def test_apply_failure_does_not_break_the_reloader(tmp_path):
    """P0.1: a VALID config whose runtime apply fails must not publish.

    Validation passed, so the file is fine — but the components rejected it.
    Nothing advances: previous config stays active, success timestamp and
    reload counter do not move, the failure is recorded as an apply problem,
    and the next valid change recovers normally.
    """
    path = tmp_path / "gateway.json"
    write_json(path, base_config())

    def broken_apply(_config):
        raise RuntimeError("component exploded")

    reloader = make_reloader(str(path), on_apply=broken_apply)
    previous = reloader.current()
    success_before = reloader.status().last_success
    reloads_before = reloader.status().reloads

    write_json(path, base_config(api_key="owner-key-5"))
    assert await reloader.reload_once() is False       # apply failed -> not applied

    assert reloader.current() is previous              # previous config still active
    assert reloader.current().api_key == "owner-key-1"
    status = reloader.status()
    assert status.status == "apply_failed"
    assert status.previous_active is True
    assert status.reloads == reloads_before            # counter did not advance
    assert status.last_success == success_before       # timestamp did not advance
    assert status.apply_failures == 1
    assert status.failures == 0                        # the file itself was valid
    assert status.last_apply_failure is not None
    assert any("component exploded" in p.message for p in status.problems)

    # Recovery: repair the apply callback; the next valid change applies.
    applied: list = []
    reloader._on_apply = applied.append
    assert await reloader.reload_once() is True
    assert reloader.current().api_key == "owner-key-5"
    status = reloader.status()
    assert status.status == "valid"
    assert status.apply_failures == 1                  # previous failure kept on record
    assert status.problems == ()


async def test_apply_failure_keeps_restart_required_explicit(tmp_path):
    """P0.1: pending listener changes stay visible while apply is failing."""
    path = tmp_path / "gateway.json"
    write_json(path, base_config())

    def broken_apply(_config):
        raise RuntimeError("registry refused")

    reloader = make_reloader(str(path), on_apply=broken_apply)
    write_json(path, base_config(port=18081, api_key="owner-key-5"))
    assert await reloader.reload_once() is False
    status = reloader.status()
    assert status.status == "apply_failed"
    assert status.restart_required == ("port",)        # pending change stays explicit


async def test_async_apply_callback_is_awaited(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    seen = []

    async def apply(config):
        seen.append(config)

    reloader = make_reloader(str(path), on_apply=apply)
    write_json(path, base_config(api_key="owner-key-6"))
    assert await reloader.reload_once() is True
    assert seen and seen[0].api_key == "owner-key-6"


def test_problem_from_config_error_without_cause():
    problem = _problem_from_exc(ConfigError("servers[1].origin must be http:// or https://"))
    assert problem.path == "servers[1].origin"


# ---------------------------------------------------------------------------
# Watching and debouncing
# ---------------------------------------------------------------------------

async def test_watcher_detects_change_and_debounces_burst(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    applied: list = []
    reloader = make_reloader(str(path), on_apply=applied.append,
                             debounce_seconds=0.15)
    await reloader.start()
    try:
        # A burst of writes (an editor can fire several) collapses to one reload.
        for key in ("a", "b", "c"):
            write_json(path, base_config(api_key=f"owner-key-{key}"))
            await asyncio.sleep(0.03)
        # The native watcher fires immediately; the polling fallback (used on
        # Linux/macOS, where ReadDirectoryChangesW is unavailable) detects
        # within its 1 s interval — so wait for convergence instead of a fixed
        # window, then let any further debounce cycle settle before asserting.
        deadline = time.monotonic() + 5.0
        while (time.monotonic() < deadline
               and not (applied and reloader.current().api_key
                        in ("owner-key-a", "owner-key-b", "owner-key-c"))):
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)                       # settle extra reloads
        assert len(applied) <= 2                       # collapsed, not 3
        assert reloader.status().reloads == len(applied)
        assert reloader.current().api_key in ("owner-key-a", "owner-key-b",
                                              "owner-key-c")
    finally:
        await reloader.stop()


async def test_watcher_detects_atomic_replace(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    applied: list = []
    reloader = make_reloader(str(path), on_apply=applied.append,
                             debounce_seconds=0.1)
    await reloader.start()
    try:
        tmp = path.with_suffix(".tmp")
        write_json(tmp, base_config(api_key="owner-key-atomic"))
        os.replace(tmp, path)                          # atomic save shape
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not applied:
            await asyncio.sleep(0.05)
        assert applied and applied[0].api_key == "owner-key-atomic"
    finally:
        await reloader.stop()


async def test_stop_releases_watcher_and_task(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    reloader = make_reloader(str(path), debounce_seconds=0.05)
    await reloader.start()
    watcher = reloader._watcher
    assert watcher is not None and watcher._thread is not None
    await reloader.stop()
    assert watcher._thread is None or not watcher._thread.is_alive()
    assert reloader._watch_task is None


@pytest.mark.parametrize("watcher_kind", ["polling"])
async def test_polling_watcher_fallback(tmp_path, watcher_kind):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    events: list = []
    watcher = _PollingWatcher(str(tmp_path), "gateway.json",
                              lambda: events.append(time.monotonic()),
                              interval=0.05)
    watcher.start()
    try:
        await asyncio.sleep(0.1)                       # baseline stat recorded
        write_json(path, base_config(api_key="owner-key-polled"))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not events:
            await asyncio.sleep(0.05)
        assert events, "polling watcher missed the change"
    finally:
        watcher.stop()
        assert watcher._thread is None or not watcher._thread.is_alive()


async def test_watcher_survives_callback_exception(tmp_path):
    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    calls = []

    def flaky():
        calls.append(1)
        raise RuntimeError("callback broke")

    watcher = _PollingWatcher(str(tmp_path), "gateway.json", flaky, interval=0.05)
    watcher.start()
    try:
        await asyncio.sleep(0.2)
        write_json(path, base_config(api_key="x"))     # first change: callback dies
        await asyncio.sleep(0.3)
        write_json(path, base_config(api_key="y"))     # second change proves survival
        await asyncio.sleep(0.3)
        assert len(calls) >= 2                         # watcher did not die
    finally:
        watcher.stop()


# ---------------------------------------------------------------------------
# Integration with the running components
# ---------------------------------------------------------------------------

async def test_reloader_swap_is_visible_to_registry_and_metrics(tmp_path):
    from gateway.metrics import MetricsCollector
    from gateway.proxy import Proxy, new_session
    from gateway.registry import Registry

    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    config = validate_config(base_config(), env={})

    session = new_session()
    registry = Registry(config, session, id_secret=ID_SECRET)
    metrics = MetricsCollector(config, registry, session)
    proxy = Proxy(config, registry, session)

    def on_apply(new_config):
        metrics.apply_config(new_config)
        proxy.apply_config(new_config)

    reloader = make_reloader(str(path), on_apply=on_apply, debounce_seconds=0.05)
    await reloader.start()
    try:
        before = reloader.status().reloads
        write_json(path, base_config(api_key="rotated", metrics_interval_seconds=2.0))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and reloader.status().reloads == before:
            await asyncio.sleep(0.05)
        assert reloader.current().api_key == "rotated"
        assert metrics._config.api_key == "rotated"     # applied to components
        assert proxy._config.api_key == "rotated"
        assert metrics._config.metrics_interval_seconds == 2.0
    finally:
        await reloader.stop()
        await session.close()


async def test_app_on_apply_rolls_back_all_components_on_failure(tmp_path):
    """P0.1 acceptance at the app wiring level: force a registry apply failure
    after valid parsing; metrics and proxy must roll back, the owner-key ring
    must not be published, and the next valid edit recovers everything."""
    from gateway.app import CONFIG_KEY, build_private_app, start_hot_reload
    from gateway.metrics import MetricsCollector
    from gateway.proxy import Proxy, new_session
    from gateway.registry import Registry

    path = tmp_path / "gateway.json"
    write_json(path, base_config())
    config = validate_config(base_config(), env={})

    session = new_session()
    registry = Registry(config, session, id_secret=ID_SECRET)
    metrics = MetricsCollector(config, registry, session)
    proxy = Proxy(config, registry, session)
    private = build_private_app(config, registry, metrics, session, proxy)

    real_apply = registry.apply_config

    async def failing_registry_apply(new_config):
        await real_apply(new_config)
        if new_config.api_key == "rotated-1":
            raise RuntimeError("registry refused the change")

    registry.apply_config = failing_registry_apply

    reloader = await start_hot_reload(config, str(path), registry=registry,
                                      metrics=metrics, proxy=proxy,
                                      private_app=private, debounce_seconds=0.05)
    try:
        # Valid edit whose runtime apply fails.
        write_json(path, base_config(api_key="rotated-1", metrics_interval_seconds=3.0))
        assert await reloader.reload_once() is False

        # Previous state stays consistent everywhere: nothing was published.
        assert metrics._config.api_key == "owner-key-1"
        assert proxy._config.api_key == "owner-key-1"
        assert private[CONFIG_KEY].config.api_key == "owner-key-1"  # owner ring untouched
        assert reloader.current().api_key == "owner-key-1"
        status = reloader.status()
        assert status.status == "apply_failed"
        assert status.previous_active is True
        assert status.apply_failures >= 1
        assert any("registry refused" in p.message for p in status.problems)

        # Recovery: the next valid change applies to every component.
        write_json(path, base_config(api_key="rotated-2"))
        assert await reloader.reload_once() is True
        assert private[CONFIG_KEY].config.api_key == "rotated-2"
        assert metrics._config.api_key == "rotated-2"
        assert proxy._config.api_key == "rotated-2"
        assert reloader.status().status == "valid"
    finally:
        await reloader.stop()
        await session.close()