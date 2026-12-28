"""Names the user gave to files and folders, and the question whose answer teaches a new one.

``openPath`` asks which item is meant when a name matches several. ``note_question`` records that, and
``answered`` tells whether an item opened in a later request answers it. Saved names live in their own table of
the Jarvis database; the open question lives in memory only. Nothing here logs a name or a path. See
``saved_places.spec.md``.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
import unicodedata
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, NamedTuple, Optional

from ..debug import debug_log
from ..platform.file_find import name_tokens

NAME_MAX_CHARS = 80
MAX_QUESTIONS = 5
MIN_STEM_CHARS = 4
_clock = time.monotonic

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS saved_places (
  key        TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  path       TEXT NOT NULL,
  volume     TEXT,
  file_id    TEXT,
  updated_at REAL NOT NULL
);
"""


def place_key(name: str) -> str:
    """Two spellings of a name are one when they differ only in case, width or spacing."""
    return ' '.join(unicodedata.normalize('NFKC', str(name)).casefold().split())


# -- where an item is --------------------------------------------------------------------------


def _identity(path: str) -> tuple:
    """``(volume, file id)`` as text (they exceed SQLite's integers), or a pair of ``None``."""
    if sys.platform != 'win32':
        return None, None
    from ..platform.windows.file_identity import identity
    found = identity(path)
    return (str(found.volume), str(found.file_id)) if found else (None, None)


def _moved_to(path: str, volume: Optional[str], file_id: Optional[str]) -> Optional[str]:
    if sys.platform != 'win32' or not (volume and file_id):
        return None
    from ..platform.windows.file_identity import FileIdentity, find
    return find(FileIdentity(int(volume), int(file_id)), os.path.splitdrive(path)[0])


# -- saved names -------------------------------------------------------------------------------


def _has_table(db_path: Any) -> bool:
    """Whether anything was ever saved, without creating a file or a table."""
    if not isinstance(db_path, (str, os.PathLike)) or not os.path.isfile(db_path):
        return False
    with closing(sqlite3.connect(db_path, timeout=2)) as conn:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='saved_places'").fetchone() \
            is not None


def _connect(db_path: Any) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5)
    conn.execute('PRAGMA secure_delete = ON')  # a forgotten name is overwritten, not left in free pages
    return conn


def save(db_path: Any, name: str, path: str) -> bool:
    """Remember that ``name`` means ``path``; returns whether it replaced another path."""
    display = ' '.join(str(name).split())
    key = place_key(display)
    if not key or len(display) > NAME_MAX_CHARS:
        raise ValueError(f'A name of 1 to {NAME_MAX_CHARS} characters is required.')
    volume, file_id = _identity(path)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect(db_path)) as conn, conn:
        conn.execute(_SCHEMA_SQL)
        old = conn.execute('SELECT path FROM saved_places WHERE key = ?', (key,)).fetchone()
        conn.execute('INSERT OR REPLACE INTO saved_places(key, name, path, volume, file_id, updated_at) '
                     'VALUES (?,?,?,?,?,?)', (key, display, path, volume, file_id, time.time()))
    replaced = old is not None and old[0] != path
    debug_log(f'saved place stored (replaced={replaced})', 'places')
    return replaced


def lookup(db_path: Any, name: str) -> Optional[str]:
    """The existing item ``name`` means. An item moved or renamed on its drive is followed. ``None`` when the
    name is not saved or its item cannot be found, so the caller searches and asks as for any other name."""
    if not _has_table(db_path):
        return None
    with closing(_connect(db_path)) as conn:
        row = conn.execute('SELECT path, volume, file_id FROM saved_places WHERE key = ?',
                           (place_key(name),)).fetchone()
        if row is None:
            return None
        path, volume, file_id = row
        current = path if os.path.exists(path) else _moved_to(path, volume, file_id)
        if current is None or not os.path.exists(current):
            debug_log('saved place not found where it was', 'places')
            return None
        # An editor that saves by replacing the file gives it a new identity at the same path.
        fresh = _identity(current)
        if (current, *fresh) != (path, volume, file_id):
            with conn:
                conn.execute('UPDATE saved_places SET path = ?, volume = ?, file_id = ? WHERE key = ?',
                             (current, *fresh, place_key(name)))
            if current != path:
                debug_log('saved place followed to where it moved', 'places')
        return current


def places(db_path: Any) -> List[Dict[str, Any]]:
    """Every saved name with its path and whether something is there, by name."""
    if not _has_table(db_path):
        return []
    with closing(_connect(db_path)) as conn:
        rows = conn.execute('SELECT name, path FROM saved_places ORDER BY key').fetchall()
    return [{'name': name, 'path': path, 'found': os.path.exists(path)} for name, path in rows]


