"""The messages between the Autopilot session and the screen overlay that shows it.

The overlay may live in another process (the desktop app that started this daemon) or in this one (the bundled
app), so both sides exchange the same small dictionaries. Over the pipes each is one JSON line after a prefix.
Lines carry text from the user's screen: they are never logged and never written to disk.

The daemon's stdout also carries ordinary output, which can quote anything, so each event line has the *key* the
desktop app gave this daemon at its start (``KEY_VARIABLE``) after the prefix. A line without it is not an event.

Session to overlay (``EVENT_PREFIX``)::

    {"type": "open",   "session": 3, "level": "guide", "brain": "Codex"}
    {"type": "level",  "session": 3, "level": "control"}
    {"type": "phase",  "session": 3, "phase": "looking"}
    {"type": "cursor", "session": 3, "x": 640, "y": 360, "action": "click"}
    {"type": "marks",  "session": 3, "marks": [{"shape": "circle", "rect": [l, t, r, b], "label": "Mute"}]}
    {"type": "close",  "session": 3}
    {"type": "stopped"}                shutdown acknowledged for this daemon
    {"type": "refused", "reason": "the API connection is not set up in Settings"}

``brain`` names who sees the screen: empty for a model on this PC, otherwise the cloud provider. ``cursor`` says where
Jarvis is acting; it is decoration and nothing waits for it. ``rect``, ``x`` and ``y`` are in physical screen pixels of
the virtual desktop. Each ``marks`` replaces the marks before it; an empty
list clears them.

Overlay to session (``REQUEST_PREFIX``)::

    {"type": "shown",  "session": 3}   the overlay is on screen (the answer to ``open``)
    {"type": "failed", "session": 3}   it could not be shown, or was lost later
    {"type": "stop"}                   the Stop button or the tray
    {"type": "shutdown"}               disable sessions until daemon exit
    {"type": "toggle", "level": "control"}   the tray: start at that level, or end the session (Guide when left out)
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

EVENT_PREFIX = "__AUTOPILOT__:"
REQUEST_PREFIX = "__AUTOPILOT_REQUEST__:"
KEY_VARIABLE = "JARVIS_AUTOPILOT_KEY"

LEVEL_GUIDE = "guide"
LEVEL_CONTROL = "control"
LEVELS = (LEVEL_GUIDE, LEVEL_CONTROL)
PHASES = ("listening", "looking", "thinking", "showing", "acting", "paused", "asking")
CURSOR_ACTIONS = ("move", "click", "type", "scroll")
MAX_BRAIN_CHARS = 40
SHAPES = ("circle", "box", "arrow")
MAX_MARKS = 5
MAX_LABEL_CHARS = 60
_COORDINATE_LIMIT = 1_000_000


def _session(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _coordinate(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) <= _COORDINATE_LIMIT


def _mark(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict) or raw.get("shape") not in SHAPES or not isinstance(raw.get("label"), str):
        return None
    rect = raw.get("rect")
    if not isinstance(rect, list) or len(rect) != 4:
        return None
    if not all(_coordinate(v) for v in rect):
        return None
    if rect[2] <= rect[0] or rect[3] <= rect[1]:
        return None
    return {"shape": raw["shape"], "rect": list(rect), "label": raw["label"][:MAX_LABEL_CHARS]}


def valid_event(raw: Any) -> Optional[Dict[str, Any]]:
    """The event with only its known, checked fields, or ``None`` when it is not one."""
    if not isinstance(raw, dict):
        return None
    kind, session = raw.get("type"), _session(raw.get("session"))
    if kind == "refused" and isinstance(raw.get("reason"), str) and raw["reason"].strip():
        return {"type": kind, "reason": raw["reason"][:400]}
    if kind == "stopped":
        return {"type": kind}
    if session is None:
        return None
    if kind == "open" and raw.get("level") in LEVELS and isinstance(raw.get("brain", ""), str):
        return {"type": kind, "session": session, "level": raw["level"],
                "brain": raw.get("brain", "")[:MAX_BRAIN_CHARS]}
    if kind == "level" and raw.get("level") in LEVELS:
        return {"type": kind, "session": session, "level": raw["level"]}
    if kind == "cursor" and raw.get("action") in CURSOR_ACTIONS and all(_coordinate(raw.get(k)) for k in ("x", "y")):
        return {"type": kind, "session": session, "x": raw["x"], "y": raw["y"], "action": raw["action"]}
    if kind == "phase" and raw.get("phase") in PHASES:
        event = {"type": kind, "session": session, "phase": raw["phase"]}
        if isinstance(raw.get("detail"), str):
            event["detail"] = " ".join(raw["detail"].split())[:120]
        return event
    if kind == "marks" and isinstance(raw.get("marks"), list):
        marks = [_mark(m) for m in raw["marks"][:MAX_MARKS]]
        return None if None in marks else {"type": kind, "session": session, "marks": marks}
    if kind == "close":
        return {"type": kind, "session": session}
    return None


def valid_request(raw: Any) -> Optional[Dict[str, Any]]:
    """The request with only its known, checked fields, or ``None`` when it is not one."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("type")
    if kind in ("stop", "shutdown"):
        return {"type": kind}
    if kind == "toggle":
        level = raw.get("level", LEVEL_GUIDE)
        return {"type": kind, "level": level} if level in LEVELS else None
    session = _session(raw.get("session"))
    if kind in ("shown", "failed") and session is not None:
        return {"type": kind, "session": session}
    return None


def encode_event(event: Dict[str, Any], key: str = "") -> str:
    return EVENT_PREFIX + key + json.dumps(event)


def encode_request(request: Dict[str, Any]) -> str:
    return REQUEST_PREFIX + json.dumps(request)


def _parse(line: str, prefix: str) -> Any:
    try:
        return json.loads(line[len(prefix):])
    except ValueError:
        return None


def parse_event(line: str, key: str = "") -> Optional[Dict[str, Any]]:
    """The event in a line that starts with ``EVENT_PREFIX`` and ``key``, or ``None`` when it is not one."""
    prefix = EVENT_PREFIX + key
    return valid_event(_parse(line, prefix)) if line.startswith(prefix) else None


def parse_request(line: str) -> Optional[Dict[str, Any]]:
    """The request in a line that starts with ``REQUEST_PREFIX``, or ``None`` when it is malformed."""
    return valid_request(_parse(line, REQUEST_PREFIX))
