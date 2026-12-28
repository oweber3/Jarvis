"""Bounded, read-only retrieval for owner-authorised requests."""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime
from heapq import nlargest
from urllib.parse import urlsplit

from ..debug import debug_log
from ..llm import get_embedding_backend
from ..reply.cancellation import cancel_scope, current_cancel
from ..utils.local_guard import is_loopback_host
from ..utils.redact import redact
from .db import keyword_groups
from .graph import GraphMemoryStore, normalise_fact

MAX_DIARY = 3
MAX_FACTS = 2
MAX_CHARS = 480
# Do not disclose arbitrary nearest neighbours when nothing resembles the query.
MIN_SIMILARITY = 0.70
_SEARCH_SLOT = threading.BoundedSemaphore(1)


def _embedding(cfg, query: str):
    if not getattr(cfg, "embedding_model", ""):
        return None
    try:
        backend = get_embedding_backend(cfg)
        address = urlsplit(backend.base_url)
        if address.scheme in ("http", "https") and is_loopback_host(address.hostname):
            return backend.embed(query, cfg.embedding_model, timeout_sec=0.75)
    except Exception as exc:
        debug_log(f"Local memory embedding unavailable ({type(exc).__name__})", "memory")
    return None


def _facts(path, terms, start, end):
    """Read the lines without touching node access counts or the graph ranking."""
    if path == ":memory:":
        return []
    try:
        with closing(GraphMemoryStore(path, read_only=True)) as graph:
            nodes = graph.get_all_nodes()
    except sqlite3.Error as exc:
        debug_log(f"Memory graph unavailable ({type(exc).__name__})", "memory")
        return []
    matches = []
    for node in nodes:
        if node.id == "root" or not node.data:
            continue
        try:
            day = datetime.fromisoformat(node.updated_at).astimezone().date().isoformat()
        except (ValueError, TypeError, OverflowError):
            continue
        if not start <= day <= end:
            continue
        for line in node.data.splitlines():
            folded = normalise_fact(line)
            score = sum(term in folded for term in terms)
            if score:
                matches.append((score, day, line))
    return [{"source": "fact", "updated": day, "text": redact(line, MAX_CHARS)}
            for _, day, line in nlargest(MAX_FACTS, matches)]


def _lookup(db, cfg, query, start, end):
    terms = list(dict.fromkeys(normalise_fact(word) for group in keyword_groups(query) for word in group))[:8]
    if not terms:
        return []
    vector = _embedding(cfg, query)
    rows = db.search_hybrid(" OR ".join(terms), json.dumps(vector) if vector else None,
                            model=getattr(cfg, "embedding_model", ""), top_k=MAX_DIARY,
                            start=start, end=end, min_similarity=MIN_SIMILARITY)
    diary = [{"source": "diary", "date": row["date"], "text": redact(row["summary"], MAX_CHARS)}
             for row in rows]
    return diary + _facts(db.db_path, terms, start, end)


def search(db, cfg, query: str, start: str, end: str, timeout: float) -> list[dict]:
    """Bound the whole read, including database contention. A stuck read cannot spawn a queue."""
    if not _SEARCH_SLOT.acquire(blocking=False):
        raise TimeoutError
    result = Future()
    cancel = current_cancel() or threading.Event()

    def read():
        try:
            # The cancellable embedding transport uses direct connections and refuses redirects.
            with cancel_scope(cancel):
                hits = _lookup(db, cfg, query, start, end)
        except Exception as exc:
            _SEARCH_SLOT.release()
            result.set_exception(exc)
        else:
            _SEARCH_SLOT.release()
            result.set_result(hits)

    try:
        threading.Thread(target=read, name="memory-search", daemon=True).start()
    except RuntimeError:
        _SEARCH_SLOT.release()
        raise
    return result.result(timeout)
