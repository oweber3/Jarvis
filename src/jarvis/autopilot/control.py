"""Carrying out one action of a Control session, and saying first how safe it is.

An action is judged by the control Windows reports at the point or with the focus right now, never by what the model or
the screen calls it. It is then done through the control's own UI Automation patterns, or with the real pointer and
keyboard when ``autopilot_input_enabled`` allows. ``Hands`` is everything this needs from Windows. See
``autopilot.spec.md``, Safety.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Optional, Tuple

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..platform.windows._bounded import ActionOutcomeUnknown
from .observer import Observation, OpenWindow, Target, overlaps
from .trace import recheck
from . import windows

CLICKS = {"click": ("left", 1), "double": ("left", 2), "right": ("right", 1)}
APP, SITE, WAIT, WINDOW = "app", "site", "wait", "window"
DESKTOP = frozenset({APP, SITE, WINDOW})   # these reach other windows, so the front window's controls say nothing of them
MAX_TEXT = 4000
MAX_NOTCHES = 20
_CLIP = 60

SAFE, CONFIRM, DIALOG, DENY = "SAFE", "CONFIRM_VOICE", "CONFIRM_DIALOG", "DENY"

# Process names, compared without ``.exe``.
_CONSOLES = frozenset({"cmd", "conhost", "openconsole", "windowsterminal", "wt", "powershell", "pwsh",
                       "powershell_ise", "wsl", "wslhost", "bash", "mintty", "alacritty", "wezterm-gui", "kitty",
                       "tabby", "hyper", "putty", "python", "pythonw", "py", "node", "regedit", "mmc", "wscript",
                       "cscript"})
_BROWSERS = frozenset({"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc", "chromium", "helium",
                       "zen", "librewolf", "waterfox"})
_PRESSABLE = frozenset({"button", "splitbutton", "hyperlink", "menuitem", "checkbox", "radiobutton", "tabitem",
                        "listitem", "treeitem", "dataitem", "combobox", "headeritem", "image", "text", "custom"})
_ROWS = frozenset({"listitem", "treeitem", "dataitem"})
_FIELDS = frozenset({"edit", "combobox", "document", "spinner"})
_BUTTONS = frozenset({"button", "splitbutton", "hyperlink", "menuitem"})
_CAPTIONS = {"window", "document", "pane", "group"}
_ACTIVATORS = _BUTTONS | _ROWS | {"checkbox", "radiobutton", "tabitem", "headeritem"}
_LABELS = _BUTTONS | {"text", "image", "custom"}
_PROGRAMS = "exe|msi|msix|msixbundle|appx|appxbundle|bat|cmd|ps1|vbs|hta|scr|reg|lnk"
_PROGRAM = re.compile(rf"\S\.(?:{_PROGRAMS})(?![\w.])", re.IGNORECASE)
_PROGRAM_END = re.compile(rf"\S\.(?:{_PROGRAMS})$", re.IGNORECASE)
_SCRIPT_END = re.compile(r"\S\.(?:js|com)$", re.IGNORECASE)   # elsewhere these are products and web addresses
_WEB_ROOT = "RootWebArea"
_RUN_DIALOG_CLASS = "#32770"

class Changed(Exception):
    """What was looked at is no longer there: look again before acting."""


class CannotAct(Exception):
    """The action cannot be done; the message says why in plain words."""


@dataclass(frozen=True)
class Act:
    """One checked action with its place on the screen in physical pixels."""
    kind: str                                     # click, double, right, type, key, scroll, drag, app, site, window or wait
    point: Optional[Tuple[int, int]] = None
    target: Optional[Target] = None
    text: str = ""                                # what to type, press, open or visit
    notches: int = 0                              # down is positive
    end: Optional[Tuple[int, int]] = None
    clear: bool = False                           # typing replaces what the field holds

    window: Optional[OpenWindow] = None
    monitor: str = ""
    place: str = ""                               # the part of the display a newly opened app or site goes to
    name: str = ""                                # of a control that is not on the screen yet, instead of a target
    submit: bool = False                          # Enter follows the text, so the focus must really be in the field
    new: bool = False                             # an explicitly requested new app window
    tab_move: Optional[windows.TabMove] = None     # local only, never supplied by the planner

    @property
    def cursor(self) -> str:
        return {"type": "type", "key": "type", "scroll": "scroll"}.get(
            self.kind, "click" if self.kind in CLICKS else "move")


@dataclass(frozen=True)
class Judgement:
    tier: str
    action: str = ""             # for the question and the approval: what is done, naming the real control
    reason: str = ""
    # Immutable evidence for this one action, including each receiving control's ancestors.
    hit: Any = None
    destination: Any = None
    proposed: Optional[Act] = None
    effect: str = ""             # send, buy or delete, when that is why it asks
    contextual: bool = False     # a general acceptance depends on what the dialog offers
    rule: str = field(default="", compare=False)  # diagnostics only, never part of an approval


class Hands:
    """Windows, as an action needs it, so tests can stand in for it."""

    def windows(self, cfg, front, words):
        return windows.listing(cfg, front, words)

    def hit(self, x: int, y: int) -> Any:
        from ..platform.windows import control_actions
        return control_actions.hit_test(x, y)

    def listed(self, hwnd, target, point, input_allowed):
        from ..platform.windows import control_actions
        if input_allowed:
            import win32gui
            handle = win32gui.WindowFromPoint(point)
            if handle and win32gui.GetAncestor(handle, 2) == hwnd:
                return self.hit(*point)
        return control_actions.listed_hit(hwnd, target.kind, target.name, target.rect)

    def focused(self) -> Any:
        from ..platform.windows import control_actions
        return control_actions.focused()

    def act(self, x: int, y: int, expected: Any, kind: str, name: str, action: str, text: Optional[str],
            stop: Any) -> str:
        from ..platform.windows import control_actions
        return control_actions.act(x, y, expected, kind, name, action, text, stop)

    def bring_front(self, hwnd: int, stop: Any = None) -> None:
        """Give the window the focus when one of Jarvis's own has it, as after a request typed in the chat."""
        from ..platform.windows import ui_automation, windows_mgmt
        front = ui_automation._foreground_hwnd()
        if front != hwnd and ui_automation._window_pid_of(front) in self.own_processes():
            windows_mgmt._focus_window(hwnd, lambda: _check(stop))

    def window_class(self, hwnd: int) -> str:
        import win32gui
        return win32gui.GetClassName(hwnd)

    def own_processes(self) -> set:
        from ..platform.windows import ui_automation
        return ui_automation._own_pids()

    def click(self, x: int, y: int, button: str, count: int, stop: Any) -> None:
        from ..platform.windows import pointer_input
        with pointer_input.return_pointer((x, y)):
            pointer_input.click(x, y, button, count, stop=stop)

    def drag(self, start: Tuple[int, int], end: Tuple[int, int], stop: Any) -> None:
        from ..platform.windows import pointer_input
        with pointer_input.return_pointer(end):
            pointer_input.drag(*start, *end, stop)

    def scroll(self, x: int, y: int, notches: int, stop: Any) -> None:
        from ..platform.windows import pointer_input
        with pointer_input.return_pointer((x, y)):
            pointer_input.scroll(x, y, notches, stop=stop)

    def type_text(self, text: str, stop: Any) -> int:
        from ..platform.windows import pointer_input
        return pointer_input.type_text(text, stop)

    def press(self, chord: str, stop: Any) -> None:
        from ..platform.windows import pointer_input
        pointer_input.press(chord, stop=stop)

    def release_all(self) -> None:
        from ..platform.windows import pointer_input
        pointer_input.release_all()

    def watcher(self, on_user_input: Any) -> Any:
        from ..platform.windows import pointer_input
        return pointer_input.InputWatcher(on_user_input)


