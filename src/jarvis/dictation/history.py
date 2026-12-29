"""
Dictation history — persists transcription results to a local JSON file.

Privacy-first: all data stays on disk, never leaves the machine.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from filelock import FileLock

from jarvis.debug import debug_log


def _default_history_path() -> Path:
    """Return the default path for dictation history storage."""
    base = Path.home() / ".local" / "share" / "jarvis"
    base.mkdir(parents=True, exist_ok=True)
    return base / "dictation_history.json"


class DictationHistory:
    """Thread-safe, file-backed dictation history.

    Each entry is a dict with keys:
        id       – unique identifier (UUID4 hex)
        text     – transcribed text
        timestamp – epoch seconds (float)
        duration – recording duration in seconds (float)
    """

    def __init__(self, path: Optional[Path] = None, max_entries: int = 500) -> None:
        self._path = path or _default_history_path()
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: List[Dict[str, Any]] = self._load()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add(self, text: str, duration: float = 0.0) -> Dict[str, Any]:
        """Append a new dictation entry and persist. Returns the new entry."""
        entry: Dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "text": text,
            "timestamp": time.time(),
            "duration": round(duration, 1),
        }

        def append(entries):
            entries.append(entry)
            if len(entries) > self._max_entries:
                del entries[:-self._max_entries]
            return True

        self._update(append)
        return entry

    def get_all(self) -> List[Dict[str, Any]]:
        """Return all entries, newest first."""
        with self._lock:
            return list(reversed(self._entries))

    def delete(self, entry_id: str) -> bool:
        """Delete an entry by ID. Returns True if found and removed."""
        def remove(entries):
            for index, entry in enumerate(entries):
                if entry["id"] == entry_id:
                    del entries[index]
                    return True
            return False

        return self._update(remove)

    def clear(self) -> None:
        """Delete all entries."""
        def clear_entries(entries):
            entries.clear()
            return True

        self._update(clear_entries)

    def reload_from_disk(self) -> None:
        """Re-read entries from the JSON file (thread-safe).

        Useful for external consumers (e.g. the desktop app) that need to
        pick up changes written by another process.
        """
        with self._lock:
            self._entries = self._load()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._entries)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _read(self, *, recover=False) -> List[Dict[str, Any]]:
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return []
        try:
            data = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(data, list) or not all(
                isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("text"), str)
                and isinstance(e.get("timestamp", 0), (float, int))
                and isinstance(e.get("duration", 0), (float, int))
                for e in data
            ):
                raise ValueError("Invalid history entries")
            return data
        except (ValueError, RecursionError):
            if recover:
                # Keep the original in place until its replacement is complete.
                with tempfile.NamedTemporaryFile(dir=self._path.parent, prefix=self._path.name + ".",
                                                 suffix=".bak", delete=False) as backup:
                    backup.write(raw)
                    backup.flush()
                    os.fsync(backup.fileno())
                debug_log("Kept a backup of damaged dictation history", "dictation")
            return []

    def _load(self) -> List[Dict[str, Any]]:
        try:
            return self._read()
        except OSError:
            debug_log("Could not read dictation history", "dictation")
            return []

    def _update(self, change: Callable[[list], bool]) -> bool:
        """Serialise the whole read, edit and replace operation across desktop and daemon."""
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with FileLock(str(self._path) + ".lock", timeout=2):
                    entries = self._read(recover=True)
                    self._entries = entries.copy()
                    if not change(entries):
                        return False
                    self._save(entries)
                    self._entries = entries
                    return True
            except (OSError, ValueError, RecursionError):
                debug_log("Could not save dictation history", "dictation")
                return False

    def _save(self, entries: List[Dict[str, Any]]) -> None:
        fd, name = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(entries, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self._path)
        finally:
            Path(name).unlink(missing_ok=True)
