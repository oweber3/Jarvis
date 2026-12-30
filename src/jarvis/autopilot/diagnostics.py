"""Private Autopilot session files. Only the writer thread touches disk during a session."""
from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .. import get_version
from ..debug import debug_log
from ..utils.path_safety import is_network_or_device_path
from ..utils.redact import redact, scrub_secrets

MAX_BYTES = 50 * 1024 * 1024
DAYS = 14
_NAME = re.compile(r"session-\d{8}T\d{6}-[0-9a-f]{12}\.jsonl")
_URL = re.compile(r"(?i)(?:\b[a-z][\w+.-]*://|//|\b(?:[\w-]+\.)+[\w-]+(?=[/?#]|:\d+(?:[/?#]|\s|$))"
                  r"""|\blocalhost(?=[:/?#]))[^\s"'<>]*""")
_FREE_TEXT = {"text", "application", "title", "name", "say", "reason", "question", "model"}


def _testing():
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def enabled(value):
    if type(value) is bool:
        return value
    version, channel = get_version()
    return value == "auto" and not _testing() and channel == "develop" and version.startswith("dev-")


def folder(db_path):
    if not db_path or db_path == ":memory:" or is_network_or_device_path(db_path):
        raise OSError("No local database path")
    return Path(db_path).expanduser().parent / "autopilot-logs"


def _files(directory):
    if not directory.exists():
        return []
    if directory.is_symlink() or getattr(directory, "is_junction", lambda: False)():
        raise OSError("Unexpected link")
    return sorted((p for p in directory.iterdir() if _NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file()),
                  key=lambda p: p.stat().st_mtime_ns, reverse=True)


def prune(directory, *, delete_all=False):
    cutoff = time.time() - DAYS * 86400
    size = 0
    kept = []
    for path in _files(directory):
        info = path.stat()
        size += info.st_size
        if delete_all or info.st_mtime < cutoff or size > MAX_BYTES:
            path.unlink(missing_ok=True)
        else:
            kept.append((path, info.st_size))
    return kept


def host(value):
    try:
        return urlsplit(value if "://" in value or value.startswith("//") else "//" + value).hostname or "[link]"
    except ValueError:
        return "[link]"


def _chord(text):
    from ..platform.windows.input_control import parse_chord
    try:
        return "+".join(parse_chord(text))
    except ValueError:
        return "invalid"


def _clean(value, hidden):
    if isinstance(value, dict):
        return {key: _clean(_chord(item) if key == "key" else item,
                            hidden if key in _FREE_TEXT or key == "actions" else ())
                for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_clean(item, hidden) for item in value]
    if isinstance(value, str):
        text = _URL.sub(lambda m: host(m.group()), value[:8192])
        text = redact(scrub_secrets(text))
        folded = text.casefold()
        for private in hidden:
            if private and private.casefold() in folded:
                pattern = re.escape(private)
                if len(private) < 3:
                    pattern = r"(?<!\w)" + pattern + r"(?!\w)"
                text = re.sub(pattern, "[withheld]", text, flags=re.I)
        return text[:512]
    if value is None or type(value) in (int, bool):
        return value
    raise TypeError("Unknown diagnostic field")


class SessionLog:
    """One producer queue per session. Never wait for the writer, even on Stop."""

    def __init__(self, number):
        self.number = number
        self.started = time.monotonic()
        self.queue = queue.Queue(maxsize=512)
        self.closed = self.failed = False
        self.requests = 0
        self.questions = {}

    def fail(self, exc):
        if not self.failed:
            self.failed = True
            debug_log(f"Session diagnostics unavailable ({type(exc).__name__})", "autopilot")

    def send(self, request, event, **data):
        if self.closed or self.failed:
            return
        try:
            self.queue.put_nowait((time.time(), round((time.monotonic() - self.started) * 1000), request, event, data))
        except Exception as exc:
            self.fail(exc)

    def resolved(self, ident, outcome):
        trace = self.questions.pop(ident, None)
        if trace:
            trace.event("answer", outcome=outcome)
            if outcome != "approved":
                trace.event("outcome", outcome="refused")
                trace.finish(outcome)

    def close(self, reason):
        try:
            self.store.remove_observer(self.resolved)
        except Exception as exc:
            self.fail(exc)
        self.send(0, "session_end", reason=reason)
        self.closed = True

    def write(self, db_path, excluded):
        try:
            directory = folder(db_path)
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            previous = prune(directory)
            remaining = MAX_BYTES - sum(size for _, size in previous)
            if self.failed:
                return
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            path = directory / f"session-{stamp}-{uuid.uuid4().hex[:12]}.jsonl"
            hidden = {n.strip().casefold().removesuffix(".exe") for n in excluded}
            with path.open("xb", buffering=0) as stream:
                while not self.failed:
                    try:
                        moment, elapsed, request, event, data = self.queue.get(timeout=0.5)
                    except queue.Empty:
                        if self.closed:
                            break
                        continue
                    if event == "_hide":
                        hidden.update(redact(s) for s in data["values"] if s)
                        if len(hidden) > 4096:
                            raise OverflowError("Redaction limit")
                        continue
                    row = dict(utc=datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="milliseconds"),
                               elapsed_ms=elapsed, session=self.number, request=request, event=event)
                    row.update(_clean(data, hidden))
                    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
                    while len(line) > remaining and previous:
                        oldest, size = previous.pop()
                        oldest.unlink(missing_ok=True)
                        remaining += size
                    if len(line) > remaining or stream.write(line) != len(line):
                        raise OSError("No room for this event")
                    remaining -= len(line)
                    if event == "session_end":
                        break
        except Exception as exc:
            self.fail(exc)