def names(db_path: Any) -> List[str]:
    """Every saved name, without looking at any file."""
    if not _has_table(db_path):
        return []
    with closing(_connect(db_path)) as conn:
        return [row[0] for row in conn.execute('SELECT name FROM saved_places ORDER BY key')]


def forget(db_path: Any, name: str) -> Optional[str]:
    """Forget a name; returns it as it was saved, or ``None`` when there is no such name. The item is untouched."""
    if not _has_table(db_path):
        return None
    with closing(_connect(db_path)) as conn, conn:
        row = conn.execute('SELECT name FROM saved_places WHERE key = ?', (place_key(name),)).fetchone()
        if row is not None:
            conn.execute('DELETE FROM saved_places WHERE key = ?', (place_key(name),))
            debug_log('saved place forgotten', 'places')
    return row[0] if row else None


# -- the open question -------------------------------------------------------------------------


class _Question(NamedTuple):
    name: str
    paths: FrozenSet[str]
    request: Any
    at: float


_lock = threading.Lock()
_questions: List[_Question] = []
_last_opened: Optional[tuple] = None  # (path, when)


def window_sec(cfg: Any) -> float:
    """How long a question or an opened item stays answerable: the conversation's own window."""
    return float(getattr(cfg, 'dialogue_memory_timeout', 300) or 300)


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def reset() -> None:
    """Forget the open questions and the last opened item (not the saved names)."""
    global _last_opened
    with _lock:
        _questions.clear()
        _last_opened = None


def note_question(name: str, paths: Iterable[str], request: Any) -> None:
    """``name`` matched all of ``paths`` in ``request``, so the user is asked which one is meant."""
    if request is None:
        return
    question = _Question(' '.join(name.split()), frozenset(map(_path_key, paths)), request, _clock())
    with _lock:
        kept = [q for q in _questions if place_key(q.name) != place_key(name)]
        _questions[:] = [question, *kept][:MAX_QUESTIONS]


def answered(path: str, request: Any, max_age_sec: float) -> Optional[str]:
    """The name ``path`` was chosen for, when opening it in ``request`` answers an earlier question.

    A choice within the request that raised the question was the model's own, not the user's. The question stays
    open, so opening another of its items corrects the answer."""
    if request is None:
        return None
    now, key = _clock(), _path_key(path)
    with _lock:
        _questions[:] = [q for q in _questions if now - q.at <= max_age_sec]
        return next((q.name for q in _questions if key in q.paths and q.request is not request), None)


def _words(text: str) -> FrozenSet[str]:
    return frozenset(name_tokens(unicodedata.normalize('NFKC', text)))


def _alike(said: str, written: str) -> bool:
    """The same word, or one begins with the other ("chemistry" for a folder called Chem)."""
    short, long = sorted((said, written), key=len)
    return said == written or (len(short) >= MIN_STEM_CHARS and long.startswith(short))


def _pointed_at(words: FrozenSet[str], paths: FrozenSet[str]) -> Optional[str]:
    """The one path that ``words`` tell apart from the others: only words that not every path has can choose, and
    they must all choose the same one."""
    by_path = {path: _words(path) for path in paths}
    shared = frozenset.intersection(*by_path.values())
    fits = [path for path, own in by_path.items()
            if any(_alike(word, part) for word in words for part in own - shared)]
    return fits[0] if len(fits) == 1 else None


def narrowed(target: str, request: Any, max_age_sec: float) -> Optional[str]:
    """The one candidate of an earlier question that this request chooses, when ``openPath`` was not given its path.

    - Every word of ``target`` is in that candidate's path, and in no other's.
    - ``target`` only repeats the asked name, or is the user's whole sentence, and the sentence points at it."""
    if request is None:
        return None
    words, said, now = _words(target), _words(getattr(request, 'text', '')), _clock()
    with _lock:
        open_questions = [q for q in _questions if now - q.at <= max_age_sec and q.request is not request]
    for question in open_questions:
        asked = _words(question.name)
        fits = [path for path in question.paths if words and words <= _words(path)]
        if len(fits) == 1:
            return fits[0]
        if said and words in (asked, said):
            chosen = _pointed_at(said, question.paths)
            if chosen is not None:
                return chosen
    return None


def note_opened(path: str) -> None:
    global _last_opened
    with _lock:
        _last_opened = (path, _clock())


def last_opened(max_age_sec: float) -> Optional[str]:
    """The item ``openPath`` opened last, for "remember this as ..."."""
    with _lock:
        if _last_opened is None or _clock() - _last_opened[1] > max_age_sec:
            return None
        return _last_opened[0]
