"""Bounded, read-only retrieval for owner-authorised requests."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime
from heapq import nlargest

import regex

from ..debug import debug_log
from ..reply.cancellation import cancel_scope, current_cancel
from ..utils.redact import scrub_secrets
from ..utils.vector_store import normalised
from .db import keyword_groups
from .graph import GraphMemoryStore, normalise_fact
from .vector_backfill import local_backend, request_warmup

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
        backend = local_backend(cfg)
        if backend is not None:
            vector = backend.embed(query, cfg.embedding_model, timeout_sec=0.75)
            if not vector:
                request_warmup()
            return vector
    except Exception as exc:
        debug_log(f"Local memory embedding unavailable ({type(exc).__name__})", "memory")
    return None


def _facts(path, start, end):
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
        matches.extend((day, line) for line in node.data.splitlines() if line.strip())
    return matches


# Unicode line-break classes for ideographs, Japanese starters and scripts requiring
# dictionary segmentation. Other letters need a word boundary on the corresponding side.
_UNSEGMENTED = regex.compile(r"[\p{lb=ID}\p{lb=CJ}\p{lb=SA}]")
_BREAK = regex.compile(r"\s+|(?<=[\p{lb=ID}\p{lb=CJ}\p{lb=SA}])(?!\p{M})")


def _term_pattern(term):
    left = "" if _UNSEGMENTED.match(term[0]) else r"(?<![\p{L}\p{N}\p{M}])"
    right = "" if _UNSEGMENTED.match(term[-1]) else r"(?![\p{L}\p{N}\p{M}])"
    return regex.compile(left + regex.escape(term) + right, regex.IGNORECASE | regex.FULLCASE)


def _rank(candidates, terms, alternatives):
    """Weight by inverse document frequency across the dated diary candidates and fact lines."""
    patterns = {term: _term_pattern(term) for term in terms}
    counts = Counter()
    matches = []
    for source, day, text, semantic in candidates:
        clean = " ".join(scrub_secrets(text).split())
        positions = {term: hit.start() for term, pattern in patterns.items() if (hit := pattern.search(clean))}
        counts.update(positions.keys())
        if positions or semantic:
            matches.append((source, day, clean, semantic, positions))

    weights = {t: math.log1p((len(candidates) + 1) / (counts[t] + .5)) for t in terms}
    for source, day, clean, semantic, positions in matches:
        # A broad OR search generates candidates only. For each requested topic require
        # its rarest word and at least two words for a multi-word topic.
        score = 0.0
        for topic in alternatives:
            covered = topic.intersection(positions)
            if len(covered) < min(2, len(topic)) or not covered:
                continue
            if max(map(weights.get, covered)) != max(map(weights.get, topic)):
                continue
            if len(topic) == 1:
                word = next(iter(topic))
                if (len(word) < 4 and not _UNSEGMENTED.search(word) and counts[word] >= 4
                        and counts[word] * 2 >= len(candidates)):
                    continue
            score = max(score, sum(weights[t] for t in covered))
        if score or semantic:
            anchor = positions[max(positions, key=weights.get)] if score else None
            yield source, day, clean, anchor, score


def _excerpt(text, centre):
    """Centre the window on the match and move both cuts inwards to word boundaries."""
    if len(text) <= MAX_CHARS:
        return text
    width = MAX_CHARS - 4
    left = min(max(0, centre - width // 2), len(text) - width)
    right = left + width
    if left:
        boundary = _BREAK.search(text, left, centre)
        if boundary:
            left = boundary.end()
    if right < len(text):
        boundaries = list(_BREAK.finditer(text, centre, right))
        if boundaries:
            right = boundaries[-1].start()
    return ("… " if left else "") + text[left:right].strip() + (" …" if right < len(text) else "")


def _semantic_excerpt(text, cfg, vector, deadline):
    """Compare up to six windows locally. Never let a slow second pass consume the search deadline."""
    if len(text) <= MAX_CHARS:
        return text
    width = MAX_CHARS - 4
    count = min(6, math.ceil(len(text) / width))
    best = _excerpt(text, len(text) // 2)
    similarity = -math.inf
    try:
        query = normalised(vector)
        backend = local_backend(cfg)
        for i in range(count):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or backend is None:
                break
            passage = _excerpt(text, width // 2 + (len(text) - width) * i // (count - 1))
            values = backend.embed(passage, cfg.embedding_model, timeout_sec=min(.15, remaining))
            if not values:
                break
            score = float(query @ normalised(values))
            if score > similarity:
                best, similarity = passage, score
    except Exception as exc:
        debug_log(f"Memory passage ranking unavailable ({type(exc).__name__})", "memory")
    return best


def _lookup(db, cfg, query, start, end):
    groups = [[normalise_fact(word) for word in group] for group in keyword_groups(query)]
    terms = list(dict.fromkeys(word for group in groups for word in group))[:8]
    if not terms:
        return []
    alternatives = [set(group).intersection(terms) for group in groups]
    vector = _embedding(cfg, query)
    rows = db.search_hybrid(" OR ".join(terms), json.dumps(vector) if vector else None,
                            model=getattr(cfg, "embedding_model", ""), top_k=50,
                            start=start, end=end, min_similarity=MIN_SIMILARITY)
    candidates = [("diary", row["date"], row["summary"], row["semantic"]) for row in rows]
    candidates.extend(("fact", day, line, False) for day, line in _facts(db.db_path, start, end))
    ranked = list(_rank(candidates, terms, alternatives))
    deadline = time.monotonic() + .6
    results = []
    for kind, limit, key in (("diary", MAX_DIARY, "date"), ("fact", MAX_FACTS, "updated")):
        pool = (item for item in ranked if item[0] == kind)
        # Ties keep the diary's hybrid ranking. Fact lines use the last update day.
        for source, day, text, anchor, _ in nlargest(
                limit, pool, key=lambda item: (item[4], item[1] if kind == "fact" else "")):
            excerpt = (_excerpt(text, anchor) if anchor is not None
                       else _semantic_excerpt(text, cfg, vector, deadline))
            results.append({"source": source, key: day, "text": excerpt})
    return results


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
        except BaseException as exc:
            # Forward Stop (RequestCancelled) to the query thread just like other failures.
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
