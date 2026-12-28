"""Exact diary search over a date-filtered set of vectors from one embedding model."""

from __future__ import annotations

import sqlite3
from typing import Sequence

import numpy as np

from ..debug import debug_log

VECTOR_VERSION = 1  # Unit length, little-endian float32.


def normalised(values: Sequence[float]) -> np.ndarray:
    vector = np.asarray(values, dtype="<f4")
    if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
        raise ValueError("Invalid embedding")
    norm = np.linalg.norm(vector)
    if not norm or not np.isfinite(norm):
        raise ValueError("Invalid embedding norm")
    return vector / norm


def store_vector(conn: sqlite3.Connection, summary_id: int, model: str, values: Sequence[float]) -> None:
    vector = normalised(values)
    conn.execute("""
        INSERT OR REPLACE INTO diary_vectors(summary_id, model, dimension, version, vector)
        VALUES (?, ?, ?, ?, ?)
    """, (summary_id, model, vector.size, VECTOR_VERSION, vector.tobytes()))


def nearest(conn: sqlite3.Connection, model: str, values: Sequence[float], start: str, end: str,
            limit: int, *, vss: bool) -> list[tuple[int, float]]:
    """Choose candidates only after applying all restrictions, including for accelerated search."""
    query = normalised(values)
    source = """
        FROM diary_vectors v JOIN conversation_summaries s ON s.id = v.summary_id
        WHERE model = ? AND dimension = ? AND version = ? AND length(vector) = dimension * 4
          AND s.date_utc BETWEEN ? AND ?
    """
    params = (model, query.size, VECTOR_VERSION, start, end)
    if vss:
        try:
            return conn.execute(
                "SELECT summary_id, vss_distance_l2(vector, ?) / 2.0 AS distance " + source
                + " ORDER BY distance, summary_id LIMIT ?", (query.tobytes(), *params, limit)
            ).fetchall()
        except sqlite3.OperationalError:
            debug_log("Vector distance unavailable in sqlite-vss, using local ranking", "memory")

    rows = conn.execute("SELECT summary_id, vector " + source + " ORDER BY summary_id", params).fetchall()
    if not rows:
        return []
    vectors = np.frombuffer(b"".join(row[1] for row in rows), dtype="<f4").reshape(len(rows), query.size)
    from .fast_vector_store import similarities
    scores = similarities(vectors, query)
    indices = np.argsort(-scores, kind="stable")[:limit]
    return [(rows[i][0], 1.0 - float(scores[i])) for i in indices if np.isfinite(scores[i])]
