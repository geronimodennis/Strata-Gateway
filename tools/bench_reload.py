"""Resource benchmark: 1,000 alternating valid/invalid config reloads.

Drives the full production component stack (registry + metrics + proxy +
ConfigReloader with app.py-style wiring) against two in-process mock Strata
servers, alternating a valid config change with an invalid one, and measures:

- working set and private bytes (ctypes GetProcessMemoryInfo),
- handle count (GetProcessHandleCount),
- kernel+user CPU time (GetProcessTimes),
- asyncio task count,
- open backend connections (aiohttp connector pool).

Steady-state requirement under test: additional memory stays under 5 MB,
idle CPU stays negligible, and no tasks/handles/connections accumulate.

Run:  .venv\\Scripts\\python.exe tools\\bench_reload.py [--cycles 1000]
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import os
import sys
import time
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web

from gateway.config import load_config
from gateway.mock_server import MockModel, MockState, make_app
from gateway.metrics import MetricsCollector
from gateway.proxy import Proxy, new_session
from gateway.registry import Registry
from gateway.reload import ConfigReloader

# ---------------------------------------------------------------------------
# Windows resource measurement (stdlib only)
# ---------------------------------------------------------------------------

if sys.platform == "win32":

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    _psapi = ctypes.WinDLL("psapi.dll", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetProcessHandleCount.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
        ctypes.POINTER(_FILETIME)] * 4
    _kernel32.GetProcessTimes.restype = wintypes.BOOL

    def _memory_mb() -> tuple[float, float]:
        """(working set MB, private bytes MB) for this process."""
        pcm = _PROCESS_MEMORY_COUNTERS()
        pcm.cb = ctypes.sizeof(pcm)
        ok = _psapi.GetProcessMemoryInfo(_kernel32.GetCurrentProcess(),
                                         ctypes.byref(pcm), pcm.cb)
        if not ok:
            raise OSError(ctypes.get_last_error())
        return pcm.WorkingSetSize / 1048576, pcm.PagefileUsage / 1048576

    def _handles() -> int:
        count = wintypes.DWORD()
        if not _kernel32.GetProcessHandleCount(
                _kernel32.GetCurrentProcess(), ctypes.byref(count)):
            raise OSError(ctypes.get_last_error())
        return count.value

    def _cpu_seconds() -> float:
        creation, exit_, kernel, user = (_FILETIME() for _ in range(4))
        if not _kernel32.GetProcessTimes(
                _kernel32.GetCurrentProcess(),
                ctypes.byref(creation), ctypes.byref(exit_),
                ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError(ctypes.get_last_error())

        def secs(ft: _FILETIME) -> float:
            return ((ft.hi << 32) | ft.lo) / 10_000_000

        return secs(kernel) + secs(user)

else:  # non-Windows fallback: resource.getrusage
    import resource as _resource

    def _memory_mb() -> tuple[float, float]:
        ru = _resource.getrusage(_resource.RUSAGE_SELF)
        return ru.ru_maxrss / 1024, ru.ru_maxrss / 1024

    def _handles() -> int:
        return -1

    def _cpu_seconds() -> float:
        ru = _resource.getrusage(_resource.RUSAGE_SELF)
        return ru.ru_utime + ru.ru_stime


# ---------------------------------------------------------------------------
# Benchmark
# ---------------------------------------------------------------------------

def valid_config(index: int, alpha: str, beta: str) -> dict:
    """A valid config; alternating server sets exercises add/remove draining."""
    servers = [{"name": "alpha", "origin": alpha}]
    if index % 2 == 0:
        servers.append({"name": "beta", "origin": beta})
    return {
        "api_key": f"owner-key-{index}",
        "listen": "127.0.0.1",
        "port": 18080,
        "public_read_only_port": 18085,
        "metrics_interval_seconds": 1.0,
        "servers": servers,
    }


def invalid_config(index: int, alpha: str) -> dict:
    """Valid JSON, invalid schema: port out of range + server without origin."""
    return {
        "api_key": f"owner-key-bad-{index}",
        "listen": "127.0.0.1",
        "port": 0,
        "public_read_only_port": 18085,
        "servers": [{"name": "alpha", "origin": alpha}],
    }


def write_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


class Samples:
    def __init__(self):
        self.rows: list[dict] = []

    def take(self, label: str, session) -> dict:
        ws, private = _memory_mb()
        row = {
            "label": label,
            "t": time.monotonic(),
            "working_set_mb": ws,
            "private_mb": private,
            "handles": _handles(),
            "cpu_s": _cpu_seconds(),
            "tasks": len(asyncio.all_tasks()),
            "conns": sum(len(v) for v in session.connector._conns.values())
                     if session.connector else 0,
        }
        self.rows.append(row)
        return row


async def start_mock(label: str, model: str):
    app, _ = make_app(MockState(label=label,
                                models=[MockModel(model, context=131072,
                                                 output=131064)]))
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    addr = runner.addresses[0]
    port = addr["port"] if isinstance(addr, dict) else addr[1]
    return runner, f"http://127.0.0.1:{port}"


async def run_bench(cycles: int, debounce: float) -> int:
    alpha_runner, alpha = await start_mock("alpha", "qwen4-iq3-s")
    beta_runner, beta = await start_mock("beta", "qwen4-iq3-s")

    tmp_dir = os.path.join(os.environ.get("TEMP", "/tmp"), "strata-bench")
    os.makedirs(tmp_dir, exist_ok=True)
    path = os.path.join(tmp_dir, "gateway.json")

    write_json(path, valid_config(0, alpha, beta))
    config = load_config(path)

    session = new_session()
    registry = Registry(config, session)
    metrics = MetricsCollector(config, registry, session)
    proxy = Proxy(config, registry, session)

    applied: list = []

    async def on_apply(new_config):
        metrics.apply_config(new_config)
        proxy.apply_config(new_config)
        await registry.apply_config(new_config)
        applied.append(new_config)

    reloader = ConfigReloader(config, path, on_apply=on_apply,
                              debounce_seconds=debounce)

    await registry.start()
    await metrics.start()
    await reloader.start()

    samples = Samples()
    baseline = samples.take("baseline", session)
    print(f"baseline: WS={baseline['working_set_mb']:.1f}MB "
          f"private={baseline['private_mb']:.1f}MB handles={baseline['handles']} "
          f"tasks={baseline['tasks']} conns={baseline['conns']}")

    deadline_each = 15.0
    failures_seen: list[str] = []
    start = time.monotonic()

    try:
        for i in range(cycles):
            # --- valid write ---
            before = reloader.status().reloads
            write_json(path, valid_config(i, alpha, beta))
            end = time.monotonic() + deadline_each
            while time.monotonic() < end and reloader.status().reloads == before:
                await asyncio.sleep(0.01)
            if reloader.status().reloads == before:
                print(f"FAIL: valid write #{i} never applied")
                return 1

            # --- invalid write ---
            before_fail = reloader.status().failures
            write_json(path, invalid_config(i, alpha))
            end = time.monotonic() + deadline_each
            while (time.monotonic() < end
                   and reloader.status().failures == before_fail):
                await asyncio.sleep(0.01)
            if reloader.status().failures == before_fail:
                print(f"FAIL: invalid write #{i} never rejected")
                return 1
            status = reloader.status()
            if status.problems:
                failures_seen.append(status.problems[0].format())

            if (i + 1) % 100 == 0:
                row = samples.take(f"after {i + 1}", session)
                print(f"cycle {i + 1:4d}: WS={row['working_set_mb']:.1f}MB "
                      f"private={row['private_mb']:.1f}MB "
                      f"handles={row['handles']} cpu={row['cpu_s']:.2f}s "
                      f"tasks={row['tasks']} conns={row['conns']}")

        elapsed = time.monotonic() - start
        final = samples.take("final", session)

        # Idle check: no reloads happening; CPU must stay negligible.
        idle_cpu0 = _cpu_seconds()
        await asyncio.sleep(5.0)
        idle_cpu = _cpu_seconds() - idle_cpu0
        idle_row = samples.take("idle", session)

        status = reloader.status()
        ok = True

        def report(name: str, passed: bool, detail: str):
            nonlocal ok
            ok = ok and passed
            print(f"[{'PASS' if passed else 'FAIL'}] {name}: {detail}")

        print("\n--- results ---")
        print(f"cycles={cycles} valid_applied={status.reloads} "
              f"invalid_rejected={status.failures} "
              f"applied_callbacks={len(applied)} elapsed={elapsed:.1f}s")
        report("all valid reloads applied",
               status.reloads == cycles and status.reloads == len(applied),
               f"reloads={status.reloads}, callbacks={len(applied)}, "
               f"expected={cycles}")
        report("all invalid reloads rejected", status.failures == cycles,
               f"failures={status.failures}, expected={cycles}")
        report("last known good still active", status.previous_active is True,
               f"status={status.status}")
        report("problems never leak secrets",
               all("owner-key-" not in p for p in failures_seen),
               f"{len(failures_seen)} problem samples checked")

        ws_delta = final["working_set_mb"] - baseline["working_set_mb"]
        report("steady-state memory < 5 MB", ws_delta < 5.0,
               f"working set delta {ws_delta:+.2f} MB "
               f"({baseline['working_set_mb']:.1f} -> {final['working_set_mb']:.1f} MB)")

        # Stability: compare the first and last 100-cycle samples.
        early = [r for r in samples.rows if r["label"].startswith("after")][:3]
        late = [r for r in samples.rows if r["label"].startswith("after")][-3:]
        if early and late:
            ws_drift = (sum(r["working_set_mb"] for r in late) / len(late)
                        - sum(r["working_set_mb"] for r in early) / len(early))
            report("memory stable over run", abs(ws_drift) < 5.0,
                   f"early->late working set drift {ws_drift:+.2f} MB")

        handle_delta = final["handles"] - baseline["handles"]
        report("handles not accumulating", handle_delta < 64,
               f"handle delta {handle_delta:+d}")

        # Tasks: the in-process mock servers share this process, so their
        # server-side handler tasks (RequestHandler.start, IocpProactor
        # accept loops) legitimately appear here and scale with the pool of
        # keep-alive connections. The meaningful check is that the task count
        # plateaus: no growth in the second half of the run.
        mid = len(samples.rows) // 2
        first_half = [r["tasks"] for r in samples.rows[:mid] if r["tasks"]]
        second_half = [r["tasks"] for r in samples.rows[mid:] if r["tasks"]]
        plateau = max(second_half) <= max(first_half) + 1
        report("tasks plateau (no accumulation)", plateau,
               f"first half max={max(first_half)}, second half max="
               f"{max(second_half)} (includes mock-server handler tasks)")

        conn_delta = final["conns"] - baseline["conns"]
        report("connections bounded", conn_delta <= 8,
               f"connection delta {conn_delta:+d} (pool of mock servers)")

        report("idle CPU negligible", idle_cpu < 0.5,
               f"{idle_cpu:.3f}s CPU over 5s idle")

        # Clean shutdown: the reload task must be gone from the event loop.
        tasks_before_stop = {t.get_name() for t in asyncio.all_tasks()}
        await reloader.stop()
        await asyncio.sleep(0.2)
        tasks_after_stop = {t.get_name() for t in asyncio.all_tasks()}
        report("shutdown releases reload task",
               "gateway-config-reload" in tasks_before_stop
               and "gateway-config-reload" not in tasks_after_stop,
               f"reload task before={('gateway-config-reload' in tasks_before_stop)}, "
               f"after={('gateway-config-reload' in tasks_after_stop)}")

        after_stop = samples.take("after stop", session)

        await metrics.stop()
        await registry.stop()
        await session.close()
        await alpha_runner.cleanup()
        await beta_runner.cleanup()

        return 0 if ok else 1
    finally:
        if reloader._watch_task is not None or reloader._watcher is not None:
            try:
                await reloader.stop()
            except Exception:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cycles", type=int, default=1000,
                        help="total valid+invalid reload cycles (default 1000)")
    parser.add_argument("--debounce", type=float, default=0.05,
                        help="debounce seconds for the benchmark "
                             "(production default is 0.5)")
    parser.add_argument("--verbose", action="store_true",
                        help="show per-reload terminal status lines")
    args = parser.parse_args()
    if args.cycles < 2:
        parser.error("need at least 2 cycles")
    if not args.verbose:
        # Keep the resource report clean; the reload module's terminal status
        # is exercised by tests/test_reload.py and shown with --verbose here.
        logging.getLogger("gateway").setLevel(logging.CRITICAL)
    return asyncio.run(run_bench(args.cycles, args.debounce))


if __name__ == "__main__":
    sys.exit(main())