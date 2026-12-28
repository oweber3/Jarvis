from __future__ import annotations
import json
import sqlite3
import regex
from typing import Sequence, Optional
from pathlib import Path
import threading
from datetime import datetime, timezone
from ..debug import debug_log

_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

-- Structured meals log (optional feature)
CREATE TABLE IF NOT EXISTS meals (
  id            INTEGER PRIMARY KEY,
  ts_utc        TEXT NOT NULL,
  source_app    TEXT NOT NULL,
  description   TEXT NOT NULL,
  calories_kcal REAL,
  protein_g     REAL,
  carbs_g       REAL,
  fat_g         REAL,
  fiber_g       REAL,
  sugar_g       REAL,
  sodium_mg     REAL,
  potassium_mg  REAL,
  micros_json   TEXT,
  confidence    REAL
);

-- Conversation summaries for diary/memory system
CREATE TABLE IF NOT EXISTS conversation_summaries (
  id         INTEGER PRIMARY KEY,
  date_utc   TEXT NOT NULL,  -- YYYY-MM-DD format
  ts_utc     TEXT NOT NULL,  -- When summary was created
  summary    TEXT NOT NULL,  -- Concise summary of the day's conversations
  topics     TEXT,           -- Comma-separated list of main topics discussed
  source_app TEXT NOT NULL,  -- Source app that generated the conversation
  UNIQUE(date_utc, source_app)
);

CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
  summary,
  topics,
  content='conversation_summaries',
  content_rowid='id',
  tokenize='porter'
);

-- Triggers for conversation summaries FTS
CREATE TRIGGER IF NOT EXISTS summaries_ai AFTER INSERT ON conversation_summaries BEGIN
  INSERT INTO summaries_fts(rowid, summary, topics) VALUES (new.id, new.summary, new.topics);
END;
CREATE TRIGGER IF NOT EXISTS summaries_ad AFTER DELETE ON conversation_summaries BEGIN
  INSERT INTO summaries_fts(summaries_fts, rowid, summary, topics) VALUES('delete', old.id, old.summary, old.topics);
END;
CREATE TRIGGER IF NOT EXISTS summaries_au AFTER UPDATE ON conversation_summaries BEGIN
  INSERT INTO summaries_fts(summaries_fts, rowid, summary, topics) VALUES('delete', old.id, old.summary, old.topics);
  INSERT INTO summaries_fts(rowid, summary, topics) VALUES (new.id, new.summary, new.topics);
END;

CREATE TABLE IF NOT EXISTS diary_vectors (
  summary_id INTEGER PRIMARY KEY REFERENCES conversation_summaries(id) ON DELETE CASCADE,
  model TEXT NOT NULL CHECK(length(model) > 0),
  dimension INTEGER NOT NULL CHECK(dimension > 0),
  version INTEGER NOT NULL,
  vector BLOB NOT NULL CHECK(length(vector) = dimension * 4)
);

CREATE TRIGGER IF NOT EXISTS invalidate_diary_vector AFTER UPDATE OF summary, topics ON conversation_summaries
WHEN new.summary IS NOT old.summary OR new.topics IS NOT old.topics BEGIN
  DELETE FROM diary_vectors WHERE summary_id = old.id;
