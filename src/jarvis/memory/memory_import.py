"""Review pasted memories and save approved facts to the local User branch."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..debug import debug_log
from ..utils.redact import scrub_secrets
from .diary_lock import graph_writer
from .graph import (
    BRANCH_USER,
    FIXED_BRANCHES,
    _estimate_tokens,
    _GRAPH_SCHEMA_SQL,
    _notify_graph_mutation,
    normalise_fact,
)

EXPORT_PROMPT: str = (
    "List what you know about me so I can bring it into another assistant. "
    "Write one self-contained fact per line in the third person, starting each "
    'line with "The user". Include only stable facts you already know, such as '
    "my name, work, interests, people in my life, preferences, and how I like "
    "answers. Leave out passwords, keys, payment details and identification "
    "numbers. Invent nothing. Return only the list."
)
MAX_PASTE_CHARS: int = 60_000
MAX_ITEMS: int = 200
# Keep every fact within the 300-character preview used by graph recall.
MAX_ITEM_CHARS: int = 300

_WRITE_TIMEOUT = 0.25
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_UNUSABLE_CHARS = re.compile(r"[\x00-\x08\x0e-\x1b\x7f\ud800-\udfff]")
_FENCE = re.compile(r"(?:`{3,}[^`]*|~{3,}[^~]*)")
_HEADING = re.compile(r"#{1,6}(?:\s|$)")
_UNDERLINE = re.compile(r"(?:=+|-+)")
_LIST_PREFIX = re.compile(r"(?:[-*+•]|\d+[.)]|\(\d+\))\s+")
_REDACTION = re.compile(r"\[REDACTED(?:_[A-Z_]+)?\]")


@dataclass(frozen=True)
class ParsedImport:
    items: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class ImportResult:
    stored: int
    already_known: int


class ImportFailed(RuntimeError):
    """A save failure with a user-facing message free of fact text."""


def _clean_fact(text: str) -> str:
    return " ".join(scrub_secrets(_UNUSABLE_CHARS.sub("", text)).split())


def _has_content(text: str) -> bool:
    return any(char.isalnum() for char in _REDACTION.sub("", text))


def parse_import(text: str) -> ParsedImport:
    """Turn a bounded paste into distinct, redacted lines for review."""
    truncated = len(text) > MAX_PASTE_CHARS
    prefix = text[:MAX_PASTE_CHARS]
    lines = prefix.lstrip("\ufeff").splitlines()
    # A partial line can contain an incomplete credential the scrubber cannot recognise.
    if truncated and prefix[-1] not in _LINE_BREAKS and text[MAX_PASTE_CHARS] not in _LINE_BREAKS:
        if lines:
            lines.pop()

    items = []
    seen = set()
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line or _FENCE.fullmatch(line) or _HEADING.match(line) or _UNDERLINE.fullmatch(line):
            continue
        marker = _LIST_PREFIX.match(line)
        if marker:
            line = line[marker.end():]
            if _HEADING.match(line):
                continue
        elif index + 1 < len(lines) and _UNDERLINE.fullmatch(lines[index + 1].strip()):
            continue

        item = _clean_fact(line)
        if len(item) > MAX_ITEM_CHARS:
            # Keep redaction placeholders intact if the cutoff lands inside one.
            end = MAX_ITEM_CHARS
            for placeholder in _REDACTION.finditer(item):
                if placeholder.start() < end < placeholder.end():
                    end = placeholder.start()
                    break
            item = item[:end].rstrip()
            truncated = True
        key = normalise_fact(item)
        if not _has_content(item) or key in seen:
            continue
        if len(items) == MAX_ITEMS:
            truncated = True
            break
        seen.add(key)
        items.append(item)

    return ParsedImport(tuple(items), truncated)


def _ensure_user_branch(conn: sqlite3.Connection, now: str) -> None:
    """Seed the standard graph on first use within the save transaction."""
    if conn.execute("SELECT 1 FROM memory_nodes WHERE id = ?", (BRANCH_USER,)).fetchone():
        return
    conn.execute(
        """INSERT OR IGNORE INTO memory_nodes
           (id, name, description, created_at, updated_at, last_accessed)
           VALUES ('root', 'Root', 'Top-level memory node containing all knowledge domains.', ?, ?, ?)""",
        (now, now, now),
    )
    conn.executemany(
        """INSERT OR IGNORE INTO memory_nodes
           (id, name, description, parent_id, created_at, updated_at, last_accessed)
           VALUES (?, ?, ?, 'root', ?, ?, ?)""",
        ((node_id, name, description, now, now, now) for node_id, name, description in FIXED_BRANCHES),
    )


def _user_fact_keys(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        """WITH RECURSIVE user_subtree(id) AS (
               SELECT ?
               UNION
               SELECT nodes.id FROM memory_nodes AS nodes
               JOIN user_subtree ON nodes.parent_id = user_subtree.id
           )
           SELECT data FROM memory_nodes JOIN user_subtree USING (id)""",
        (BRANCH_USER,),
    )
    return {normalise_fact(line) for (data,) in rows for line in data.split("\n") if line.strip()}


def _fact_chunks(facts: Sequence[str]) -> Iterator[str]:
    lines = []
    size = 0
    for fact in facts:
        if size + len(fact) > MAX_ITEM_CHARS:
            yield "\n".join(lines)
            lines = []
            size = 0
        size += len(fact) + 1  # Include the separator before the next fact.
        lines.append(fact)
    if lines:
        yield "\n".join(lines)


def _insert_facts(conn: sqlite3.Connection, facts: Sequence[str], now: str) -> list[str]:
    node_ids = []
    parent = BRANCH_USER
    for number, data in enumerate(_fact_chunks(facts), start=1):
        node_id = str(uuid4())
        name = "Imported memories" if number == 1 else f"Imported memories ({number})"
        conn.execute(
            """INSERT INTO memory_nodes
               (id, name, description, data, parent_id, created_at, updated_at,
                last_accessed, data_token_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (node_id, name, "Reviewed personal facts.", data, parent,
             now, now, now, _estimate_tokens(data)),
        )
        if number == 1:
            parent = node_id
        node_ids.append(node_id)
    return node_ids


