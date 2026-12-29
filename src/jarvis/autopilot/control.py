"""Carrying out one action of a Control session, and saying first how safe it is.

An action is judged by the control Windows reports at the point or with the focus right now, never by what the model or
the screen calls it. It is then done through the control's own UI Automation patterns, or with the real pointer and
keyboard when ``autopilot_input_enabled`` allows. ``Hands`` is everything this needs from Windows. See
``autopilot.spec.md``, Safety.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional, Tuple

from ..debug import debug_log
from .observer import Observation, Target

CLICKS = {"click": ("left", 1), "double": ("left", 2), "right": ("right", 1)}
APP, SITE, WAIT = "app", "site", "wait"
MAX_TEXT = 4000
MAX_NOTCHES = 20
_CLIP = 60
_FRESH_SEC = 0.4      # a judged control this recent is acted on without asking Windows again

SAFE, CONFIRM, DIALOG, DENY = "SAFE", "CONFIRM_VOICE", "CONFIRM_DIALOG", "DENY"

# Process names, compared without ``.exe``.
_SECURITY = frozenset({"consent", "credentialuibroker", "logonui", "lsass", "securityhealthui", "securityhealthhost",
                       "useraccountcontrolsettings"})
_CONSOLES = frozenset({"cmd", "conhost", "openconsole", "windowsterminal", "wt", "powershell", "pwsh",
                       "powershell_ise", "wsl", "wslhost", "bash", "mintty", "alacritty", "wezterm-gui", "kitty",
                       "tabby", "hyper", "putty", "python", "pythonw", "py", "node", "regedit", "mmc", "wscript",
                       "cscript"})
_BROWSERS = frozenset({"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc", "chromium", "helium",
                       "zen", "librewolf", "waterfox"})
_SYSTEM_SEARCH = frozenset({"searchhost", "searchapp", "startmenuexperiencehost"})
_PRESSABLE = frozenset({"button", "splitbutton", "hyperlink", "menuitem", "checkbox", "radiobutton", "tabitem",
                        "listitem", "treeitem", "dataitem", "combobox", "headeritem", "image", "text", "custom"})
_ROWS = frozenset({"listitem", "treeitem", "dataitem"})  # a long one is content, such as a message with its subject
_ROW_WORDS = 4
_FIELDS = frozenset({"edit", "combobox", "document", "spinner"})
_HARMLESS_UNNAMED = frozenset({"edit", "combobox", "slider", "scrollbar", "spinner", "tab", "titlebar"})
_PROGRAM_ENDINGS = (".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".scr", ".reg", ".com", ".lnk")
_WEB_ROOT = "RootWebArea"
_RUN_DIALOG_CLASS = "#32770"

# Keys and chords that move, select, edit text or switch views, and can be undone or closed again.
_PLAIN_KEYS = frozenset({"tab", "esc", "backspace", "home", "end", "pageup", "pagedown", "left", "up", "right", "down",
                         "space", "f2", "f3", "f5", "f6", "f11"})
_CTRL_KEYS = frozenset("a b c e f g h i k l n o p r s t u v x y z 0 minus equals tab home end left right up down "
                       "pageup pagedown".split())
_WIN_KEYS = frozenset("d e i s tab left right up down".split())


class Changed(Exception):
    """What was looked at is no longer there: look again before acting."""


class CannotAct(Exception):
    """The action cannot be done; the message says why in plain words."""


@dataclass(frozen=True)
class Act:
    """One checked action with its place on the screen in physical pixels."""
    kind: str                                     # click, double, right, type, key, scroll, drag, app, site or wait
    point: Optional[Tuple[int, int]] = None
    target: Optional[Target] = None
    text: str = ""                                # what to type, press, open or visit
    notches: int = 0                              # down is positive
    end: Optional[Tuple[int, int]] = None
    clear: bool = False                           # typing replaces what the field holds

    @property
    def cursor(self) -> str:
        return {"type": "type", "key": "type", "scroll": "scroll"}.get(
            self.kind, "click" if self.kind in CLICKS else "move")


@dataclass(frozen=True)
class Judgement:
    tier: str
    action: str = ""             # for the question and the approval: what is done, naming the real control
    reason: str = ""
    blind: bool = False          # Windows does not say what is there; one yes covers the window for the request


class Hands:
    """Windows, as an action needs it, so tests can stand in for it."""

    def hit(self, x: int, y: int) -> Any:
        from ..platform.windows import control_actions
        return control_actions.hit_test(x, y)

    def focused(self) -> Any:
        from ..platform.windows import control_actions
        return control_actions.focused()

    def act(self, x: int, y: int, kind: str, name: str, action: str, text: Optional[str] = None) -> str:
        from ..platform.windows import control_actions
        return control_actions.act(x, y, kind, name, action, text)

    def process_of(self, hwnd: int) -> int:
        from ..platform.windows import ui_automation
        return ui_automation._window_pid_of(hwnd)

    def bring_front(self, hwnd: int) -> None:
        """Give the window the focus when one of Jarvis's own has it, as after a request typed in the chat."""
        from ..platform.windows import ui_automation, windows_mgmt
        front = ui_automation._foreground_hwnd()
        if front != hwnd and ui_automation._window_pid_of(front) in self.own_processes():
            windows_mgmt._focus_window(hwnd)

    def window_class(self, hwnd: int) -> str:
        import win32gui
        return win32gui.GetClassName(hwnd)

    def own_processes(self) -> set:
        from ..platform.windows import ui_automation
        return ui_automation._own_pids()

    def click(self, x: int, y: int, button: str, count: int) -> None:
        from ..platform.windows import pointer_input
        pointer_input.click(x, y, button, count)

    def drag(self, start: Tuple[int, int], end: Tuple[int, int], stop: Any) -> None:
        from ..platform.windows import pointer_input
        pointer_input.drag(*start, *end, stop)

    def scroll(self, x: int, y: int, notches: int) -> None:
        from ..platform.windows import pointer_input
        pointer_input.scroll(x, y, notches)

    def type_text(self, text: str, stop: Any) -> int:
        from ..platform.windows import pointer_input
        return pointer_input.type_text(text, stop)

    def press(self, chord: str) -> None:
        from ..platform.windows import pointer_input
        pointer_input.press(chord)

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
    return not any(e.automation_id == _WEB_ROOT for e in hit.chain)