END;
"""

SCHEMA_VERSION = 2

# How long the one-off repair waits for another connection's write lock before postponing.
_REPAIR_BUSY_TIMEOUT_MS = 250

# Include unlabelled on-disk stores for repair and deletion only.
_VECTOR_TABLES = ("diary_vectors", "faiss_vector_store", "python_vector_store", "summary_vec")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def delete_summary_rows(conn: sqlite3.Connection, summary_id: int) -> bool:
    """Delete one diary summary and every stored embedding of it, on any connection to the database.

    The FTS index follows through its delete trigger. A sqlite-vss ``embeddings`` row is removed by
    ``Database.delete_conversation_summary``, the only place that has the extension loaded; here
    its mapping row goes, so it is never matched to a summary again. Returns whether a summary
    was deleted. The caller commits.
    """
    cur = conn.execute("DELETE FROM conversation_summaries WHERE id = ?", (summary_id,))
    for table in _VECTOR_TABLES:
        if _table_exists(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE summary_id = ?", (summary_id,))
    return cur.rowcount > 0


def pending_vectors(conn, model: str, dimension: int | None, limit: int):
    """Rows still missing a compatible embedding, with no cursor held during inference."""
    from ..utils.vector_store import VECTOR_VERSION
    return conn.execute("""
        SELECT s.id, s.summary, s.topics FROM conversation_summaries s
        LEFT JOIN diary_vectors v ON v.summary_id = s.id
        WHERE v.summary_id IS NULL OR v.model != ? OR v.version != ? OR v.dimension != ?
        ORDER BY s.id LIMIT ?
    """, (model, VECTOR_VERSION, dimension, limit)).fetchall()


def store_rebuilt_vector(conn, row, model: str, values: Sequence[float]) -> bool:
    """The text check and write are one statement, including against edits from other connections."""
    from ..utils.vector_store import VECTOR_VERSION, normalised
    vector = normalised(values)
    with conn:
        return bool(conn.execute("""
            INSERT OR REPLACE INTO diary_vectors(summary_id, model, dimension, version, vector)
            SELECT id, ?, ?, ?, ? FROM conversation_summaries
            WHERE id = ? AND summary = ? AND topics IS ?
        """, (model, vector.size, VECTOR_VERSION, vector.tobytes(), *row)).rowcount)


def keyword_groups(raw: str) -> list[list[str]]:
    """Quote every Unicode token. Only an interior FTS OR separates alternatives."""
    tokens = regex.findall(r"[^\W_]+", raw)[:64]
    groups = [[]]
    for index, token in enumerate(tokens):
        if token == "OR" and groups[-1] and index + 1 < len(tokens):
            groups.append([])
        else:
            groups[-1].append(token)
    return groups if tokens else []


def _reciprocal_rank_fusion(vector_rows, fts_rows):
    """Weighted RRF, with equal scores sharing a rank and absent hits scoring zero."""
    scores = {}
    for rows, weight in ((vector_rows, 0.6), (fts_rows, 0.4)):
        previous = None
        rank = 0
        for position, (summary_id, value) in enumerate(sorted(rows, key=lambda row: (row[1], row[0])), 1):
            if previous is None or value != previous:
                rank = position
            previous = value
            scores[summary_id] = scores.get(summary_id, 0.0) + weight / (60 + rank)
    return scores


class Database:
    def __init__(self, db_path: str, sqlite_vss_path: Optional[str] = None) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.is_vss_enabled = False
        
        if sqlite_vss_path:
            try:
                self.conn.enable_load_extension(True)
                self.conn.load_extension(sqlite_vss_path)
                self.is_vss_enabled = True
            except Exception:
                self.is_vss_enabled = False

        self._init_schema()

    @property
    def can_store_embeddings(self) -> bool:
        return True  # The SQLite vector table is part of the diary schema.

    def _init_schema(self) -> None:
        with self._lock:
            cur = self.conn.cursor()
            cur.executescript(_SCHEMA_SQL)
            self.conn.commit()
            self._migrate()

    def _migrate(self) -> None:
        """Bring an existing database up to ``SCHEMA_VERSION`` once. Caller holds the lock.

        A repair that cannot run now (the file is busy, for example) is logged and tried again at
        the next open; the database stays usable meanwhile."""
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        # A busy file postpones the repair quickly instead of holding up start-up.
        busy_timeout_ms = self.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        self.conn.execute(f"PRAGMA busy_timeout = {_REPAIR_BUSY_TIMEOUT_MS}")
        try:
            if version < 1:
                self._repair_index_and_embeddings()
            self.conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            debug_log(f"diary repair postponed: {type(exc).__name__}", "memory")
        finally:
            self.conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")

    def _repair_index_and_embeddings(self) -> None:
        """Rebuild the summaries FTS index from its rows and drop embeddings of IDs no summary has
        (rows replaced rather than updated leave both behind)."""
        self.conn.execute("INSERT INTO summaries_fts(summaries_fts) VALUES('rebuild')")
        removed = 0
        for table in _VECTOR_TABLES:
            if not _table_exists(self.conn, table):
                continue
            if table == "summary_vec" and self.is_vss_enabled:
                self.conn.execute(
                    "DELETE FROM embeddings WHERE rowid IN (SELECT emb_id FROM summary_vec "
                    "WHERE summary_id NOT IN (SELECT id FROM conversation_summaries))")
            cur = self.conn.execute(
                f"DELETE FROM {table} WHERE summary_id NOT IN (SELECT id FROM conversation_summaries)")
            removed += max(cur.rowcount, 0)
        debug_log(f"diary index rebuilt, {removed} orphaned embeddings removed", "memory")

    def _keyword_hits(self, groups: list[list[str]], start: str, end: str, limit: int):
        query = " OR ".join(" ".join(f'"{token}"' for token in group) for group in groups)
        hits = self.conn.execute("""
            SELECT s.id, bm25(summaries_fts) AS score
            FROM summaries_fts JOIN conversation_summaries s ON s.id = summaries_fts.rowid
            WHERE summaries_fts MATCH ? AND s.date_utc BETWEEN ? AND ?
            ORDER BY score, s.id LIMIT ?
        """, (query, start, end, limit)).fetchall()
        # Unicode61 treats whole runs without spaces as one token. Supplement BM25
        # with literal substring matches for scripts where word boundaries are absent.
        if len(hits) < limit and any(not token.isascii() for group in groups for token in group):
            seen = {row[0] for row in hits}
            folded = [[token.casefold() for token in group] for group in groups]
            for sid, summary, topics in self.conn.execute("""
                SELECT id, summary, topics FROM conversation_summaries
                WHERE date_utc BETWEEN ? AND ? ORDER BY id
            """, (start, end)):
                if sid in seen:
                    continue
                text = f"{summary} {topics or ''}".casefold()
                if any(all(word in text for word in group) for group in folded):
                    hits.append((sid, 0.0))
                    if len(hits) == limit:
                        break
        return hits

    def search_hybrid(self, fts_query: str, query_vec_json: Optional[str], top_k: int = 8, *,
                      model: str = "", start: str = "0001-01-01", end: str = "9999-12-31",
                      min_similarity: float | None = None) -> list[dict]:
        """Rank live summaries inside the inclusive calendar range."""
        groups = keyword_groups(fts_query)
        if top_k <= 0:
            return []
        with self._lock:
            limit = max(top_k * 3, 50)
            keywords = self._keyword_hits(groups, start, end, limit) if groups else []
            vectors = []
            if model and query_vec_json is not None and groups:
                from ..utils.vector_store import nearest
                try:
                    vectors = nearest(self.conn, model, json.loads(query_vec_json), start, end,
                                      limit, vss=self.is_vss_enabled)
                    if min_similarity is not None:
                        vectors = [(sid, distance) for sid, distance in vectors if distance <= 1 - min_similarity]
                except (ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
                    debug_log(f"Diary vector search unavailable ({type(exc).__name__})", "memory")
            if vectors:
                scores = _reciprocal_rank_fusion(vectors, keywords)
                ids = sorted(scores, key=lambda sid: (-scores[sid], sid))[:top_k]
            elif groups:
                scores = dict(keywords[:top_k])
                ids = list(scores)
            else:
                ids = [row[0] for row in self.conn.execute("""
                    SELECT id FROM conversation_summaries WHERE date_utc BETWEEN ? AND ?
                    ORDER BY date_utc DESC, id LIMIT ?
                """, (start, end, top_k))]
                scores = dict.fromkeys(ids, 0.0)
            debug_log(f"Diary candidates: {len(vectors)} vector, {len(keywords)} keyword", "memory")
            if not ids:
                return []
            semantic = {sid for sid, _ in vectors}
            placeholders = ",".join("?" for _ in ids)
            rows = self.conn.execute(f"""
                SELECT id, date_utc, summary, topics FROM conversation_summaries
                WHERE id IN ({placeholders}) AND date_utc BETWEEN ? AND ?
            """, (*ids, start, end))
            results = {}
            for sid, day, summary, topics in rows:
                text = f"[{day}] {summary}" + (f" (Topics: {topics})" if topics else "")
                results[sid] = dict(id=sid, score=scores[sid], text=text, result_type="summary",
                                    date=day, summary=summary, semantic=sid in semantic)
            return [results[sid] for sid in ids if sid in results]

    # --- Meals API ---
    def insert_meal(
        self,
        ts_utc: str,
        source_app: str,
        description: str,
        calories_kcal: Optional[float] = None,
        protein_g: Optional[float] = None,
        carbs_g: Optional[float] = None,
        fat_g: Optional[float] = None,
        fiber_g: Optional[float] = None,
        sugar_g: Optional[float] = None,
        sodium_mg: Optional[float] = None,
        potassium_mg: Optional[float] = None,
        micros_json: Optional[str] = None,
        confidence: Optional[float] = None,
    ) -> int:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                """
                INSERT INTO meals(ts_utc, source_app, description, calories_kcal, protein_g, carbs_g, fat_g, fiber_g, sugar_g, sodium_mg, potassium_mg, micros_json, confidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts_utc,
                    source_app,
                    description,
                    calories_kcal,
                    protein_g,
                    carbs_g,
                    fat_g,
                    fiber_g,
                    sugar_g,
                    sodium_mg,
                    potassium_mg,
                    micros_json,
                    confidence,
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def get_meals_between(self, ts_utc_min: str, ts_utc_max: str) -> list[sqlite3.Row]:
        with self._lock:
            cur = self.conn.cursor()
            rows = cur.execute(
                """
                SELECT * FROM meals
                WHERE ts_utc >= ? AND ts_utc <= ?
                ORDER BY ts_utc ASC
                """,
                (ts_utc_min, ts_utc_max),
            ).fetchall()
            return rows

    def delete_meal(self, meal_id: int) -> bool:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("DELETE FROM meals WHERE id = ?", (meal_id,))
            self.conn.commit()
            return cur.rowcount > 0

    # --- Conversation Summaries API ---
    def upsert_conversation_summary(
        self,
        date_utc: str,  # YYYY-MM-DD format
        summary: str,
        topics: Optional[str] = None,
        source_app: str = "jarvis",
        ts_utc: Optional[str] = None,
    ) -> int:
        """Insert or update a conversation summary for a given date. Returns the row's ID.

        An existing row for the date and source keeps its ID, so its FTS entry (through the
        update trigger) stays attached to it. Changed text invalidates the embedding.

        ``ts_utc`` defaults to "now". Maintenance ops that rewrite an
        existing row's content without changing what it represents (e.g.
        the deflection scrub bulk sweep) should pass through the row's
        original ``ts_utc`` so the audit trail is preserved.
        """
        if ts_utc is None:
            ts_utc = datetime.now(timezone.utc).isoformat()
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                """
                INSERT INTO conversation_summaries(date_utc, ts_utc, summary, topics, source_app)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(date_utc, source_app) DO UPDATE SET
                  ts_utc = excluded.ts_utc, summary = excluded.summary, topics = excluded.topics
                """,
                (date_utc, ts_utc, summary, topics, source_app),
            )
            row = cur.execute(
                "SELECT id FROM conversation_summaries WHERE date_utc = ? AND source_app = ?",
                (date_utc, source_app),
            ).fetchone()
            self.conn.commit()
            return int(row["id"])

    def delete_summary_embedding(self, summary_id: int) -> None:
        """Drop an embedding when its source text is no longer current."""
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM diary_vectors WHERE summary_id = ?", (summary_id,))

    def delete_conversation_summary(self, summary_id: int) -> bool:
        """Delete a diary summary together with its FTS entry and its embedding."""
        with self._lock, self.conn:
            if self.is_vss_enabled and _table_exists(self.conn, "summary_vec"):
                self.conn.execute(
                    "DELETE FROM embeddings WHERE rowid IN (SELECT emb_id FROM summary_vec WHERE summary_id = ?)",
                    (summary_id,))
            return delete_summary_rows(self.conn, summary_id)

    def get_conversation_summary(self, date_utc: str, source_app: str = "jarvis") -> Optional[sqlite3.Row]:
        """Get conversation summary for a specific date."""
        with self._lock:
            cur = self.conn.cursor()
            row = cur.execute(
                """
                SELECT * FROM conversation_summaries
                WHERE date_utc = ? AND source_app = ?
                """,
                (date_utc, source_app),
            ).fetchone()
            return row

    def get_recent_conversation_summaries(self, days: int = 7) -> list[sqlite3.Row]:
        """Get conversation summaries from the last N days."""
        from datetime import datetime, timedelta, timezone
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()

        with self._lock:
            cur = self.conn.cursor()
            rows = cur.execute(
                """
                SELECT * FROM conversation_summaries
                WHERE date_utc >= ?
                ORDER BY date_utc DESC
                """,
                (cutoff_date,),
            ).fetchall()
            return rows

    def get_all_conversation_summaries(self) -> list[sqlite3.Row]:
        """Get all conversation summaries, ordered by date ascending (oldest first).

        Used for bulk import into graph memory — processes diary entries
        chronologically so the graph builds up naturally.
        """
        with self._lock:
            cur = self.conn.cursor()
            rows = cur.execute(
                """
                SELECT * FROM conversation_summaries
                ORDER BY date_utc ASC
                """,
            ).fetchall()
            return rows

    def upsert_summary_embedding(self, summary_id: int, vec: Sequence[float], *, model: str) -> None:
        """Store one embedding tagged with the model which produced it."""
        from ..utils.vector_store import store_vector
        with self._lock, self.conn:
            store_vector(self.conn, summary_id, model, vec)

    def close(self) -> None:
        try:
            with self._lock:
                self.conn.close()
        except Exception:
            pass