def store_facts(db_path: str, facts: Sequence[str]) -> ImportResult:
    """Save approved facts as one transaction, with bounded waits for writers."""
    if not facts:
        return ImportResult(0, 0)
    try:
        if not db_path or db_path == ":memory:" or isinstance(facts, str) or len(facts) > MAX_ITEMS:
            raise ValueError
        cleaned = [_clean_fact(fact) for fact in facts]
        if any(len(fact) > MAX_ITEM_CHARS or not _has_content(fact) for fact in cleaned):
            raise ValueError

        path = Path(db_path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with graph_writer(path, None, timeout=_WRITE_TIMEOUT) as acquired:
            if not acquired:
                raise ImportFailed("Memory is busy. Try again in a moment.")
            with closing(sqlite3.connect(path, timeout=_WRITE_TIMEOUT)) as conn, conn:
                # Start inside the script so SQLite keeps schema setup and every insert atomic.
                conn.executescript("PRAGMA foreign_keys = ON;\nBEGIN IMMEDIATE;\n" + _GRAPH_SCHEMA_SQL)
                now = datetime.now(timezone.utc).isoformat()
                _ensure_user_branch(conn, now)
                seen = _user_fact_keys(conn)
                pending = []
                for fact in cleaned:
                    key = normalise_fact(fact)
                    if key not in seen:
                        pending.append(fact)
                        seen.add(key)
                node_ids = _insert_facts(conn, pending, now)
    except (ImportFailed, OSError, sqlite3.Error, ValueError) as exc:
        debug_log(f"Memory import saved 0 of {len(facts)} facts", "memory")
        if isinstance(exc, ImportFailed):
            raise
        raise ImportFailed("Could not save the memories.") from None

    for node_id in node_ids:
        _notify_graph_mutation("create", node_id, BRANCH_USER)
    result = ImportResult(len(pending), len(cleaned) - len(pending))
    debug_log(
        f"Memory import saved {result.stored} facts, {result.already_known} already known",
        "memory",
    )
    return result
