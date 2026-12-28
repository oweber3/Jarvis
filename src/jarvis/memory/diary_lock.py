"""Serialise diary writers independently of the query and SQLite locks."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import threading
import time
from weakref import WeakValueDictionary

from ..debug import debug_log


_memory_locks = WeakValueDictionary()
_registry_lock = threading.Lock()


@contextmanager
def diary_writer(path, owner, timeout=None):
    """Acquire before reading a row, outside any database or dialogue lock.

    The viewer and daemon can run in different processes. A zero-content
    sidecar stays in place so all writers lock the same file. Closing the
    handle (including process exit) releases the lock.
    """
    if not path or path == ":memory:":
        with _registry_lock:
            lock = _memory_locks.setdefault(id(owner), threading.Lock())
        acquired = lock.acquire(timeout=-1 if timeout is None else max(0, timeout))
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
        return

    deadline = None if timeout is None else time.monotonic() + timeout
    with open(str(Path(path).resolve()) + ".diary.lock", "a+b") as handle:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                wait = 0.025 if deadline is None else min(0.025, deadline - time.monotonic())
                if wait <= 0:
                    debug_log("Diary writer lock timed out", "memory")
                    yield False
                    return
                time.sleep(wait)
        yield True