def _stem(process: str) -> str:
    name = str(process or "").casefold()
    return name[:-4] if name.endswith(".exe") else name


def _clip(name: str) -> str:
    text = " ".join(str(name or "").split())
    return text if len(text) <= _CLIP else text[:_CLIP - 1] + "…"


def _same(a: str, b: str) -> bool:
    """Two readings of one control's name. A long one is cut short in the control list."""
    a, b = (" ".join(str(v or "").casefold().split()) for v in (a, b))
    short, long = sorted((a.rstrip("…"), b.rstrip("…")), key=len)
    return a == b or (len(short) >= 40 and long.startswith(short))


def _native_document(hit: Any) -> bool:
    """A text document of the application itself, where Enter is a new line; not one inside a web page."""
    field = hit.chain[0]
    return (hit.complete and field.kind == "document" and _stem(hit.process) not in _BROWSERS
            and field.class_name.casefold().startswith(("richedit", "_wwg"))
            and not any(e.automation_id == _WEB_ROOT for e in hit.chain))


def _field(hit: Any) -> Any:
    """Only a directly identified field can receive text. A document ancestor proves nothing."""
    field = hit.chain[0]
    if (hit.complete and field.kind in {"edit", "document"} and field.automation_id != _WEB_ROOT
            and not any(e.kind in _BUTTONS for e in hit.chain[1:])):
        return field
    return None