def _centre(rect: Any) -> Tuple[int, int]:
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


class Executor:
    def __init__(self, cfg: Any, hands: Any = None):
        self._cfg = cfg
        self.hands = hands or Hands()
        self._judged: Tuple[Any, Any, float] = (None, None, 0.0)

    def use(self, cfg: Any) -> None:
        self._cfg = cfg

    @property
    def input_allowed(self) -> bool:
        return getattr(self._cfg, "autopilot_input_enabled", False) is True

    # -- judging --------------------------------------------------------------------------------------------------

    def _look(self, act: Act) -> Any:
        """The controls at the action's point, or with the focus when it has none."""
        judged, hit, when = self._judged
        if judged is act and time.monotonic() - when < _FRESH_SEC:
            return hit
        hit = self.hands.hit(*act.point) if act.point else self.hands.focused()
        if hit is None or not hit.chain:
            raise Changed()
        self._judged = (act, hit, time.monotonic())
        return hit

    @staticmethod
    def _element(act: Act, hit: Any) -> Any:
        """The control the look named, when Windows still reports it there."""
        if act.target is None:
            return None
        return next((e for e in hit.chain if e.kind == act.target.kind and _same(e.name, act.target.name)), None)

    def _where(self, act: Act, observation: Observation, hit: Any) -> Optional[Judgement]:
        """Why nothing may be done in this window at all, or ``None``."""
        process = _stem(hit.process)
        if hit.pid in self.hands.own_processes():
            return Judgement(DENY, reason="That is one of my own windows.")
        if hit.elevated or process in _SECURITY:
            return Judgement(DENY, reason="Windows protects that window, so you have to do that yourself.")
        if hit.hwnd != observation.hwnd and hit.pid != self.hands.process_of(observation.hwnd):
            raise Changed()  # something else covers the point or has taken the focus
        if any(e.password for e in hit.chain):
            return Judgement(DENY, reason="That is a password field, so you have to fill it in yourself.")
        if act.kind in ("type", "key", "drag", "right"):  # a right-click pastes into a console
            if process in _CONSOLES:
                return Judgement(DENY, reason="I do not type into terminals or script consoles.")
            if process == "explorer" and self.hands.window_class(hit.hwnd) == _RUN_DIALOG_CLASS:
                return Judgement(DENY, reason="I do not type into the Run box.")
        return None

    def judge(self, act: Act, observation: Observation) -> Judgement:
        """How safe ``act`` is on the screen as it is now. Raises ``Changed`` when the screen is another one."""
        if act.kind == WAIT:
            return Judgement(SAFE)
        if act.point is None:
            self.hands.bring_front(observation.hwnd)
        self._judged = (None, None, 0.0)
        hit = self._look(act)
        refused = self._where(act, observation, hit)
        if refused is not None:
            return refused
        where = f" in {_clip(observation.application)}" if observation.application else ""
        if act.kind in CLICKS:
            return self._judge_click(act, observation, hit, where)
        if act.kind == "type":
            if hit.chain[0].kind not in _FIELDS and act.target is None:
                raise CannotAct("No text field has the focus.")
            return self._judge_enter(hit, where) if "\n" in act.text else Judgement(SAFE)
        if act.kind == "key":
            return self._judge_key(act, hit, where)
        if act.kind == "drag":
            return Judgement(CONFIRM, f"drag something{where}")
        return Judgement(SAFE)

    def _judge_click(self, act: Act, observation: Observation, hit: Any, where: str) -> Judgement:
        if act.kind == "right":
            return Judgement(SAFE)  # it opens a menu, whose items are judged when they are chosen
        element = self._element(act, hit)
        pressed = element or next((e for e in hit.chain if e.kind in _PRESSABLE and e.name), None)
        named = [e.name for e in hit.chain if e.kind in _PRESSABLE and e.name
                 and (e.kind not in _ROWS or len(e.name.split()) <= _ROW_WORDS)]
        if act.target is not None and act.target.name and act.target.kind not in _ROWS | _FIELDS:
            named.append(act.target.name)
        verb = "double-click" if act.kind == "double" else "click"
        for name in named:
            risky = self._judge_name(name, observation)
            if risky:
                return Judgement(risky, f'{verb} "{_clip(name)}"{where}')
        if act.kind == "double" and any(n.casefold().endswith(_PROGRAM_ENDINGS) for n in named):
            return Judgement(CONFIRM, f'run "{_clip(named[0])}"')
        if not named and (pressed is None or not pressed.name):
            inner = hit.chain[0]
            editor = inner.kind == "document" and inner.automation_id != _WEB_ROOT
            if inner.kind not in _HARMLESS_UNNAMED and not editor:
                return Judgement(CONFIRM, f"click things I cannot identify{where} for this request", blind=True)
        return Judgement(SAFE)

    @staticmethod
    def _judge_name(name: str, observation: Observation) -> str:
        from ..tools.builtin.windows.ui_control import is_generic_accept, is_irreversible, needs_dialog
        if needs_dialog(name):
            return DIALOG
        if is_irreversible(name):
            return CONFIRM
        if is_generic_accept(name) and (any(is_irreversible(t.name) for t in observation.targets)
                                        or any(is_irreversible(t) for t in observation.texts)):
            return CONFIRM
        return ""

    def _judge_enter(self, hit: Any, where: str) -> Judgement:
        """Enter sends messages and forms. It is routine only where it cannot."""
        from ..tools.builtin.windows.ui_control import is_search_field
        focus, process = hit.chain[0], _stem(hit.process)
        web = focus.in_document
        if (process in _SYSTEM_SEARCH or (process in _BROWSERS and focus.kind in ("edit", "combobox") and not web)
                or is_search_field(focus.name) or focus.automation_id == "SearchEditBox"
                or (focus.kind == "document" and _native_document(hit))):
            return Judgement(SAFE)
        return Judgement(CONFIRM, f"press Enter{where}")

    def _judge_key(self, act: Act, hit: Any, where: str) -> Judgement:
        from ..platform.windows import input_control
        try:
            chord = input_control.parse_chord(act.text)
        except ValueError:
            raise CannotAct("I do not know that key.") from None
        keys = set(chord)
        if "win" in keys and keys & {"r", "x"}:
            return Judgement(DENY, reason="I do not use the Run box or the system menu.")
        if chord in (("enter",), ("space",)):
            focus = hit.chain[0]
            if focus.kind in _PRESSABLE - {"combobox"} and focus.name:
                risky = self._judge_name(focus.name, Observation(0, "", (0, 0, 0, 0), ()))
                return Judgement(risky, f'press {chord[0]} on "{_clip(focus.name)}"{where}') if risky else Judgement(SAFE)
            if chord == ("enter",):
                return self._judge_enter(hit, where)
        plain = keys - {"shift"}
        routine = (len(plain) == 1 and (plain <= _PLAIN_KEYS or next(iter(plain)) not in ("enter", "delete")
                                        and len(next(iter(plain))) == 1)
                   or "ctrl" in plain and len(plain) == 2 and next(iter(plain - {"ctrl"})) in _CTRL_KEYS
                   or "win" in plain and len(plain) == 2 and next(iter(plain - {"win"})) in _WIN_KEYS
                   or plain in ({"alt", "left"}, {"alt", "right"}, {"alt", "tab"}))
        if routine and not input_control.is_destructive(chord):
            return Judgement(SAFE)
        return Judgement(CONFIRM, f"press {'+'.join(chord)}{where}")

    # -- acting ---------------------------------------------------------------------------------------------------

    def _need_input(self) -> None:
        if not self.input_allowed:
            raise CannotAct("That needs the real mouse and keyboard, which are off. You can allow them in Settings, "
                            "under Autopilot.")

    def perform(self, act: Act, observation: Observation, stop: Any) -> str:
        """Do a judged action once and say what was done, for the model. Raises ``Changed`` or ``CannotAct``."""
        if act.kind == WAIT:
            return "waited"
        hit = self._look(act)
        if self._where(act, observation, hit) is not None:
            raise CannotAct("That window is protected.")
        self._judged = (None, None, 0.0)
        done = getattr(self, "_do_" + ("click" if act.kind in CLICKS else act.kind))(act, hit, stop)
        debug_log(f"acted: {act.kind} ({done})", "autopilot")
        return done

    def _pattern(self, act: Act, hit: Any, action: str, text: Optional[str] = None) -> bool:
        """Try the control's own pattern. ``False`` when it has none."""
        element = self._element(act, hit) or next((e for e in hit.chain if e.kind in _PRESSABLE | _FIELDS), None)
        if element is None:
            return False
        x, y = act.point or _centre(element.rect)
        try:
            outcome = self.hands.act(x, y, element.kind, element.name, action, text)
        except ValueError:
            raise CannotAct("Windows protects that control.") from None
        if outcome == "changed":
            raise Changed()
        return outcome == "done"

    def _do_click(self, act: Act, hit: Any, _stop: Any) -> str:
        button, count = CLICKS[act.kind]
        if act.kind == "click" and self._pattern(act, hit, "click"):
            return "done"
        self._need_input()
        self.hands.click(*act.point, button, count)
        return "clicked"

    def _do_type(self, act: Act, hit: Any, stop: Any) -> str:
        if not self.input_allowed:
            if not self._pattern(act, hit, "set_text", act.text):
                self._need_input()
            return "the field now holds the text"
        if act.point:
            self.hands.click(*act.point, "left", 1)
            focus = self.hands.focused()
            # Text goes to whatever has the focus, so the click must have put it where it was judged to go.
            if focus is None or focus.pid != hit.pid or any(e.password for e in focus.chain):
                raise Changed()
        if act.clear:
            self.hands.press("ctrl+a")
        sent = self.hands.type_text(act.text, stop)
        return "typed" if sent >= len(act.text) else "typing was interrupted"

    def _do_key(self, act: Act, _hit: Any, _stop: Any) -> str:
        self._need_input()
        self.hands.press(act.text)
        return "pressed"

    def _do_scroll(self, act: Act, hit: Any, _stop: Any) -> str:
        if self.input_allowed:
            self.hands.scroll(*(act.point or _centre(hit.chain[0].rect)), act.notches)
            return "scrolled"
        for _ in range(max(1, abs(act.notches) // 3)):
            if not self._pattern(act, hit, "scroll_down" if act.notches > 0 else "scroll_up"):
                self._need_input()
        return "scrolled"

    def _do_drag(self, act: Act, _hit: Any, stop: Any) -> str:
        self._need_input()
        self.hands.drag(act.point, act.end, stop)
        return "dragged"
