"""Separate diary and graph writers from each other and from the query and SQLite locks."""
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


def current_diary_row(db, saved):
    """Check the committed version under the graph lock before starting extraction.

    SQLite can reuse a deleted row ID. Maintenance can preserve a timestamp
    when cleaning the text, so compare both the version and the content.
    """
    if saved is None:
        return False
    current = db.get_conversation_summary(saved["date_utc"], saved["source_app"])
    return current is not None and all(current[key] == saved[key] for key in ("id", "ts_utc", "summary"))


def diary_writer(path, owner, timeout=None):
    return _writer(path, owner, "diary", timeout)


def graph_writer(path, owner, timeout=None):
    return _writer(path, owner, "graph", timeout)


@contextmanager
def _writer(path, owner, kind, timeout):
    """Acquire before reading a row, outside any database or dialogue lock.

    The viewer and daemon can run in different processes. A zero-content
    sidecar stays in place so all writers lock the same file. Closing the
    handle (including process exit) releases the lock.
    """
    if not path or path == ":memory:":
        with _registry_lock:
            lock = _memory_locks.setdefault((kind, id(owner)), threading.Lock())
        acquired = lock.acquire(timeout=-1 if timeout is None else max(0, timeout))
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
        return

    deadline = None if timeout is None else time.monotonic() + timeout
    with open(str(Path(path).resolve()) + f".{kind}.lock", "a+b") as handle:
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
                    debug_log(f"{kind} writer lock timed out", "memory")
                    yield False
                    return
                time.sleep(wait)
        yield True
