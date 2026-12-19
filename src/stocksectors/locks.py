"""Short locks so runs going on at the same time do not overwrite each other (B9).

Fetch, extract, import, approvals and deletes may all run at once (owner's choice,
2026-12-20); only these small sections are serialised:

- :func:`symbol_lock`: one action on the same stock at a time inside this process (upload,
  resume, set-sectors, delete-stock, and each item of an extract or import job).
- :func:`file_lock`: around read-modify-write of a shared file (data/manifest.csv), also
  between the CLI and the web UI. The OS frees it if the process dies.
"""
from __future__ import annotations

import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


_LOCK_OFFSET = 1 << 30   # the locked byte (past the end of the file)


# ------------------------------------------------------------------ per symbol
_symbol_locks: dict[str, threading.RLock] = {}
_symbol_guard = threading.Lock()


@contextmanager
def symbol_lock(symbol: str) -> Iterator[None]:
    """Work on one stock's files and rows; another thread waits for it."""
    key = symbol.strip().upper()
    with _symbol_guard:
        lock = _symbol_locks.setdefault(key, threading.RLock())
    with lock:
        yield


# ------------------------------------------------------------------ OS file locks
class _OsLock:
    """Exclusive, non-reentrant lock on a file (msvcrt on Windows, flock elsewhere)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.f = None

    def try_acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                f.seek(_LOCK_OFFSET)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self.f = f
        return True

    def acquire(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while not self.try_acquire():
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)
        return True

    def release(self) -> None:
        if self.f is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                self.f.seek(_LOCK_OFFSET)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        finally:
            self.f.close()
            self.f = None


@contextmanager
def file_lock(path: Path, timeout: float = 30) -> Iterator[None]:
    """Hold <path>.lock while reading and rewriting <path>."""
    lock = _OsLock(path.with_name(path.name + ".lock"))
    if not lock.acquire(timeout):
        raise TimeoutError(f"{path.name} is locked by another run for over {timeout:.0f} s")
    try:
        yield
    finally:
        lock.release()
