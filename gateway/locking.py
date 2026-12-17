"""Cross-platform machine-wide single-instance enforcement and config write locks.

Both locks use native OS file locking through the standard library only:

- Windows: ``msvcrt.locking`` with ``LK_NBLCK`` on a fixed byte range of a
  lock file initialized with at least one byte.
- Linux/macOS: ``fcntl.flock`` with ``LOCK_EX | LOCK_NB``.

Design rules (plan + CLI spec):

- The lock location is machine-wide and deterministic per platform, so no
  working directory, config path or account can bypass it, and there is never
  a silent fallback to an alternative path that could allow duplicates:
  - Windows: ``%ProgramData%\\Strata-Gateway\\gateway.lock``
  - POSIX:   ``/tmp/strata-gateway.lock``
- Ownership is decided by a live native lock attempt, never by the mere
  existence of the lock file; the lock file is never deleted or replaced
  during normal operation.
- The OS releases a lock when the owning process terminates (including a
  crash), so abandoned locks need no cleanup: a stale lock file is handled
  simply by attempting native acquisition.
- Exactly one descriptor stays open for the whole server run; it is marked
  non-inheritable (PEP 446) so child processes cannot keep the lock alive.
- No polling, no process scanning, no PID files, no port-based synchronization.

Errors are explicit: anything other than "another process holds the lock"
raises :class:`LockError` so callers can report and exit safely instead of
falling back to a weaker mechanism.
"""
from __future__ import annotations

import os
import subprocess
import sys

if sys.platform == "win32":
    import msvcrt
else:  # Linux, macOS
    import fcntl

__all__ = ["LockError", "FileLock", "SingleInstanceLock", "ConfigWriteLock",
           "machine_lock_path"]


class LockError(Exception):
    """The lock could not be established for a reason other than 'held by
    another process' (permissions, filesystem, or the locking mechanism
    itself). Callers must report it and exit safely — never fall back."""


def machine_lock_path() -> str:
    """Machine-wide single-instance lock path. Deterministic per machine."""
    if sys.platform == "win32":
        base = os.environ.get("ProgramData") or r"C:\ProgramData"
        return os.path.join(base, "Strata-Gateway", "gateway.lock")
    # /tmp is world-writable and shared by every account on the machine.
    return "/tmp/strata-gateway.lock"


def _open_lock_file(path: str) -> int:
    """Open (creating if needed) the lock file; return a non-inheritable fd.

    Raises LockError on permission or filesystem problems so callers fail
    safely instead of silently using another path.
    """
    parent = os.path.dirname(path)
    created_dir = False
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
            created_dir = True
        except PermissionError as exc:
            raise LockError(
                f"cannot create the lock directory {parent}: {exc}. "
                f"Grant this account write access (or run once elevated) "
                f"and retry.") from exc
        except OSError as exc:
            raise LockError(f"cannot create the lock directory {parent}: {exc}") from exc

    existed = os.path.exists(path)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except PermissionError as exc:
        raise LockError(
            f"cannot open the lock file {path}: {exc}. "
            f"Grant this account read/write access and retry.") from exc
    except OSError as exc:
        raise LockError(f"cannot open the lock file {path}: {exc}") from exc

    # PEP 446 already makes fds non-inheritable; be explicit so child
    # processes can never inherit the descriptor (and thus the lock).
    os.set_inheritable(fd, False)

    try:
        if os.fstat(fd).st_size == 0:
            # Windows locks a fixed byte range; the file needs >= 1 byte.
            os.write(fd, b"\0")
    except OSError as exc:
        os.close(fd)
        raise LockError(f"cannot initialize the lock file {path}: {exc}") from exc

    if sys.platform != "win32":
        # Other authorized OS accounts must be able to open the lock file.
        try:
            os.fchmod(fd, 0o666)
        except OSError:
            pass
    elif created_dir or not existed:
        # Best effort: let every authenticated account (SYSTEM and regular
        # users alike) read/write the lock directory's contents. Failure is
        # not fatal — a real permission problem surfaces on open/lock below.
        try:
            subprocess.run(
                ["icacls", parent, "/grant", "*S-1-5-11:(OI)(CI)M", "/q"],
                capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    return fd


def _try_lock(fd: int) -> bool:
    """Non-blocking native lock attempt on byte 0. True if we now hold it."""
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """One OS-level advisory lock, held through a single open descriptor.

    Usage::

        lock = FileLock(path)
        if lock.acquire():          # False => another process holds it
            try:
                ...
            finally:
                lock.release()

    Or as a context manager (raises LockError when the lock is busy)::

        with FileLock(path):
            ...
    """

    def __init__(self, path: str):
        self.path = path
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        """True while this instance holds the lock."""
        return self._fd is not None

    def acquire(self) -> bool:
        """Try to acquire without blocking.

        Returns True when this process now holds the lock, False when another
        process holds it. Raises LockError on permission/filesystem/locking
        errors — never a silent fallback to another path.
        """
        if self._fd is not None:
            return True
        fd = _open_lock_file(self.path)
        try:
            if not _try_lock(fd):
                os.close(fd)
                return False
            # Guard against a lock file that was deleted and recreated under
            # us (e.g. /tmp cleanup): the path may point at a different inode
            # than the one we locked. Verify, and retry once on the new file.
            try:
                same = os.stat(self.path) == os.fstat(fd)
            except OSError:
                same = False
            if not same:
                _unlock(fd)
                os.close(fd)
                fd = _open_lock_file(self.path)
                if not _try_lock(fd):
                    os.close(fd)
                    return False
            self._fd = fd
            return True
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def release(self) -> None:
        """Release the lock and close the descriptor (idempotent)."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def __del__(self):
        # Safety net: closing the descriptor releases the OS lock even if
        # release() was forgotten, so a stray FileLock never leaks the fd.
        fd = getattr(self, "_fd", None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            self._fd = None

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise LockError(f"lock is held by another process: {self.path}")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False


class SingleInstanceLock(FileLock):
    """Machine-wide Strata Gateway server-instance lock.

    One instance per machine regardless of config path, working directory
    or account. Acquire it BEFORE initializing gateway components or starting
    the setup wizard; administrative CLI commands never take it.
    """

    def __init__(self):
        super().__init__(machine_lock_path())

    @classmethod
    def is_running(cls) -> bool:
        """True when some process currently holds the machine lock.

        Probes with a temporary descriptor and releases it immediately; the
        lock file's existence alone never decides ownership.
        """
        probe = _open_lock_file(machine_lock_path())
        try:
            return not _try_lock(probe)
        finally:
            os.close(probe)


class ConfigWriteLock(FileLock):
    """Short-lived lock coordinating configuration writes for one file.

    Independent of the server instance lock: administrative CLI processes
    take it only while persisting a change, never while waiting for user
    input. Reuses the same cross-platform file-locking mechanism.
    """

    def __init__(self, config_path: str):
        super().__init__(config_path + ".lock")