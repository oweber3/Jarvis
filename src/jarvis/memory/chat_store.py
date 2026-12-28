"""Web chat storage: projects, chats and their messages, in their own tables of the Jarvis database.

``ChatStore`` follows ``ActivityStore``: it owns its schema and its connection. Messages hold the
redacted text the dialogue memory holds, never what was typed. See ``webchat/webchat.spec.md``.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..debug import debug_log
from .activity_log import UNKNOWN_SOURCE, private_sources as _private_sources

NAME_MAX_CHARS = 80
TITLE_MAX_CHARS = 60
ROLES = ("user", "assistant")
SOURCES = ("typed", "voice", "confirmed")
ATTACHMENT_KINDS = ("image", "text", "screenshot")

# ``list_chats`` filters: every chat, or the chats that belong to no project.
ANY_PROJECT = object()
UNFILED = object()

_ACTIVE_KEY = "active_chat_id"

# Search: the longest query taken, the most chats returned, and the width of a result's snippet.
SEARCH_QUERY_MAX_CHARS = 200
SEARCH_RESULT_LIMIT = 30
SNIPPET_CONTEXT_CHARS = 40

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS chat_projects (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  position   INTEGER NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
  id         TEXT PRIMARY KEY,
  project_id TEXT REFERENCES chat_projects(id) ON DELETE SET NULL,
  title      TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  last_mode  TEXT NOT NULL DEFAULT '',
  last_model TEXT NOT NULL DEFAULT '',
  pinned     INTEGER NOT NULL DEFAULT 0,
  voice_joins INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_chats_project ON chats(project_id);
CREATE INDEX IF NOT EXISTS idx_chats_updated ON chats(updated_at);
CREATE TABLE IF NOT EXISTS chat_messages (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  role    TEXT NOT NULL,
  content TEXT NOT NULL,
  ts      REAL NOT NULL,
  source  TEXT NOT NULL DEFAULT 'typed',
  private INTEGER NOT NULL DEFAULT 0,
  steps   TEXT NOT NULL DEFAULT '',
  attachments TEXT NOT NULL DEFAULT '',
  private_sources TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat ON chat_messages(chat_id, id);
CREATE TABLE IF NOT EXISTS chat_state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    position: int
    created_at: float


@dataclass(frozen=True)
class Chat:
    id: str
    project_id: Optional[str]
    title: str
    created_at: float
    updated_at: float
    last_mode: str
    last_model: str
    pinned: bool = False
    voice_joins: bool = True


@dataclass(frozen=True)
class SearchHit:
    """The newest message of a chat that contains the searched text, with a short excerpt around it."""
    chat_id: str
    message_id: int
    snippet: str
    ts: float


@dataclass(frozen=True)
class MessagePage:
    """A stretch of one chat's messages, oldest first, and whether the chat goes on before and after it."""
    messages: List["Message"]
    has_earlier: bool
    has_later: bool


@dataclass(frozen=True)
class Message:
    id: int
    chat_id: str
    role: str
    content: str
    ts: float
    source: str
    private: bool = False
    # The opt-in sources a private message quoted (tool names such as ``calendar``), sorted; empty when it
    # is not private, ``("unknown",)`` for a message stored before sources were recorded.
    private_sources: Tuple[str, ...] = ()
    # The tool steps taken for this reply, each ``{"tool", "status", "label", "summary"}`` (tools/step_log.py).
    steps: Tuple[Dict[str, Any], ...] = ()
    # Kind and size of what was attached to the message, never its content.
    attachments: Tuple[Dict[str, object], ...] = ()


def _new_id() -> str:
    return secrets.token_hex(8)


def _clean_name(name: str) -> str:
    cleaned = " ".join(str(name).split())
    if not cleaned:
        raise ValueError("a name is required")
    return cleaned[:NAME_MAX_CHARS]


def _title_from(text: str) -> str:
    return " ".join(text.split())[:TITLE_MAX_CHARS]


def _fold(text: object) -> str:
    """Case-insensitive form for any script (SQLite's own LIKE only folds ASCII)."""
    return str(text).casefold()