@dataclass(frozen=True)
class _DispatchGuard:
    """The Windows input layer checks this after positioning and before each batch of events."""
    cancel: Any
    verify: Any

    def is_set(self) -> bool:
        _check(self.cancel)
        self.verify()
        _check(self.cancel)
        return False


def _same_field(now: Any, before: Any) -> bool:
    """Whether the focus is still in the field that was judged. Typing changes captions, names and sizes, such as the
    unsaved mark of an editor, so only what identifies the control counts."""
    if now is None or (now.hwnd, now.pid) != (before.hwnd, before.pid):
        return False
    field, was = now.chain[0], before.chain[0]
    if (field.kind, field.password, field.automation_id) != (was.kind, was.password, was.automation_id):
        return False
    if field.runtime_id and was.runtime_id:
        return field.runtime_id == was.runtime_id
    return (field.name == was.name and [(e.kind, e.automation_id, e.class_name) for e in now.chain]
            == [(e.kind, e.automation_id, e.class_name) for e in before.chain])


def _receivers(hit: Any) -> tuple:
    """The target and containers that may themselves be pressed, excluding captions and titles."""
    return (hit.chain[0], *(e for e in hit.chain[1:] if e.kind in _ACTIVATORS))


def unidentified(hit: Any) -> bool:
    return not hit.complete or any(not e.name.strip() for e in _receivers(hit))


def _terminal(hit: Any) -> bool:
    from ..tools.builtin.windows.ui_control import is_console
    if _stem(hit.process) in _CONSOLES:
        return True
    for index, element in enumerate(hit.chain):
        if is_console(element.automation_id) or is_console(element.class_name):
            return True
        # Web pages and windows can be titled after the subject being researched.
        if index < 3 and element.kind not in ("window", "document") and is_console(element.name):
            return True
    return False


def _runs_program(names: Any, process: str) -> str:
    """The first name, given with its kind, that is a program file's, or a button about one."""
    return next((n for n, kind in names if _PROGRAM_END.search(n.strip())
                 or kind in (_BUTTONS | _FIELDS) - {"hyperlink"} and _PROGRAM.search(n)
                 or kind in _ROWS and process not in _BROWSERS and _SCRIPT_END.search(n.strip())), "")


