"""Exact instructions inside an existing Autopilot session. No fuzzy names, titles or OCR."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from urllib.parse import urlsplit

from ..fastpath.matcher import autopilot_phrases
from ..platform.windows import websites
from ..platform.windows.apps import APP_INDEX
from ..platform.windows.visible_controls import MAX_CONTROLS, MAX_NAME
from ..utils.redact import redact
from . import windows as desktop
from .control import Act, APP, SITE, WINDOW
from .observer import _app_key
from .planner import Mark, Step, MAX_ACTIONS
from .protocol import MAX_LABEL_CHARS
from .windows import MAX_WINDOWS

PLACEMENTS = ("left", "right")
OPENINGS = {"open_left": "left", "open_right": "right", "open": ""}   # and the side each opens on
EARLY = (*PLACEMENTS, "open_left", "open_right")                      # what may be done before the sentence ends
_BUTTONS = {"button", "splitbutton", "checkbox", "radiobutton", "menuitem", "hyperlink", "tabitem", "treeitem"}


@dataclass(frozen=True)
class Command:
    operation: str
    name: str
    page: bool = False       # said to be a tab or website, so never an application
    new: bool = False


def phrases(cfg, language):
    lang = (language or "en").casefold().split("_")[0].split("-")[0]
    if not getattr(cfg, "fast_commands_enabled", True) or lang not in getattr(cfg, "fast_commands_locales", ("en",)):
        return {}
    return autopilot_phrases(lang)


def _text(text):
    return " ".join(text.casefold().replace("’", "'").split())


def _asked(text, data):
    """The instruction itself, without a polite beginning or the question mark that comes with one."""
    text, polite = _text(text), False
    while lead := next((w for w in data.get("lead", ()) if text.startswith(w + " ")), None):
        text, polite = text[len(lead) + 1:].lstrip(", "), True
    return text.rstrip("?") if polite else text


def _named(command, data):
    """What an instruction to open something names, without the words around the name."""
    if command is None or command.operation not in OPENINGS:
        return command
    words, about, page, new = command.name.split(), data["open_words"], False, False
    while words and words[0] in about["before"]:
        new = new or words.pop(0) in about["new"]
    while len(words) > 1 and words[-1] in about["after"]:
        page = words.pop() in about["page"] or page
    if not words or words[0] in about["after"]:
        return None
    return Command(command.operation, " ".join(words), page, new)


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
    return _named(matches.pop(), data) if len(matches) == 1 else None


def _arrangement(text, data, before):
    """One clause that moves or opens something. A later one may leave out the verb: "… and Notepad on the right"."""
    command = _match(text, data, (*PLACEMENTS, *OPENINGS))
    if command or before is None:
        return command
    if before.operation == "open":
        return _named(Command("open", text), data)
    prefix = "open_" if before.operation in OPENINGS else ""
    sides = {prefix + side: phrases for side, phrases in data["rest"].items()}
    return _match(text, {**data, **sides}, tuple(sides))


def _commands(parts, data, before):
    found = []
    for part in parts:
        found.append(_arrangement(_asked(part, data), data, found[-1] if found else before))
        if found[-1] is None:
            return None
    return tuple(found)


def _begins_opening(text, data):
    """Whether the clause so far opens something known, so it is worth waiting for where it should go."""
    head = next((h for h in (p.split("{}")[0] for op in OPENINGS for p in data[op]) if h and text.startswith(h)), None)
    if head is None:
        return False
    words = text[len(head):].split()
    while words and words[0] in data["open_words"]["before"]:
        words.pop(0)
    return any(websites.known_site(name) or _installed(name)
               for name in (" ".join(words[:n]) for n in range(1, min(4, len(words)) + 1)))


def _contains(text, words):
    return any(f" {word} " in f" {text} " for word in words)


def veto(text, data):
    """Even words too new to authorise a move may cancel one."""
    if not data:
        return False
    text = _asked(text, data)
    return "?" in text or _contains(re.sub(r"[^\w']+", " ", text), data["corrections"])


def _clauses(text, data, limit=0):
    joins = "|".join(re.escape(join) for join in data["join"])
    return re.split(rf"[,.]? (?:{joins})(?: |$)", text, maxsplit=limit, flags=re.IGNORECASE)


def remaining(text, data, placed):
    """Keep the user's exact remaining words, including case and punctuation for possible typing."""
    parts = _clauses(text.strip(), data, len(placed))
    if len(parts) <= len(placed) or _commands(parts[:-1], data, None) != tuple(command for command, _ in placed):
        return None
    return parts[-1].strip()


def identity(act):
    """What an arrangement acts on, however it was named."""
    if act.window:
        return act.window.hwnd, act.window.pid
    if act.kind == SITE:
        address = urlsplit(act.text if "//" in act.text else "//" + act.text)
        return SITE, (address.hostname or "").removeprefix("www."), address.path.rstrip("/")
    return act.kind, act.text.casefold()


def repeated(action, placed):
    """A model taking over an unfinished request must not replay completed work with a new listing id."""
    for _, earlier in placed:
        w = earlier.window
        if action.kind in (APP, SITE) and identity(action) == identity(earlier) and action.place == earlier.place:
            return True
        if w is None:
            continue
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


def parse(text, data, *, guide=False, partial=False, after=None):
    """A whole command, or only placement clauses closed by an explicit continuation. ``after`` is the clause of the
    same sentence that was done before these words.

    An empty tuple holds an unfinished move for more words. None leaves the decision to the model.
    """
    if not data or len(text) > 500 or any(c in text for c in "\n\r;&"):
        return None
    text = _asked(text, data).rstrip(".!?" if guide else ".!")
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
        if (len(parts) == 1 and after is None and not _begins_opening(text, data)
                and not any(text.startswith(p.split("{}")[0]) for op in PLACEMENTS for p in data[op])):
            return None
        parts.pop()
    return _commands(parts, data, after)


def _installed(name):
    """The one installed application of exactly this name, from the catalogue as it is. Discovery is never awaited."""
    found = {a.target: a for a in APP_INDEX.snapshot() or () if a.name.casefold() == name and not a.uninstaller}
    return next(iter(found.values())) if len(found) == 1 else None


def resolve(command, windows):
    """The action of an arrangement clause, or ``None`` when what it names is not certain."""
    if command.operation not in OPENINGS:
        return window(command, windows)
    place = OPENINGS[command.operation]
    if not command.page:
        if not command.new and (there := window(replace(command, operation=place or "switch"), windows)):
            return there
        app = _installed(command.name)
        if app:
            there = None if command.new else desktop.matching(windows, app.name, app)
            if there is None:
                return Act(APP, text=app.name, place=place, new=command.new)
            return None if there.dialog else Act(WINDOW, text=place or "switch", window=there)
    address = websites.known_site(command.name)
    return Act(SITE, text=address, place=place) if address else None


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