def _snippet(content: str, query: str) -> str:
    """A one-line excerpt of ``content`` around the first match of ``query``, marked with ellipses when cut."""
    flat = " ".join(content.split())
    at = flat.casefold().find(query.casefold())
    if at < 0:
        at = 0
    start = max(0, at - SNIPPET_CONTEXT_CHARS)
    end = min(len(flat), at + len(query) + SNIPPET_CONTEXT_CHARS)
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _attachment_markers(attachments: Sequence[Dict[str, object]]) -> str:
    """The stored form of a message's attachments: kind and size only, whatever else was passed."""
    markers = []
    for item in attachments:
        kind, size = item.get("kind"), item.get("size")
        if kind not in ATTACHMENT_KINDS or not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError("unknown attachment")
        markers.append({"kind": kind, "size": size})
    return json.dumps(markers) if markers else ""


def _parse_markers(stored: str) -> Tuple[Dict[str, object], ...]:
    try:
        parsed = json.loads(stored) if stored else []
    except ValueError:
        return ()
    return tuple({"kind": item["kind"], "size": item["size"]} for item in parsed
                 if isinstance(item, dict) and item.get("kind") in ATTACHMENT_KINDS
                 and isinstance(item.get("size"), int))


class ChatStore:
    """Projects, chats and messages. Thread-safe: one connection guarded by a re-entrant lock."""

    def __init__(self, db_path: str) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10)
        # Deleted chats are overwritten rather than left readable in free pages.
        self.conn.execute("PRAGMA secure_delete = ON")
        self.conn.execute("PRAGMA foreign_keys = ON")
        with self._lock:
            self.conn.create_function("jarvis_fold", 1, _fold, deterministic=True)
            self.conn.executescript(_SCHEMA_SQL)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        """Bring a database written by an earlier release up to the current schema."""
        chat_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(chats)")}
        if "pinned" not in chat_columns:
            self.conn.execute("ALTER TABLE chats ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            debug_log("web chat database gained the pinned column", "webchat")
        if "voice_joins" not in chat_columns:
            self.conn.execute("ALTER TABLE chats ADD COLUMN voice_joins INTEGER NOT NULL DEFAULT 1")
            debug_log("web chat database gained the voice preference", "webchat")
        message_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(chat_messages)")}
        if "steps" not in message_columns:
            self.conn.execute("ALTER TABLE chat_messages ADD COLUMN steps TEXT NOT NULL DEFAULT ''")
        if "attachments" not in message_columns:
            self.conn.execute("ALTER TABLE chat_messages ADD COLUMN attachments TEXT NOT NULL DEFAULT ''")
        if "private_sources" not in message_columns:
            # Private rows from before sources were recorded quoted an unknown source: never shared.
            self.conn.execute("ALTER TABLE chat_messages ADD COLUMN private_sources TEXT NOT NULL DEFAULT ''")
            marked = self.conn.execute("UPDATE chat_messages SET private_sources = ? WHERE private = 1",
                                       (UNKNOWN_SOURCE,)).rowcount
            debug_log(f"web chat database gained the private_sources column ({marked} private rows unknown)",
                      "webchat")

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    # -- projects ----------------------------------------------------------------------------

    def create_project(self, name: str) -> Project:
        cleaned = _clean_name(name)
        now = time.time()
        with self._lock:
            row = self.conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM chat_projects").fetchone()
            project = Project(_new_id(), cleaned, int(row[0]), now)
            self.conn.execute("INSERT INTO chat_projects(id, name, position, created_at) VALUES (?,?,?,?)",
                              (project.id, project.name, project.position, project.created_at))
            self.conn.commit()
        debug_log("web chat project created", "webchat")
        return project

    def list_projects(self) -> List[Project]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, name, position, created_at FROM chat_projects ORDER BY position, created_at").fetchall()
        return [Project(*r) for r in rows]

    def rename_project(self, project_id: str, name: str) -> bool:
        cleaned = _clean_name(name)
        with self._lock:
            cur = self.conn.execute("UPDATE chat_projects SET name = ? WHERE id = ?", (cleaned, project_id))
            self.conn.commit()
            return cur.rowcount > 0

    def delete_project(self, project_id: str) -> bool:
        """Delete a project; its chats stay and become unfiled."""
        with self._lock:
            cur = self.conn.execute("DELETE FROM chat_projects WHERE id = ?", (project_id,))
            self.conn.commit()
            return cur.rowcount > 0

    # -- chats -------------------------------------------------------------------------------

    def _project_exists(self, project_id: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM chat_projects WHERE id = ?", (project_id,)).fetchone()
        return row is not None

    def create_chat(self, project_id: Optional[str] = None, title: str = "") -> Chat:
        now = time.time()
        with self._lock:
            if project_id is not None and not self._project_exists(project_id):
                raise ValueError("unknown project")
            chat = Chat(_new_id(), project_id, _clean_name(title) if title.strip() else "", now, now, "", "", False)
            self.conn.execute(
                "INSERT INTO chats(id, project_id, title, created_at, updated_at) VALUES (?,?,?,?,?)",
                (chat.id, chat.project_id, chat.title, chat.created_at, chat.updated_at))
            self.conn.commit()
        debug_log("web chat created", "webchat")
        return chat

    _CHAT_COLUMNS = "id, project_id, title, created_at, updated_at, last_mode, last_model, pinned, voice_joins"

    @staticmethod
    def _chat(row) -> Chat:
        return Chat(*row[:7], bool(row[7]), bool(row[8]))

    def get_chat(self, chat_id: str) -> Optional[Chat]:
        with self._lock:
            row = self.conn.execute(f"SELECT {self._CHAT_COLUMNS} FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return self._chat(row) if row else None

    def list_chats(self, project=ANY_PROJECT) -> List[Chat]:
        """Chats, most recently active first: all of them, only the unfiled ones, or one project's."""
        query = f"SELECT {self._CHAT_COLUMNS} FROM chats"
        params: tuple = ()
        if project is UNFILED:
            query += " WHERE project_id IS NULL"
        elif project is not ANY_PROJECT:
            query += " WHERE project_id = ?"
            params = (project,)
        with self._lock:
            rows = self.conn.execute(query + " ORDER BY updated_at DESC, rowid DESC", params).fetchall()
        return [self._chat(r) for r in rows]

    def rename_chat(self, chat_id: str, title: str) -> bool:
        cleaned = _clean_name(title)
        with self._lock:
            cur = self.conn.execute("UPDATE chats SET title = ? WHERE id = ?", (cleaned, chat_id))
            self.conn.commit()
            return cur.rowcount > 0

    def move_chat(self, chat_id: str, project_id: Optional[str]) -> bool:
        """Put a chat in a project, or unfile it with ``None``. False for an unknown chat or project."""
        with self._lock:
            if project_id is not None and not self._project_exists(project_id):
                return False
            cur = self.conn.execute("UPDATE chats SET project_id = ? WHERE id = ?", (project_id, chat_id))
            self.conn.commit()
            return cur.rowcount > 0

    def set_voice_joins(self, chat_id: str, enabled: bool) -> None:
        """Whether new desktop voice exchanges are saved in this chat."""
        with self._lock:
            self.conn.execute("UPDATE chats SET voice_joins = ? WHERE id = ?", (enabled, chat_id))
            self.conn.commit()
        debug_log("web chat voice preference saved", "webchat")

    def set_pinned(self, chat_id: str, pinned: bool) -> bool:
        """Pin or unpin a chat. Does not count as activity, so the chat keeps its place in time."""
        with self._lock:
            cur = self.conn.execute("UPDATE chats SET pinned = ? WHERE id = ?", (1 if pinned else 0, chat_id))
            self.conn.commit()
            return cur.rowcount > 0

    def set_last_model(self, chat_id: str, mode: str, model: str) -> None:
        with self._lock:
            self.conn.execute("UPDATE chats SET last_mode = ?, last_model = ? WHERE id = ?", (mode, model, chat_id))
            self.conn.commit()

    def delete_chat(self, chat_id: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
            if self.get_active_chat_id() == chat_id:
                self.conn.execute("DELETE FROM chat_state WHERE key = ?", (_ACTIVE_KEY,))
            self.conn.commit()
            removed = cur.rowcount > 0
        if removed:
            debug_log("web chat deleted", "webchat")
        return removed

    # -- messages ----------------------------------------------------------------------------

    def append_message(self, chat_id: str, role: str, content: str, *, ts: float, source: str = "typed",
                       private: bool = False, private_sources: Iterable[str] = (),
                       steps: Optional[Sequence[Dict[str, Any]]] = None,
                       attachments: Sequence[Dict[str, object]] = ()) -> Message:
        """Add a message. The first user message titles a chat that has no title yet.

        ``private`` marks a turn that quotes a private source (the activity log, documents, a calendar or email):
        it stays out of the diary and of any context that leaves the PC, also when the chat is opened again,
        unless every one of the ``private_sources`` it quoted (unknown when none is given) is shared. ``steps`` are the tool steps taken
        for an assistant reply. ``attachments`` are recorded as kind
        and size only.
        """
        if role not in ROLES:
            raise ValueError("unknown role")
        if source not in SOURCES:
            raise ValueError("unknown source")
        markers = _attachment_markers(attachments)
        with self._lock:
            chat = self.get_chat(chat_id)
            if chat is None:
                raise ValueError("unknown chat")
            kept = tuple(dict(step) for step in (steps or ()))
            sources = tuple(sorted(_private_sources(private_sources))) if private else ()
            cur = self.conn.execute(
                "INSERT INTO chat_messages(chat_id, role, content, ts, source, private, steps, attachments, "
                "private_sources) VALUES (?,?,?,?,?,?,?,?,?)",
                (chat_id, role, content, ts, source, 1 if private else 0,
                 json.dumps(kept, ensure_ascii=False) if kept else "", markers, ",".join(sources)))
            title = chat.title or (_title_from(content) if role == "user" else "")
            self.conn.execute("UPDATE chats SET updated_at = ?, title = ? WHERE id = ?",
                              (max(ts, time.time()), title, chat_id))
            self.conn.commit()
            return Message(int(cur.lastrowid), chat_id, role, content, ts, source, private, sources, kept,
                           _parse_markers(markers))

    def delete_messages_from(self, chat_id: str, message_id: int) -> int:
        """Remove the message ``message_id`` of a chat and every later one (a Rewind takes them back). Removed rows
        are overwritten (``secure_delete``). When the chat's first message of the owner's goes, the title it gave
        the chat goes with it (a title the owner chose stays), so the next one titles the chat. All or nothing:
        on an error nothing is removed. Returns how many went."""
        with self._lock:
            try:
                first = self.conn.execute(
                    "SELECT id, content FROM chat_messages WHERE chat_id = ? AND role = 'user' ORDER BY id LIMIT 1",
                    (chat_id,)).fetchone()
                cur = self.conn.execute("DELETE FROM chat_messages WHERE chat_id = ? AND id >= ?",
                                        (chat_id, message_id))
                if first is not None and first[0] >= message_id:
                    self.conn.execute("UPDATE chats SET title = '' WHERE id = ? AND title = ?",
                                      (chat_id, _title_from(first[1])))
                self.conn.commit()
            except sqlite3.Error:
                self.conn.rollback()
                raise
        debug_log(f"web chat: {cur.rowcount} messages taken back", "webchat")
        return cur.rowcount

    _MESSAGE_COLUMNS = "id, chat_id, role, content, ts, source, private, steps, attachments, private_sources"

    @staticmethod
    def _steps(raw: str) -> Tuple[Dict[str, Any], ...]:
        try:
            loaded = json.loads(raw) if raw else []
        except ValueError:
            return ()
        return tuple(step for step in loaded if isinstance(step, dict)) if isinstance(loaded, list) else ()

    @classmethod
    def _message(cls, row) -> Message:
        private = bool(row[6])
        sources = tuple(sorted(_private_sources(str(row[9] or "").split(",")))) if private else ()
        return Message(row[0], row[1], row[2], row[3], row[4], row[5], private, sources, cls._steps(row[7]),
                       _parse_markers(row[8]))

    def messages(self, chat_id: str, after_id: int = 0) -> List[Message]:
        with self._lock:
            rows = self.conn.execute(
                f"SELECT {self._MESSAGE_COLUMNS} FROM chat_messages WHERE chat_id = ? AND id > ? ORDER BY id",
                (chat_id, after_id)).fetchall()
        return [self._message(r) for r in rows]

    def messages_page(self, chat_id: str, limit: int, *, before: Optional[int] = None,
                      around: Optional[int] = None) -> MessagePage:
        """At most ``limit`` messages of a chat, oldest first: the newest ones, the ones just before the
        message ``before``, or the stretch around the message ``around`` (it and its neighbours, filled from
        the other side near either end). A long chat is read this way a page at a time."""
        limit = max(1, int(limit))
        columns = self._MESSAGE_COLUMNS
        with self._lock:
            if around is None:
                bound, value = ("AND id < ?", (before,)) if before is not None else ("", ())
                earlier = self.conn.execute(
                    f"SELECT {columns} FROM chat_messages WHERE chat_id = ? {bound} ORDER BY id DESC LIMIT ?",
                    (chat_id, *value, limit + 1)).fetchall()
                later = [] if before is None else self.conn.execute(
                    f"SELECT {columns} FROM chat_messages WHERE chat_id = ? AND id >= ? ORDER BY id LIMIT 1",
                    (chat_id, before)).fetchall()
                kept = earlier[:limit]
                return MessagePage([self._message(r) for r in reversed(kept)], len(earlier) > limit, bool(later))
            earlier = self.conn.execute(
                f"SELECT {columns} FROM chat_messages WHERE chat_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
                (chat_id, around, limit + 1)).fetchall()
            later = self.conn.execute(
                f"SELECT {columns} FROM chat_messages WHERE chat_id = ? AND id >= ? ORDER BY id LIMIT ?",
                (chat_id, around, limit + 1)).fetchall()
        take_later = min(len(later), limit - min(len(earlier), limit // 2))
        take_earlier = min(len(earlier), limit - take_later)
        rows = list(reversed(earlier[:take_earlier])) + later[:take_later]
        return MessagePage([self._message(r) for r in rows], len(earlier) > take_earlier, len(later) > take_later)

    def last_messages(self, chat_id: str, limit: int) -> List[Message]:
        """The newest ``limit`` messages, oldest first."""
        with self._lock:
            rows = self.conn.execute(
                f"SELECT {self._MESSAGE_COLUMNS} FROM chat_messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (chat_id, max(0, limit))).fetchall()
        return [self._message(r) for r in reversed(rows)]

    # -- state -------------------------------------------------------------------------------

    def search_messages(self, query: str, limit: int = SEARCH_RESULT_LIMIT) -> List[SearchHit]:
        """Chats with a message containing ``query`` (plain text, any case), most recently active first.

        One hit per chat, pointing at its newest matching message. The text is bound as a parameter and
        compared as a substring, so ``%``, ``_`` and quotes mean themselves. At most ``limit`` chats.
        """
        needle = " ".join(str(query).split())[:SEARCH_QUERY_MAX_CHARS]
        if not needle:
            return []
        hits: List[SearchHit] = []
        seen: set = set()
        with self._lock:
            rows = self.conn.execute(
                "SELECT m.chat_id, m.id, m.content, m.ts FROM chat_messages m JOIN chats c ON c.id = m.chat_id"
                " WHERE instr(jarvis_fold(m.content), ?) > 0 ORDER BY c.updated_at DESC, c.rowid DESC, m.id DESC",
                (needle.casefold(),))
            for chat_id, message_id, content, ts in rows:
                if chat_id in seen:
                    continue
                seen.add(chat_id)
                hits.append(SearchHit(chat_id, int(message_id), _snippet(content, needle), float(ts)))
                if len(hits) >= max(0, limit):
                    break
        debug_log(f"web chat search found {len(hits)} chats", "webchat")
        return hits

    def get_active_chat_id(self) -> Optional[str]:
        with self._lock:
            row = self.conn.execute("SELECT value FROM chat_state WHERE key = ?", (_ACTIVE_KEY,)).fetchone()
        return row[0] if row else None

    def set_active_chat_id(self, chat_id: Optional[str]) -> None:
        with self._lock:
            if chat_id is None:
                self.conn.execute("DELETE FROM chat_state WHERE key = ?", (_ACTIVE_KEY,))
            else:
                self.conn.execute("INSERT OR REPLACE INTO chat_state(key, value) VALUES (?, ?)", (_ACTIVE_KEY, chat_id))
            self.conn.commit()

    def delete_all(self) -> None:
        """Remove every project, chat and message."""
        with self._lock:
            self.conn.execute("DELETE FROM chat_messages")
            self.conn.execute("DELETE FROM chats")
            self.conn.execute("DELETE FROM chat_projects")
            self.conn.execute("DELETE FROM chat_state")
            self.conn.commit()
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            except sqlite3.Error:
                pass
        debug_log("web chat history deleted", "webchat")