def _pressed_by(keys: set, hit: Any, observation: Observation) -> str:
    """The visible button these keys press for the user, such as Send from inside a message box, or ``""``."""
    from ..tools.builtin.windows.ui_control import access_key, autopilot_risk, buys, is_search_field, sends_on_enter
    field = hit.chain[0]
    buttons = [t.name for t in observation.targets if t.kind in _LABELS and len(t.name.split()) <= 4
               and autopilot_risk(t.name) == "confirm"]
    letter = next(iter(keys - {"alt"}), "") if "alt" in keys and len(keys) == 2 else ""
    if len(letter) == 1 and letter.isalpha():
        return next((name for name in buttons if access_key(name, letter)), "")
    if (field.kind not in ("edit", "document") or field.automation_id == _WEB_ROOT or is_search_field(field.name)
            or keys not in ({"enter"}, {"ctrl", "enter"})):
        return ""
    if "ctrl" not in keys:
        if sends_on_enter(field.name, False) and not buttons:
            return field.name
        # In an ordinary form Enter stays silent, unless the form is one that pays.
        buttons = [name for name in buttons if buys(name) or sends_on_enter(field.name, True)]
    return next(iter(buttons), "")


def _check(stop: Any) -> None:
    if stop is not None and stop.is_set():
        raise RequestCancelled()


def _centre(rect: Any) -> Tuple[int, int]:
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


