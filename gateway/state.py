"""Gateway-managed persistent runtime preferences (gateway.state.json).

P1.7 follow-up (owner decision, 21 December 2026): the **Allow public
monitoring** toggle lives OUTSIDE gateway.json — the gateway never writes
the owner config — in a separate file stored beside the active config:

    gateway.json        owner-managed gateway configuration (read-only here)
    gateway.state.json  gateway-managed persistent runtime preferences

Rules (owner requirement):

- Loaded ONCE at startup into gateway-wide memory; every listener and
  browser session shares the same ``RuntimeState`` instance.
- Strict boolean validation; a missing, invalid, corrupted or unreadable
  file fails CLOSED (disabled) with an actionable warning logged locally.
- Atomic replacement from a temporary file in the same directory,
  serialised under a lock; permissions of an existing file are preserved.
- Enabling persists FIRST: public monitoring is never enabled when the
  write fails. Disabling revokes immediately and only then reports a
  warning when the change could not be saved.
- No credentials, keys or other sensitive data ever enters the file.

No file watchers, polling or background tasks: the state is read once,
held in memory, and written only when the authenticated owner changes
the toggle. The file is never read per HTTP request.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import tempfile
import threading

log = logging.getLogger("gateway.state")

#: The runtime-preferences file, stored beside the active gateway.json.
STATE_FILENAME = "gateway.state.json"

#: The only setting the file carries. The state management API exposes
#: exactly this setting — never arbitrary file or configuration writes.
ALLOW_PUBLIC_MONITORING = "allow_public_monitoring"

#: Temporary-file naming for atomic replacement (both .gitignore'd).
_TMP_PREFIX = ".gateway-state-"
_TMP_SUFFIX = ".tmp"


def state_path_for(config_path: str) -> str:
    """The gateway.state.json path beside ``config_path``.

    An empty config path yields an empty string: the runtime state then
    stays in memory only (unit tests and harnesses without a config file
    never touch the disk).
    """
    if not config_path:
        return ""
    directory = os.path.dirname(os.path.abspath(config_path)) or "."
    return os.path.join(directory, STATE_FILENAME)


def _parse_state(data) -> tuple[bool, str | None]:
    """Strict schema validation: a JSON object whose known setting is a
    real boolean. ``"true"``, ``1``, ``null`` and a missing key all fail
    closed; unknown extra keys are ignored (forward compatibility)."""
    if not isinstance(data, dict):
        return False, (f"invalid schema: expected a JSON object, "
                       f"got {type(data).__name__}")
    if ALLOW_PUBLIC_MONITORING not in data:
        return False, f"invalid schema: missing '{ALLOW_PUBLIC_MONITORING}'"
    value = data[ALLOW_PUBLIC_MONITORING]
    if not isinstance(value, bool):
        return False, (f"invalid schema: '{ALLOW_PUBLIC_MONITORING}' must be "
                       f"true or false, got {type(value).__name__}")
    return value, None


class RuntimeState:
    """Gateway-wide runtime preferences, held in memory and persisted in
    ``gateway.state.json`` (module docstring above).

    One instance per gateway process: ``run()`` loads it once and both
    listeners share it, so every browser session and visitor sees the
    same state. ``load`` never raises — every failure mode fails closed
    to disabled and logs an actionable warning locally (the raw path and
    diagnostics stay out of every public surface).
    """

    __slots__ = ("_path", "_lock", "allow_public_monitoring", "load_problem")

    def __init__(self, path: str = "") -> None:
        self._path = path
        self._lock = threading.Lock()
        self.allow_public_monitoring = False
        #: Private diagnostic for the last load failure (never published;
        #: also visible to tests and the local log).
        self.load_problem: str | None = None

    # -- startup ------------------------------------------------------------

    def load(self) -> None:
        """Read the state file once. Never raises; fails closed.

        A missing file is the normal first-run state: disabled, silently.
        Invalid, corrupted or unreadable files log an actionable warning
        and stay disabled.
        """
        with self._lock:
            self.load_problem = None
            value = False
            problem: str | None = None
            if not self._path:
                return                       # memory-only (tests/harnesses)
            try:
                with open(self._path, "rb") as fh:
                    raw = fh.read()
            except FileNotFoundError:
                return                       # missing -> disabled, no warning
            except OSError as exc:
                problem = f"cannot read {self._path}: {exc}"
            else:
                try:
                    data = json.loads(raw.decode("utf-8-sig"))
                except (ValueError, UnicodeDecodeError) as exc:
                    problem = f"cannot parse {self._path}: {exc}"
                else:
                    value, problem = _parse_state(data)
            self.allow_public_monitoring = value
            self.load_problem = problem
            if problem:
                log.warning("runtime state: %s - public monitoring disabled",
                            problem)

    # -- owner changes -------------------------------------------------------

    def update(self, value: bool) -> tuple[bool, str | None]:
        """Apply an authenticated-owner change. Returns ``(saved, warning)``.

        Enabling persists FIRST: the runtime value only flips when the
        write succeeds, so public monitoring is never enabled while
        persistence fails. Disabling revokes immediately (even when the
        write fails) and then reports the warning. Concurrent updates
        serialise under the lock, so the runtime value and the file can
        never disagree mid-write.
        """
        if not isinstance(value, bool):
            raise TypeError("value must be a bool")
        with self._lock:
            if not self._path:
                self.allow_public_monitoring = value
                return True, None            # memory-only (tests/harnesses)
            if value:
                try:
                    self._persist(value)
                except OSError as exc:
                    return False, (f"could not save {self._path}: {exc} - "
                                   "public monitoring stays disabled")
                self.allow_public_monitoring = True
                return True, None
            # Disabling: revoke first so access stops immediately, persist
            # second; a failed write warns but never restores access.
            self.allow_public_monitoring = False
            try:
                self._persist(value)
            except OSError as exc:
                return False, (f"public monitoring revoked, but {self._path} "
                               f"could not be updated: {exc}")
            return True, None

    async def update_async(self, value: bool) -> tuple[bool, str | None]:
        """``update`` off the event loop (the write is one small file)."""
        return await asyncio.to_thread(self.update, value)

    def public_warning(self, warning: str | None) -> str | None:
        """The write warning with the filesystem path replaced by the state
        file name (security review, 24 December 2026).

        The HTTP surface never carries a path: the detailed warning with the
        full path stays in the server-side log (the caller logs it) and is
        available to the local CLI. In-memory states (no path) pass through
        unchanged."""
        if not warning or not self._path:
            return warning
        return warning.replace(self._path, STATE_FILENAME)

    # -- persistence ----------------------------------------------------------

    def _persist(self, value: bool) -> None:
        """Atomically replace the state file from the same directory.

        Mirrors the config writer's rules (``cli._atomic_write``): flush +
        fsync before the replace, a read-only target gets its write bit
        for the replace and the original mode is restored afterwards,
        and any failure leaves the previous file untouched with the
        temporary file removed. Raises ``OSError`` on failure.
        """
        raw = (json.dumps({ALLOW_PUBLIC_MONITORING: value}, indent=2)
               + "\n").encode("utf-8")
        directory = os.path.dirname(os.path.abspath(self._path)) or "."
        original_mode = None
        try:
            original_mode = stat.S_IMODE(os.stat(self._path).st_mode)
        except OSError:
            original_mode = None             # first write: default mode
        fd, tmp = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX,
                                   dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            if original_mode is not None and not (original_mode & 0o200):
                try:
                    os.chmod(self._path, original_mode | stat.S_IWUSR)
                except OSError:
                    pass
            os.replace(tmp, self._path)
            if original_mode is not None:
                try:
                    os.chmod(self._path, original_mode)   # permissions kept
                except OSError:
                    pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise