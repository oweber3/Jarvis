"""Exact instructions inside an existing Autopilot session. No fuzzy names, titles or OCR."""
from __future__ import annotations

from dataclasses import dataclass
import re

from ..fastpath.matcher import autopilot_phrases
from ..platform.windows.visible_controls import MAX_CONTROLS, MAX_NAME
from ..utils.redact import redact
from . import windows as desktop
from .control import Act, WINDOW
from .observer import _app_key
from .planner import Mark, Step, MAX_ACTIONS
from .protocol import MAX_LABEL_CHARS
from .windows import MAX_WINDOWS

PLACEMENTS = ("left", "right")
_BUTTONS = {"button", "splitbutton", "checkbox", "radiobutton", "menuitem", "hyperlink", "tabitem", "treeitem"}


@dataclass(frozen=True)
class Command:
    operation: str
    name: str


def phrases(cfg, language):
    lang = (language or "en").casefold().split("_")[0].split("-")[0]
    if not getattr(cfg, "fast_commands_enabled", True) or lang not in getattr(cfg, "fast_commands_locales", ("en",)):
        return {}
    return autopilot_phrases(lang)


def _text(text):
    return " ".join(text.casefold().replace("’", "'").split())


def _match(text, data, kinds):
    matches = set()
    for kind in kinds:
        for template in data[kind]:
            head, tail = template.split("{}")
            if text.startswith(head) and text.endswith(tail):
                name = text[len(head):len(text) - len(tail)]
                if name and len(name) < MAX_NAME and name == name.strip():
                    matches.add(Command(kind, name))
    # Prefer the most specific template, e.g. "to the left" over "left".
    if matches:
        shortest = min(len(c.name) for c in matches)
        matches = {c for c in matches if len(c.name) == shortest}
    return matches.pop() if len(matches) == 1 else None


def _contains(text, words):
    return any(f" {word} " in f" {text} " for word in words)


def veto(text, data):
    """Even words too new to authorise a move may cancel one."""
    return bool(data) and ("?" in text or _contains(re.sub(r"[^\w']+", " ", _text(text)), data["corrections"]))


def _clauses(text, data, limit=0):
    joins = "|".join(re.escape(join) for join in data["join"])
    return re.split(rf"[,.]? (?:{joins})(?: |$)", text, maxsplit=limit, flags=re.IGNORECASE)


def remaining(text, data, placed):
    """Keep the user's exact remaining words, including case and punctuation for possible typing."""
    parts = _clauses(text.strip(), data, len(placed))
    if len(parts) <= len(placed):
        return None
    for part, (command, _) in zip(parts, placed):
        if _match(_text(part), data, PLACEMENTS) != command:
            return None
    return parts[-1].strip()


def repeated(action, placed):
    """A model taking over an unfinished request must not replay completed work with a new listing id."""
    for _, earlier in placed:
        w = earlier.window
        if action.window and (action.window.hwnd, action.window.pid, action.text) == (w.hwnd, w.pid, earlier.text):
            return True
        if earlier.tab_move and action.kind == "key":
            from ..platform.windows.input_control import parse_chord
            try:
                if parse_chord(action.text) == parse_chord(earlier.text):
                    return True
            except ValueError:
                pass  # invalid keys are refused by Control
    return False


def parse(text, data, *, guide=False, partial=False):
    """A whole command, or only placement clauses closed by an explicit continuation.

    An empty tuple holds an unfinished move for more words. None leaves the decision to the model.
    """
    if not data or len(text) > 500 or any(c in text for c in "\n\r;&"):
        return None
    text = _text(text).rstrip(".!?" if guide else ".!")
    if veto(text, data):
        return None
    if not _contains(text.rstrip(","), data["join"]):
        match = _match(text, data, ("guide",) if guide else ("click", "on", "off", "switch"))
        if match:
            return (match,)
    if guide:
        return None
    parts = _clauses(text, data)
    if len(parts) > MAX_ACTIONS:
        return None
    if partial:
        # No use of the last, still growing clause. Even a complete-sounding
        # "move Editor left" can become "move Editor left ... no, wait".
        if len(parts) == 1 and not any(text.startswith(p.split("{}")[0]) for op in PLACEMENTS for p in data[op]):
            return None
        parts.pop()
    commands = tuple(_match(part, data, PLACEMENTS) for part in parts)
    return None if None in commands else commands


def window(command, windows):
    """A full application or process name must identify exactly one permitted window."""
    if len(windows) >= MAX_WINDOWS:
        return None
    found = [w for w in windows if command.name in {_app_key(w.process), _app_key(w.application)}]
    if len(found) != 1 or found[0].dialog:
        return None
    return Act(WINDOW, text=command.operation, window=found[0])


def tab(command, windows, executor, cfg):
    """Only Chrome's own focused, selected tab can receive a shortcut during speech."""
    if not executor.input_allowed:
        return None
    front = desktop.foreground_chrome(windows)
    if not front:
        return None
    original = desktop.tab_order(cfg, front)
    if not original or not desktop.tab_focused(front, original, executor.hands.focused()):
        return None
    ids, active = original
    if not active or ids.count(active) != 1 or len(set(ids)) != len(ids):
        return None
    index = ids.index(active)
    left = command.operation == "left"
    neighbour = index + (-1 if left else 1)
    if not 0 <= neighbour < len(ids):
        return None
    after = list(ids)
    after[index], after[neighbour] = after[neighbour], after[index]
    return Act("key", text="ctrl+shift+pageup" if left else "ctrl+shift+pagedown", window=front,
               tab_move=desktop.TabMove(original, (tuple(after), active)))


def control(command, seen, data):
    """An exact label on a complete list. A visible state is required for explicit on/off requests."""
    if not seen.complete or len(seen.targets) >= MAX_CONTROLS or seen.unreadable:
        return None
    found = [t for t in seen.targets if _text(t.name) == command.name]
    if len(found) != 1:
        return None
    target, op = found[0], command.operation
    if not target.id.startswith("e") or "disabled" in target.state:
        return None
    say = data["reply"][op]
    if op == "guide":
        mark = Mark(target, "circle", redact(target.name)[:MAX_LABEL_CHARS])
        return Step("show", say, (mark,))
    if target.kind not in _BUTTONS:
        return None
    if op in ("on", "off"):
        if target.state not in ("on", "off"):
            return None
        if target.state == op:
            return Step("done", say)
    left, top, right, bottom = target.rect
    click = Act("click", ((left + right) // 2, (top + bottom) // 2), target)
    return Step("act", say, actions=(click,), last=True)