def start(cfg, session):
    try:
        if not enabled(getattr(cfg, "autopilot_diagnostics", "auto")):
            return None
        from ..tools.confirmation import get_confirmation_store
        from .brains import chosen
        log = SessionLog(session.number)
        brain = chosen(cfg, session.mode)
        version, _ = get_version()
        stamp = re.fullmatch(r"dev-([0-9a-f]{7,40})", version)
        commit = stamp[1][:12] if stamp else ""
        log.send(0, "session_start", version="dev-" + commit if commit else version, commit=commit,
                 level=session.level, brain=brain,
                 model=getattr(session.brain, "_model", getattr(cfg, f"autopilot_{brain}_model", "")),
                 effort=getattr(session.brain, "_effort", getattr(cfg, f"autopilot_{brain}_effort", "")),
                 input_enabled=getattr(cfg, "autopilot_input_enabled", False) is True,
                 share_with_cloud=getattr(cfg, "autopilot_share_with_cloud", False) is True,
                 screen_awareness=getattr(cfg, "screen_awareness_enabled", True) is True,
                 fast=getattr(cfg, "autopilot_codex_fast", False) is True)
        log.store = get_confirmation_store()
        threading.Thread(target=log.write, args=(cfg.db_path, getattr(cfg, "autopilot_excluded_apps", ())),
                         name="autopilot-diagnostics", daemon=True).start()
        log.store.add_observer(log.resolved)
        return log
    except Exception as exc:
        debug_log(f"Session diagnostics unavailable ({type(exc).__name__})", "autopilot")
        return None


def _rows(stream):
    for line in stream:
        try:
            row = json.loads(line)
            if (isinstance(row, dict) and isinstance(row.get("event"), str)
                    and type(row.get("request")) is int and type(row.get("elapsed_ms")) is int):
                yield row
        except ValueError:
            continue


def timeline(directory):
    """Print the latest file. A crash can leave an incomplete last line."""
    try:
        files = _files(directory)
        if not files:
            print("🧭 No Autopilot sessions recorded.")
            return
        print(f"🧭 {files[0].name}")
        with files[0].open(encoding="utf-8", errors="replace") as stream:
            # Control wording is released only after the typing decisions. Show it at its original time.
            words = defaultdict(deque)
            for row in _rows(stream):
                if row["event"] == "request" and row.get("deferred"):
                    words[row["request"]].append(row.get("text", ""))
            stream.seek(0)
            for row in _rows(stream):
                event, number = row["event"], row["request"]
                if row.get("deferred") or row.get("stage") == "recheck" and row.get("tier") == "SAFE":
                    continue
                if event == "reading" and words[number]:
                    event = "request" if row.get("final") else "partial"
                    row["text"] = words[number].popleft()
                detail = " · ".join(str(row[k]) for k in (
                    "level", "brain", "model", "text", "application", "title", "kind", "operation", "name", "key",
                    "tier", "reason", "question", "outcome", "say", "failure", "exception") if row.get(k))
                print(f"   {'🔹' if number else '🧭'} {row['elapsed_ms']:>6} ms  #{number} {event}  {detail[:300]}")
    except OSError:
        print("⚠️ Could not read the Autopilot logs.")


if __name__ == "__main__":
    from ..config import load_settings
    try:
        timeline(folder(load_settings().db_path))
    except OSError:
        print("⚠️ No local Autopilot log folder is available.")
