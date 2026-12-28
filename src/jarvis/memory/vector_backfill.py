"""Idle, resumable repair of the local diary's embedding index."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from ..debug import debug_log
from ..llm import get_embedding_backend
from ..llm.errors import RequestCancelled
from ..utils.local_guard import is_loopback_host
from .db import pending_vectors, store_rebuilt_vector

BATCH_SIZE = 4
IDLE_SECONDS = 5.0
RETRY_SECONDS = 60.0
_WARM_REQUEST = threading.Event()


def request_warmup() -> None:
    """Coalesce cold misses for the daemon's next idle pass."""
    _WARM_REQUEST.set()


def local_backend(cfg):
    backend = get_embedding_backend(cfg)
    address = urlsplit(backend.base_url)
    if address.scheme in ("http", "https") and is_loopback_host(address.hostname):
        return backend
    return None


class _Pause(threading.Event):
    """The direct HTTP transport checks this during inference as well as between rows."""

    def __init__(self, busy):
        super().__init__()
        self.busy = busy

    def is_set(self):
        return super().is_set() or self.busy()


class VectorBackfill:
    def __init__(self, cfg, busy):
        self.cfg = cfg
        self.pause = _Pause(busy)
        self.dimension = None

    def stop(self):
        self.pause.set()

    def _enabled(self):
        from ..bridge import modes
        from ..bridge.settings import memory_shared

        if self.pause.is_set():
            return False
        mode = modes.active_mode()
        if mode == modes.LOCAL or memory_shared(self.cfg, mode):
            return True
        self.dimension = None
        return False

    def run_batch(self) -> float:
        """Return the delay before trying again. Each committed row is its own checkpoint."""
        from ..reply.cancellation import cancel_scope

        if not self._enabled():
            return IDLE_SECONDS
        try:
            # Own the connection so shutdown never waits for a model or a database lock.
            uri = Path(self.cfg.db_path).resolve().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as conn, cancel_scope(self.pause):
                return self._repair(conn)
        except RequestCancelled:
            return IDLE_SECONDS
        except Exception as exc:
            if self.pause.is_set():
                return IDLE_SECONDS
            debug_log(f"Diary embedding repair deferred ({type(exc).__name__})", "memory")
            return RETRY_SECONDS

    def _repair(self, conn):
        model = self.cfg.embedding_model
        if not model or not conn.execute("SELECT 1 FROM conversation_summaries LIMIT 1").fetchone():
            return IDLE_SECONDS
        backend = local_backend(self.cfg)
        if backend is None:
            return RETRY_SECONDS
        if self.dimension is None or _WARM_REQUEST.is_set():
            if (getattr(self.cfg, "low_power_mode", False) and not _WARM_REQUEST.is_set()
                    and not pending_vectors(conn, model, None, 1)):
                return IDLE_SECONDS
            if not self._enabled():
                return IDLE_SECONDS
            # A synthetic probe both warms a cold model and detects size changes under the same name.
            probe = backend.embed("ping", model, timeout_sec=15.0)
            if not probe:
                return IDLE_SECONDS if self.pause.is_set() else RETRY_SECONDS
            self.dimension = len(probe)
            _WARM_REQUEST.clear()

        saved = 0
        for row in pending_vectors(conn, model, self.dimension, BATCH_SIZE):
            if not self._enabled():
                break
            _, summary, topics = row
            vector = backend.embed(f"{summary} {topics or ''}".strip(), model, timeout_sec=15.0)
            if not self._enabled():
                break
            if not vector or len(vector) != self.dimension:
                self.dimension = None
                return RETRY_SECONDS
            saved += store_rebuilt_vector(conn, row, model, vector)
        if saved:
            debug_log(f"Diary embeddings rebuilt: {saved}", "memory")
        return IDLE_SECONDS

    def run(self):
        delay = IDLE_SECONDS
        while not self.pause.wait(delay):
            delay = self.run_batch()


def start(cfg, busy) -> VectorBackfill:
    work = VectorBackfill(cfg, busy)
    if getattr(cfg, "embedding_model", "") and cfg.db_path != ":memory:":
        try:
            threading.Thread(target=work.run, name="diary-vectors", daemon=True).start()
        except RuntimeError:
            debug_log("Diary embedding repair unavailable", "memory")
    return work
