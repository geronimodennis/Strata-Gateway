"""Configuration hot reload: native watching, debounced validation, atomic swap.

Plan/spec rules implemented here:
- One native, event-driven filesystem watcher per configuration file. On
  Windows it uses ``ReadDirectoryChangesW`` (no polling, no new dependency);
  a polling ``os.stat`` watcher is the fallback when native watching is
  unavailable. One background thread for the process lifetime — none per reload.
- Filesystem events are debounced for 500 ms; bursts of writes from atomic
  saves collapse into a single reload.
- Every reload re-reads the file and validates the COMPLETE configuration
  before applying anything: JSON syntax, schema, required properties and
  types, the gateway API key, server names/origins/secrets/loops, intervals
  and numeric bounds. Validation never contacts backends, so a temporarily
  unreachable inference server cannot invalidate an otherwise valid config.
- Invalid input rejects the entire update: the last known good configuration
  stays active, nothing is partially applied, active requests are untouched,
  gateway.json is never written back, and the next file change retries
  automatically. Recovery happens as soon as the file becomes valid again.
- Valid changes swap atomically into the running components (registry,
  metrics, proxy, owner key ring) without restarting or interrupting active
  inference. ``listen``/``port``/``public_read_only_port`` cannot be rebound
  live: they are flagged "Restart required" instead of silently half-applied.
- Feedback: ``[CONFIG]``/``[ERROR]``/``[INFO]`` log lines, a bounded error
  history, and :meth:`ConfigReloader.status` for the Admin dashboard. No
  config-management REST endpoints; changes come only from the filesystem.
  Keys and raw config contents are never logged.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass

from .config import ConfigError, GatewayConfig, _KNOWN_KEYS, load_config

log = logging.getLogger("gateway.reload")

DEBOUNCE_SECONDS = 0.5
MAX_ERROR_HISTORY = 10

#: Fields that cannot be hot-applied because the listeners are already bound.
RESTART_FIELDS = ("listen", "port", "public_read_only_port")

_PATH_RE = re.compile(r"^(servers\[\d+\](?:\.\w+)?|[A-Za-z_][\w.]*)")


class WatcherUnavailable(Exception):
    """Native watching is unavailable; the caller falls back to polling."""


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ConfigProblem:
    """One validation problem: message, JSON property path, line/column."""

    message: str
    path: str | None = None
    line: int | None = None
    column: int | None = None
    at: float = 0.0

    def format(self) -> str:
        where = f"{self.path}: " if self.path else ""
        position = f" (line {self.line}, column {self.column})" if self.line else ""
        return f"{where}{self.message}{position}"


@dataclass(frozen=True)
class ConfigStatus:
    """Snapshot for the Admin dashboard and ``GET /admin/config``."""

    status: str                      # valid | invalid | apply_failed | reloading
    config_path: str
    last_success: float | None
    last_failure: float | None
    last_apply_failure: float | None
    previous_active: bool            # last known good still serving traffic
    restart_required: tuple[str, ...]
    problems: tuple[ConfigProblem, ...]
    reloads: int
    failures: int                    # rejected invalid configurations
    apply_failures: int              # valid configurations whose apply failed

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "config_path": self.config_path,
            "last_success": self.last_success,
            "last_failure": self.last_failure,
            "last_apply_failure": self.last_apply_failure,
            "previous_active": self.previous_active,
            "restart_required": list(self.restart_required),
            "problems": [{"message": p.message, "path": p.path, "line": p.line,
                          "column": p.column, "at": p.at} for p in self.problems],
            "reloads": self.reloads,
            "failures": self.failures,
            "apply_failures": self.apply_failures,
        }


# ---------------------------------------------------------------------------
# Watchers
# ---------------------------------------------------------------------------

class _BaseWatcher:
    """Background thread delivering change callbacks. One per config file."""

    def __init__(self, directory: str, filename: str, on_change):
        self._directory = directory
        self._filename = filename
        self._on_change = on_change
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run,
                                            name="gateway-config-watch",
                                            daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _notify(self) -> None:
        try:
            self._on_change()
        except Exception as exc:  # noqa: BLE001 - a watcher must never die
            log.warning("config watcher callback failed: %r", exc)


class _NativeDirectoryWatcher(_BaseWatcher):
    """Windows: ``ReadDirectoryChangesW`` over the file's parent directory.

    Name + last-write filters cover plain saves, atomic replacements
    (temp file renamed over the target), renames and deletions. One overlapped
    request is outstanding at a time; the thread waits on its event, so there
    is no polling. Falls back by raising :class:`WatcherUnavailable`.
    """

    _BUFFER_SIZE = 16384

    def start(self) -> None:
        # Establish readiness synchronously so the caller can fall back.
        self._ready = threading.Event()
        self._error: Exception | None = None
        super().start()
        if not self._ready.wait(timeout=3.0):
            raise WatcherUnavailable("native watcher did not become ready")
        if self._error is not None:
            raise WatcherUnavailable(f"native watcher failed: {self._error}")

    def _run(self) -> None:
        try:
            self._run_native()
        except Exception as exc:  # noqa: BLE001 - any failure falls back to polling
            self._error = exc
        finally:
            self._ready.set()

    def _run_native(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        FILE_LIST_DIRECTORY = 0x0001
        # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE. Sharing the
        # directory for delete lets watchers survive atomic config replacement.
        FILE_SHARE_ALL = 0x0001 | 0x0002 | 0x0004
        OPEN_EXISTING = 3
        BACKUP_SEMANTICS = 0x02000000
        OVERLAPPED_FLAG = 0x40000000
        NOTIFY_NAME = 0x00000001
        NOTIFY_DIR_NAME = 0x00000002
        NOTIFY_LAST_WRITE = 0x00000010
        ERROR_IO_PENDING = 995
        WAIT_OBJECT_0 = 0

        class OVERLAPPED(ctypes.Structure):
            # ULONG_PTR fields: 8 bytes each on 64-bit Windows.
            _fields_ = [("Internal", ctypes.c_size_t),
                        ("InternalHigh", ctypes.c_size_t),
                        ("Offset", wintypes.DWORD),
                        ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]

        CreateFileW = kernel32.CreateFileW
        CreateFileW.restype = wintypes.HANDLE
        CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
        ReadDirectoryChangesW = kernel32.ReadDirectoryChangesW
        ReadDirectoryChangesW.restype = wintypes.BOOL
        ReadDirectoryChangesW.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
            wintypes.DWORD, ctypes.POINTER(OVERLAPPED), ctypes.c_void_p,
            ctypes.c_void_p]
        CreateEventW = kernel32.CreateEventW
        CreateEventW.restype = wintypes.HANDLE
        CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                                 wintypes.LPCWSTR]
        WaitForSingleObject = kernel32.WaitForSingleObject
        WaitForSingleObject.restype = wintypes.DWORD
        WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        ResetEvent = kernel32.ResetEvent
        CancelIoEx = kernel32.CancelIoEx

        directory, filename = self._directory, self._filename
        handle = CreateFileW(directory, FILE_LIST_DIRECTORY, FILE_SHARE_ALL,
                             None, OPEN_EXISTING,
                             BACKUP_SEMANTICS | OVERLAPPED_FLAG, None)
        # INVALID_HANDLE_VALUE arrives as unsigned -1 on 64-bit Windows.
        handle_val = getattr(handle, "value", handle)
        if handle_val is None or handle_val in (-1, 0xFFFFFFFFFFFFFFFF):
            err = kernel32.GetLastError()
            raise WatcherUnavailable(
                f"cannot open {directory} for watching (error {err})")

        event = CreateEventW(None, True, False, None)   # manual reset, initial unsignaled
        overlapped = OVERLAPPED()
        overlapped.hEvent = event

        buf = ctypes.create_string_buffer(self._BUFFER_SIZE)
        buf_addr = ctypes.addressof(buf)
        mask = NOTIFY_NAME | NOTIFY_DIR_NAME | NOTIFY_LAST_WRITE
        pending = False
        try:
            self._ready.set()
            while not self._stop.is_set():
                if not pending:
                    ok = ReadDirectoryChangesW(handle, buf_addr, len(buf), False,
                                               mask, ctypes.byref(overlapped),
                                               None, None)
                    if ok:
                        # Queued notifications arrived synchronously.
                        self._process_buffer(buf)
                        continue
                    if kernel32.GetLastError() != ERROR_IO_PENDING:
                        err = kernel32.GetLastError()
                        log.warning("ReadDirectoryChangesW failed: %d", err)
                        self._error = RuntimeError(f"ReadDirectoryChangesW: {err}")
                        break
                    pending = True
                r = WaitForSingleObject(event, 1000)
                if r == WAIT_OBJECT_0:
                    pending = False
                    self._process_buffer(buf)
                    ResetEvent(event)
                # Timeout or error: keep waiting on the same pending request.
        finally:
            try:
                CancelIoEx(handle, None)
                kernel32.CloseHandle(event)
                kernel32.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass

    def _process_buffer(self, buf) -> None:
        from ctypes import wintypes

        # FILE_NOTIFY_INFORMATION: NextEntryOffset DWORD, Action DWORD,
        # FileNameLength DWORD, FileName (UTF-16-LE) at byte offset 12.
        # Action values: 1=ADDED, 2=REMOVED, 3=MODIFIED, 4=RENAMED,
        # 5=RENAMED_OLD_NAME, 6=RENAMED_NEW_NAME. Any action on the
        # config file counts as a change.
        offset = 0
        while True:
            next_offset = wintypes.DWORD.from_buffer(buf, offset)
            name_len = wintypes.DWORD.from_buffer(buf, offset + 8)
            name = buf[offset + 12: offset + 12 + name_len.value]
            try:
                name = name.decode("utf-16-le").rstrip("\x00")
            except UnicodeDecodeError:
                break
            if name == self._filename:
                self._notify()
            if not next_offset.value:
                break
            offset += next_offset.value


class _PollingWatcher(_BaseWatcher):
    """Fallback when native watching is unavailable: ``os.stat`` polling.

    Only used when the native watcher cannot start. Detects writes, atomic
    replacements, renames and deletion/recreation via ``(mtime_ns, size)``.
    """

    def __init__(self, directory: str, filename: str, on_change,
                 interval: float = 1.0):
        super().__init__(directory, filename, on_change)
        self._interval = interval

    def _path(self) -> str:
        return os.path.join(self._directory, self._filename)

    def _run(self) -> None:
        last_key: tuple | None = None
        missing = False
        while not self._stop.is_set():
            try:
                st = os.stat(self._path())
            except OSError:
                if not missing:
                    missing = True
                    self._notify()
            else:
                missing = False
                key = (st.st_mtime_ns, st.st_size)
                if last_key is not None and key != last_key:
                    self._notify()
                last_key = key
            self._stop.wait(self._interval)


# ---------------------------------------------------------------------------
# Reloader
# ---------------------------------------------------------------------------

class ConfigReloader:
    """Watches the config file and applies validated changes without restart."""

    def __init__(self, config: GatewayConfig, path: str, *,
                 on_apply=None, debounce_seconds: float = DEBOUNCE_SECONDS):
        self._config = config
        self._path = path
        self._on_apply = on_apply
        self._debounce = debounce_seconds
        self._problems: list[ConfigProblem] = []
        self._reloads = 0
        self._failures = 0
        self._apply_failures = 0
        self._ever_applied = True      # constructed from a valid, active config
        self._status = "valid"
        self._last_success = time.time()
        self._last_failure: float | None = None
        self._last_apply_failure: float | None = None
        self._restart_required: tuple[str, ...] = ()
        self._swap_lock = asyncio.Lock()
        self._notify_queue: asyncio.Queue = asyncio.Queue()
        self._watch_task: asyncio.Task | None = None
        self._watcher: _BaseWatcher | None = None
        self._stopping = False
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._watch_task = asyncio.create_task(self._watch_loop(),
                                               name="gateway-config-reload")
        try:
            self._watcher = _NativeDirectoryWatcher(self._parent(),
                                                   os.path.basename(self._path),
                                                   self._fs_event)
            self._watcher.start()
        except WatcherUnavailable as exc:
            log.warning("[CONFIG] Native watching unavailable (%s); polling.", exc)
            self._watcher = _PollingWatcher(self._parent(),
                                            os.path.basename(self._path),
                                            self._fs_event)
            self._watcher.start()

    async def stop(self) -> None:
        self._stopping = True
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except (asyncio.CancelledError, Exception):
                pass
            self._watch_task = None
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None

    def current(self) -> GatewayConfig:
        return self._config

    def status(self) -> ConfigStatus:
        return ConfigStatus(
            status=self._status,
            config_path=self._path,
            last_success=self._last_success,
            last_failure=self._last_failure,
            last_apply_failure=self._last_apply_failure,
            previous_active=(self._status in ("invalid", "apply_failed")
                             and self._ever_applied),
            restart_required=self._restart_required,
            problems=tuple(self._problems),
            reloads=self._reloads,
            failures=self._failures,
            apply_failures=self._apply_failures,
        )

    # -- internals ---------------------------------------------------------

    def _parent(self) -> str:
        parent = os.path.dirname(os.path.abspath(self._path))
        return parent or "."

    def _fs_event(self) -> None:
        """Called from the watcher thread: wake the reload loop safely."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._notify_queue.put_nowait, None)
        except RuntimeError:
            pass  # the loop is shutting down

    async def _watch_loop(self) -> None:
        """Consume watcher events with a debounce window, then reload once.

        A burst of events (an atomic save can fire several) collapses into a
        single reload. Every reload re-reads the file at run time under the
        swap lock, so a stale queued event can never apply an older version
        over a newer one, and concurrent reloads serialize.
        """
        loop = asyncio.get_running_loop()
        while not self._stopping:
            try:
                await self._notify_queue.get()
            except asyncio.CancelledError:
                raise
            deadline = loop.time() + self._debounce
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(self._notify_queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
            if self._stopping:
                break
            await self.reload_once()

    async def reload_once(self) -> bool:
        """Read, validate and apply the configuration file. Returns success.

        Transactional in two phases:

        1. Stage — the COMPLETE configuration is validated before anything is
           published, then the apply callback runs. If validation or apply
           fails, NOTHING is published: the previous config stays active and
           consistent, the success timestamp and reload counter do not
           advance, and the failure is recorded as a problem.
        2. Publish — only after every component accepted the new config does
           the atomic swap happen and the success counters advance.

        A bad file rejects the entire update: the last known good config stays
        active, nothing is partially applied, active requests are untouched,
        and the file is never written back. Validation never contacts
        backends, so a temporarily unreachable inference server cannot
        invalidate an otherwise valid config. Recovery happens on the next
        valid change.
        """
        async with self._swap_lock:
            self._status = "reloading"
            try:
                new_config = load_config(self._path)
            except ConfigError as exc:
                self._record_failure(exc)
                return False

            restart = tuple(field for field in RESTART_FIELDS
                            if getattr(self._config, field) != getattr(new_config, field))

            # Phase 1 (stage): run the apply callback BEFORE publishing any
            # state. Components may roll themselves back; either way the
            # reloader only publishes on success.
            if self._on_apply is not None:
                try:
                    result = self._on_apply(new_config)
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:  # noqa: BLE001 - apply must not kill the watcher
                    self._record_apply_failure(exc, restart)
                    return False

            # Phase 2 (publish): atomic swap + counters advance only here.
            self._config = new_config          # atomic swap: one reference assignment
            self._restart_required = restart
            self._problems = []
            self._reloads += 1
            self._last_success = time.time()
            self._status = "valid"
            log.info("[CONFIG] Reloaded %s: %d server(s)",
                     self._path, len(new_config.servers))
            if restart:
                log.info("[CONFIG] Restart required for: %s "
                         "(listeners rebind on restart)", ", ".join(restart))
            return True

    def _record_failure(self, exc: ConfigError) -> None:
        self._failures += 1
        self._last_failure = time.time()
        self._status = "invalid"
        self._problems = [_problem_from_exc(exc)]
        log.error("[CONFIG] Reload failed")
        for problem in self._problems:
            log.error("[ERROR] %s", problem.format())
        if self._ever_applied:
            log.info("[INFO] Previous configuration remains active.")
        log.info("[INFO] Waiting for configuration changes.")

    def _record_apply_failure(self, exc: Exception,
                              restart: tuple[str, ...]) -> None:
        """A VALID config whose runtime apply failed. Nothing was published:
        the previous config stays active, counters do not advance, the
        pending restart-required fields stay explicit, and the next valid
        change recovers normally."""
        self._apply_failures += 1
        self._last_apply_failure = time.time()
        self._status = "apply_failed"
        self._restart_required = restart      # pending changes stay explicit
        self._problems = [ConfigProblem(
            message=f"apply failed: {exc}",
            path=None, line=None, column=None, at=time.time())]
        log.error("[CONFIG] Reload failed (apply)")
        log.error("[ERROR] %s", self._problems[0].format())
        if self._ever_applied:
            log.info("[INFO] Previous configuration remains active.")
        log.info("[INFO] Waiting for configuration changes.")


def _problem_from_exc(exc: ConfigError) -> ConfigProblem:
    """Turn a ConfigError into a problem with property path and line/column
    when they can be recovered. The message never includes raw credentials."""
    message = str(exc)
    path = None
    match = _PATH_RE.match(message)
    if match:
        candidate = match.group(0)
        if candidate in _KNOWN_KEYS or re.fullmatch(r"servers\[\d+\](?:\.\w+)?", candidate):
            path = candidate
    line = column = None
    cause = exc.__cause__
    if isinstance(cause, json.JSONDecodeError):
        line, column = cause.lineno, cause.colno
    return ConfigProblem(message=message, path=path, line=line, column=column,
                         at=time.time())