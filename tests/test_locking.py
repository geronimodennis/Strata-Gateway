"""Single-instance and config-write locking behaviour.

Covers the locking spec:
- machine-wide, deterministic lock path; ownership decided by a live native
  lock attempt, never by the file's existence (stale files are handled);
- duplicates are detected across processes AND within one process;
- child processes cannot inherit the descriptor (and thus the lock);
- the OS releases the lock when the owning process dies (crash recovery,
  no PID files, no cleanup step);
- ConfigWriteLock serializes writes per config file and is independent of
  the instance lock;
- any non-"held by another process" failure raises LockError — callers
  report and exit, never fall back to a weaker mechanism;
- the CLI entry point refuses a second instance before loading config
  (exit 3), still reports config errors (exit 2) when the lock is free.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from gateway import locking
from gateway.locking import (ConfigWriteLock, FileLock, LockError,
                             SingleInstanceLock, machine_lock_path)


@pytest.fixture
def machine_lock(tmp_path, monkeypatch):
    """Redirect the machine-wide lock path into tmp_path."""
    path = tmp_path / "gateway.lock"
    monkeypatch.setattr(locking, "machine_lock_path", lambda: str(path))
    return str(path)


def _holder_script(lock_path: str) -> str:
    """A child script that acquires the lock and reports it, then waits."""
    return (
        "import sys, time\n"
        f"sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r})\n"
        "from gateway.locking import FileLock\n"
        f"lock = FileLock({lock_path!r})\n"
        "assert lock.acquire()\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )


def _spawn_holder(lock_path: str) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", _holder_script(lock_path)],
                            stdout=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip()
    assert line == "held", proc.stdout.read() + proc.stderr.read()
    return proc


# ---------------------------------------------------------------------------
# Core semantics
# ---------------------------------------------------------------------------

def test_first_acquire_succeeds_duplicate_conflicts(tmp_path):
    path = str(tmp_path / "gw.lock")
    first = FileLock(path)
    assert first.acquire() is True
    assert first.held
    second = FileLock(path)
    assert second.acquire() is False          # duplicate detected
    assert not second.held
    first.release()
    assert not first.held
    assert FileLock(path).acquire() is True   # reusable after release


def test_single_instance_same_process_duplicate(machine_lock):
    lock = SingleInstanceLock()
    assert lock.acquire() is True
    assert SingleInstanceLock().acquire() is False
    lock.release()
    assert SingleInstanceLock.is_running() is False


def test_cross_process_conflict(machine_lock):
    proc = _spawn_holder(machine_lock)
    try:
        probe = SingleInstanceLock()
        assert probe.acquire() is False
        assert SingleInstanceLock.is_running() is True
    finally:
        proc.kill()
        proc.wait()


def test_lock_released_after_owner_process_death(machine_lock):
    """Crash recovery: killing the holder releases the lock automatically."""
    assert SingleInstanceLock().acquire() is True      # baseline free
    SingleInstanceLock().release()
    proc = _spawn_holder(machine_lock)
    assert SingleInstanceLock().acquire() is False
    proc.kill()
    proc.wait()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not SingleInstanceLock.is_running():
            break
        time.sleep(0.05)
    assert not SingleInstanceLock.is_running(), "lock survived a crash"
    probe = SingleInstanceLock()
    assert probe.acquire() is True
    probe.release()


def test_descriptor_is_not_inheritable(machine_lock):
    """Children cannot keep the lock alive through an inherited descriptor."""
    lock = SingleInstanceLock()
    assert lock.acquire() is True
    assert os.get_inheritable(lock._fd) is False
    lock.release()


def test_stale_lock_file_does_not_decide_ownership(tmp_path):
    """A leftover lock file (existence alone) must not block acquisition."""
    path = tmp_path / "gw.lock"
    path.write_text("stale", encoding="utf-8")
    lock = FileLock(str(path))
    assert lock.acquire() is True          # file exists, nobody holds it
    assert FileLock(str(path)).acquire() is False   # but now it is held
    lock.release()


def test_is_running_tracks_the_holder(machine_lock):
    holder = SingleInstanceLock()
    assert holder.acquire() is True
    assert SingleInstanceLock.is_running() is True
    holder.release()
    assert SingleInstanceLock.is_running() is False


def test_busy_context_manager_raises_lock_error(tmp_path):
    path = str(tmp_path / "gw.lock")
    held = FileLock(path)
    held.acquire()
    try:
        with pytest.raises(LockError):
            with FileLock(path):
                pass
    finally:
        held.release()


def test_lock_error_when_lock_directory_unusable(tmp_path):
    """A permission/filesystem failure raises LockError — no silent fallback."""
    blocker = tmp_path / "blocker"
    blocker.write_text("I am a file, not a directory", encoding="utf-8")
    with pytest.raises(LockError):
        FileLock(str(blocker / "gw.lock")).acquire()


# ---------------------------------------------------------------------------
# Config write coordination
# ---------------------------------------------------------------------------

def test_config_write_lock_is_per_file_and_independent_of_instance(machine_lock):
    base = os.path.dirname(machine_lock)
    cfg_a = os.path.join(base, "a.json")
    cfg_b = cfg_a + ".other"

    w1 = ConfigWriteLock(cfg_a)
    assert w1.acquire() is True
    assert ConfigWriteLock(cfg_a).acquire() is False   # same file: conflict
    w2 = ConfigWriteLock(cfg_b)
    assert w2.acquire() is True                        # other file: free
    w1.release()
    w2.release()

    # The instance lock is unaffected by config-write locks.
    inst = SingleInstanceLock()
    assert inst.acquire() is True
    inst.release()


def test_config_write_lock_context_manager(tmp_path):
    cfg = str(tmp_path / "cfg.json")
    with ConfigWriteLock(cfg):
        assert ConfigWriteLock(cfg).acquire() is False
    assert ConfigWriteLock(cfg).acquire() is True      # released on exit


# ---------------------------------------------------------------------------
# CLI integration: exit codes and ordering
# ---------------------------------------------------------------------------

def test_cli_rejects_second_instance_before_loading_config(machine_lock, tmp_path):
    """While an instance holds the lock, main() exits 3 even when the config
    file does not exist — proving the lock is taken before config loading."""
    from gateway.__main__ import main

    held = SingleInstanceLock()
    held.acquire()
    try:
        assert main(["--config", str(tmp_path / "missing.json")]) == 3
    finally:
        held.release()


def test_cli_reports_config_error_when_lock_is_free(machine_lock, tmp_path):
    """With the lock free, a bad config still exits 2 (not 3)."""
    from gateway.__main__ import main

    assert main(["--config", str(tmp_path / "missing.json")]) == 2