class Executor:
    def __init__(self, cfg: Any, hands: Any = None):
        self._cfg = cfg
        self.hands = hands or Hands()

    def use(self, cfg: Any) -> None:
        self._cfg = cfg

    @property
    def input_allowed(self) -> bool:
        return getattr(self._cfg, "autopilot_input_enabled", False) is True

    # -- judging --------------------------------------------------------------------------------------------------

    def at_point(self, act: Act, hwnd: int) -> Any:
        if act.target and act.target.id.startswith("e") and act.kind in ("click", "type", "scroll"):
            return self.hands.listed(hwnd, act.target, act.point, self.input_allowed)
        return self.hands.hit(*act.point)

    def _look(self, act: Act, hwnd: int) -> Any:
        """The controls at the action's point, or with the focus when it has none, as they are now."""
        hit = self.at_point(act, hwnd) if act.point else self.hands.focused()
        if hit is None or not hit.chain:
            raise Changed()
        return hit

    @staticmethod
    def _element(act: Act, hit: Any) -> Any:
        """The control the look named, which must still be there. ``None`` for a place or for text read by OCR."""
        if act.target is None or not act.target.id.startswith("e"):
            return None
        from ..platform.windows.visible_controls import listed_name
        found = next((e for e in hit.chain if e.kind == act.target.kind
                      and _same(listed_name(e.name, e.automation_id), act.target.name)), None)
        if found is None:
            raise Changed()
        return found

    def _where(self, act: Act, observation: Observation, hit: Any) -> Optional[Judgement]:
        """Why nothing may be done in this window at all, or ``None``."""
        process = _stem(hit.process)
        if hit.pid in self.hands.own_processes():
            return Judgement(DENY, reason="That is one of my own windows.")
        if not process or hit.elevated or process in windows.SECURITY:
            return Judgement(DENY, reason="Windows protects that window, so you have to do that yourself.")
        if hit.hwnd != observation.hwnd:
            raise Changed()  # something else covers the point or has taken the focus
        if any(e.password for e in hit.chain):
            return Judgement(DENY, reason="That is a password field, so you have to fill it in yourself.")
        if process == "explorer" and self.hands.window_class(hit.hwnd) == _RUN_DIALOG_CLASS:
            return Judgement(DENY, reason="I do not operate the Run box.")
        if act.kind in ("type", "key", "drag", "right") and _terminal(hit):
            return Judgement(DENY, reason="I do not type into terminals or script consoles.")
        if not all(e.enabled for e in hit.chain):
            raise Changed()
        return None

    def judge(self, act: Act, observation: Observation, stop: Any = None) -> Judgement:
        """How safe ``act`` is on the screen as it is now. Raises ``Changed`` when the screen is another one."""
        if act.kind == WAIT:
            return Judgement(SAFE)
        if act.kind == WINDOW:
            if act.window is None or act.window not in observation.windows or act.text not in windows.OPERATIONS:
                raise Changed()
            return Judgement(SAFE, proposed=act)
        if act.point is None and not act.tab_move:
            self.hands.bring_front(observation.hwnd, stop)
        return self._judge_now(act, observation)

    def _judge_now(self, act: Act, observation: Observation) -> Judgement:
        if act.tab_move:
            self._need_input()
            if (act.window not in observation.windows or act.kind != "key"
                    or windows.tab_order(self._cfg, act.window) != act.tab_move.before):
                raise Changed()
        hit = self._look(act, observation.hwnd)
        if act.tab_move and not windows.tab_focused(act.window, act.tab_move.before, hit):
            raise Changed()
        refused = self._where(act, observation, hit)
        if refused is not None:
            return refused
        element = self._element(act, hit)
        if element is not None and (overlaps(element.rect, observation.rect) != act.target.rect
                                    or act.target.state and element.state and element.state != act.target.state):
            raise Changed()
        where = f" in {_clip(observation.application)}" if observation.application else ""
        destination = None
        if act.kind == "type":
            if _field(hit) is None:
                raise CannotAct("I found no text field to type in there.")
            if set(act.text) & {"\n", "\t"} and not _native_document(hit) and not act.clear:
                raise CannotAct("Text of several lines can only replace what that field holds.")
            # Include the implicit click which places the caret.
            judgement = self._activation(act, observation, hit, "focus and type in" if act.point else "type in", where)
        elif act.kind in CLICKS:
            verb = {"click": "click", "double": "double-click", "right": "right-click"}[act.kind]
            judgement = self._activation(act, observation, hit, verb, where)
        elif act.kind == "key":
            judgement = self._judge_key(act, observation, hit, where)
        elif act.kind == "drag":
            destination = self._look(Act("drag", act.end), observation.hwnd)
            refused = self._where(act, observation, destination)
            if refused is not None:
                return refused
            ends = [self._activation(act, observation, h, "drag", where) for h in (hit, destination)]
            tier = next((t for t in (DIALOG, CONFIRM) if any(j.tier == t for j in ends)), SAFE)
            judgement = Judgement(tier,
                                  f'drag "{_clip(hit.chain[0].name)}" onto "{_clip(destination.chain[0].name)}"{where}',
                                  rule=next((j.rule for j in ends if j.tier == tier), ""))
        else:
            judgement = Judgement(SAFE)
        return self.allowed(replace(judgement, hit=hit, destination=destination, proposed=act))

    def allowed(self, judgement: Judgement) -> Judgement:
        """The user can switch the questions off. What is refused outright stays refused."""
        if judgement.tier in (CONFIRM, DIALOG) and getattr(self._cfg, "autopilot_ask_first", True) is False:
            return replace(judgement, tier=SAFE)
        return judgement

    @staticmethod
    def _activation(act: Act, observation: Observation, hit: Any, verb: str, where: str) -> Judgement:
        """An inner label, a model target and a parent can only add to one another's risk."""
        from ..tools.builtin.windows.ui_control import autopilot_risk, autopilot_accept, installs, system_location
        receiver = hit.chain[0]
        # A field is named after what it holds: "Send a message" sends nothing when it is clicked, but may on Enter.
        inert = () if act.kind == "key" and "enter" in act.text else _FIELDS
        labels = [(e.name, e.kind) for e in (*_receivers(hit), *([act.target] if act.target else ()))
                  if e.name and e.kind not in _CAPTIONS and e.kind not in inert]
        names = [name for name, _kind in labels]
        installing = [name for name, kind in labels if kind in _LABELS - {"hyperlink"} and installs(name)]
        generic = (any(autopilot_accept(name) for name in names)
                   or act.kind == "key" and "enter" in act.text and any(
                       e.class_name == "#32770" for e in hit.chain))
        if generic:
            offered = [*(e.name for e in hit.chain[1:] if e.name), *observation.texts]
            installing += [text for text in offered if installs(text, sentence=True)]
            names.extend(offered)
            names.extend(t.name for t in observation.targets)
        risks = [(autopilot_risk(name), name) for name in names] + [("confirm", name) for name in installing]
        if any(risk == "delete" for risk, _ in risks) and any(system_location(name) for name in names):
            return Judgement(DIALOG, f"{verb} a deletion in a system location{where}", contextual=generic,
                             rule="system_deletion")
        for effect, tier in (("dialog", DIALOG), ("confirm", CONFIRM), ("delete", CONFIRM)):
            for risk, name in risks:
                if risk == effect:
                    return Judgement(tier, f'{verb} "{_clip(receiver.name or name)}"{where}'
                                     + (f' ("{_clip(name)}")' if receiver.name and receiver.name != name else ""),
                                     effect=Executor._effect(name, installing, effect), contextual=generic, rule="dialog_consequence" if generic else "control_effect")
        program = _runs_program(labels, _stem(hit.process))
        if program:
            return Judgement(CONFIRM, f'{verb} "{_clip(program)}"{where}', rule="program_launch")
        return Judgement(SAFE)

    @staticmethod
    def _effect(name: str, installing: Any = (), risk: str = "confirm") -> str:
        from ..tools.builtin.windows.ui_control import buys
        if risk != "confirm":
            return risk
        return "" if name in installing else "buy" if buys(name) else "send"

    def _judge_key(self, act: Act, observation: Observation, hit: Any, where: str) -> Judgement:
        from ..platform.windows import input_control
        try:
            chord = input_control.parse_chord(act.text)
        except ValueError:
            raise CannotAct("I do not know that key.") from None
        keys = set(chord)
        if "win" in keys and keys & {"r", "x"}:
            return Judgement(DENY, reason="I do not use the Run box or the system menu.")
        verb = f"press {'+'.join(chord)}"
        if keys & {"enter", "space"}:
            risk = self._activation(act, observation, hit, verb + " on", where)
            if risk.tier != SAFE:
                return risk
        if pressed := _pressed_by(keys, hit, observation):
            return Judgement(CONFIRM, f'{verb} for "{_clip(pressed)}"{where}', effect=self._effect(pressed), rule="control_effect")
        # Closing a window is routine, and in a field these keys only edit its text.
        if ("delete" in keys and hit.chain[0].kind not in _FIELDS
                or keys == {"ctrl", "d"} and _stem(hit.process) == "explorer"):
            return Judgement(CONFIRM, verb + where, effect="delete", rule="destructive_chord")
        return Judgement(SAFE)

    # -- acting ---------------------------------------------------------------------------------------------------

    def _need_input(self) -> None:
        if not self.input_allowed:
            raise CannotAct("That needs the real mouse and keyboard, which are off. You can allow them in Settings, "
                            "under Autopilot.")

    def perform(self, act: Act, observation: Observation, judged: Judgement, stop: Any,
                approved: Any = None) -> str:
        """Check the immutable judgement again, including at every physical dispatch boundary."""
        if act.kind == WINDOW:
            if judged.tier != SAFE or judged != self.judge(act, observation, stop):
                raise Changed()
            return windows.perform(act, self._cfg, stop)

        def verify():
            if judged.tier == DENY or recheck(stop, self._judge_now(act, observation)) != judged:
                raise Changed()
            if approved is not None:
                approved()

        _check(stop)
        verify()
        _check(stop)
        guard = _DispatchGuard(stop, verify)
        done = getattr(self, "_do_" + ("click" if act.kind in CLICKS else act.kind))(act, judged.hit, guard)
        if act.tab_move:
            deadline = time.monotonic() + .5
            while not stop.is_set():
                order = windows.tab_order(self._cfg, act.window)
                if order == act.tab_move.after:
                    return "tab order verified by Windows"
                if order != act.tab_move.before or time.monotonic() >= deadline:
                    break
                time.sleep(.03)
            raise ActionOutcomeUnknown("The tab order could not be verified.")
        debug_log(f"acted: {act.kind} ({done})", "autopilot")
        return done

    def _pattern(self, act: Act, hit: Any, action: str, stop: Any, text: Optional[str] = None) -> bool:
        """Try the control's own pattern. ``False`` when it has none."""
        element = self._element(act, hit) or (
            _field(hit) if action in ("set_text", "fill_empty") else
            next((e for e in hit.chain if e.kind in _PRESSABLE | _FIELDS), None))
        if element is None:
            return False
        x, y = act.point or _centre(element.rect)
        try:
            outcome = self.hands.act(x, y, hit, element.kind, element.name, action, text, stop)
        except ValueError:
            raise CannotAct("Windows protects that control.") from None
        if outcome == "changed":
            raise Changed()
        if outcome != "done":
            _check(stop)
            if hit.listed:
                raise CannotAct("That control has no usable Windows pattern.")
        return outcome == "done"

    def _do_click(self, act: Act, hit: Any, stop: Any) -> str:
        button, count = CLICKS[act.kind]
        if act.kind == "click" and self._pattern(act, hit, "click", stop):
            return "done"
        self._need_input()
        self.hands.click(*act.point, button, count, stop)
        return "clicked"

    def _check_focus(self, hit: Any, stop: Any) -> None:
        """Both a click and Select All can cause the application to redirect subsequent keys."""
        _check(stop)
        if not _same_field(self.hands.focused(), hit):
            raise Changed()
        _check(stop)

    def _do_type(self, act: Act, hit: Any, stop: Any) -> str:
        by_value = bool(set(act.text) & {"\n", "\t"}) and not _native_document(hit)
        # Filling a field through its pattern leaves the focus elsewhere, where Enter would then go.
        typed = act.submit and self.input_allowed and not by_value
        if not typed and self._pattern(act, hit, "set_text" if act.clear else "fill_empty", stop, act.text):
            return "the field now holds the text"
        if by_value:
            raise CannotAct("That field takes one line at a time.")
        self._need_input()
        if act.point:
            self.hands.click(*act.point, "left", 1, stop)
        cancel = stop.cancel
        stop = _DispatchGuard(cancel, lambda: self._check_focus(hit, cancel))
        _check(stop)
        if act.clear:
            self.hands.press("ctrl+a", stop)
            _check(stop)
        try:
            sent = self.hands.type_text(act.text, stop)
        except RequestCancelled as exc:
            # Windows accepts text in batches. A previous batch may already be visible.
            raise ActionOutcomeUnknown("Typing was interrupted.") from exc
        if sent < len(act.text):
            raise ActionOutcomeUnknown("Typing was interrupted.")
        return "typed"

    def _do_key(self, act: Act, _hit: Any, stop: Any) -> str:
        self._need_input()
        self.hands.press(act.text, stop)
        return "pressed"

    def _do_scroll(self, act: Act, hit: Any, stop: Any) -> str:
        for index in range(max(1, abs(act.notches) // 3)):
            try:
                _check(stop)
                if not self._pattern(act, hit, "scroll_down" if act.notches > 0 else "scroll_up", stop):
                    if index:
                        raise ActionOutcomeUnknown("Scrolling was interrupted.")
                    self._need_input()
                    self.hands.scroll(*(act.point or _centre(hit.chain[0].rect)), act.notches, stop)
                    return "scrolled"
            except (Changed, RequestCancelled, CannotAct) as exc:
                if index:
                    raise ActionOutcomeUnknown("Scrolling was interrupted.") from exc
                raise
        return "scrolled"

    def _do_drag(self, act: Act, _hit: Any, stop: Any) -> str:
        self._need_input()
        self.hands.drag(act.point, act.end, stop)
        return "dragged"
