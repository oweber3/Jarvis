"""The windows Control may reach on this look, and exact-handle operations on them."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
import time
import unicodedata

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..platform.windows import apps, displays, ui_automation as ui, windows_mgmt as wm
from ..platform.windows._bounded import ActionOutcomeUnknown, run_bounded
from ..utils.redact import redact
from .observer import OpenWindow, _app_key

MAX_WINDOWS = 20
OPERATIONS = ("switch", "move", "left", "right", "maximise", "minimise", "restore")
PLACED = ("move", "left", "right")
PLACES = {"left": (0, 0, .5, 1), "right": (.5, 0, .5, 1), "maximise": None}   # of a display, for a new window
SECURITY = frozenset({"consent", "credentialuibroker", "logonui", "lsass", "securityhealthui", "securityhealthhost",
                      "useraccountcontrolsettings"})


def _words(value):
    return apps.name_tokens(unicodedata.normalize("NFKC", value))


def _telling(request):
    """The words of a request that can tell one window from another. The small words of a language are short beside
    the longest one said, whichever language it is."""
    said = _words(request)
    longest = max(map(len, said), default=0)
    return {w for w in said if 2 * len(w) >= longest and (len(w) > 1 or not w.isascii())}


def _shared(title, telling):
    """What a brain may see of a caption: those words of it that the user said, in their order."""
    text = unicodedata.normalize("NFKC", title).casefold()
    return redact(" ".join(dict.fromkeys(w for w in re.findall(r"\w+", text) if w in telling)), 120)


def _allowed(cfg, own, hwnd, pid, process):
    """Check before reading a caption, and again before using the window. ``dialog`` is what holds it up."""
    facts = _permitted(cfg, own, hwnd, pid, process)
    if not facts:
        return None
    try:
        popup = ui.resolve_hwnd(str(hwnd))
        if popup == hwnd:
            return {**facts, "dialog": 0}
        its = ui._window_pid_of(popup)
        safe = its and _permitted(cfg, own, popup, its, ui.window_facts(popup)["process"])
        return {**facts, "dialog": popup if safe else -1}
    except Exception:  # A window can disappear during any lookup.
        return None


def _permitted(cfg, own, hwnd, pid, process):
    excluded = {_app_key(n) for n in getattr(cfg, "autopilot_excluded_apps", ()) or ()}
    if not pid or pid in own or not process or _app_key(process) in SECURITY | excluded:
        return None
    try:
        if ui._window_pid_of(hwnd) != pid or ui._process_elevated(pid, unknown=True):
            return None
        kind = ui._window_class(hwnd)
        if not kind or kind in ui.SHELL_WINDOW_CLASSES or (_app_key(process) == "explorer" and kind == "#32770"):
            return None
        facts = ui.window_facts(hwnd)
        if (_app_key(facts["application"]) in excluded or _app_key(facts["process"]) != _app_key(process)
                or ui._window_pid_of(hwnd) != pid):
            return None
        return facts
    except Exception:  # A window can disappear during any lookup.
        return None


def _read(cfg, front, words):
    own, facts = ui._own_pids(), {}
    wanted, telling = _words(words), _telling(words)

    def accept(hwnd, pid, process):
        found = _allowed(cfg, own, hwnd, pid, process)
        if found:
            facts[hwnd] = found
        return bool(found)

    try:
        monitors = displays.list_monitors()
    except OSError:
        monitors = []
    rows = []
    for w in wm.list_windows(accept=accept):
        info = facts[w.hwnd]
        title = _shared(w.title, telling - _words(info["application"]) - _words(w.process))
        rows.append(OpenWindow("", w.hwnd, w.pid, w.process, info["application"] or w.process, title,
                               info["state"], info["monitor"], info["dialog"],
                               displays.display_number(info["monitor"], monitors)))
    # Keep the front and matching windows even on a crowded desktop. Preserve Z order within each group.
    rows.sort(key=lambda w: (w.hwnd != front, not bool(w.title), not bool(_words(w.application) & wanted)))
    return tuple(replace(w, id=f"w{i}") for i, w in enumerate(rows[:MAX_WINDOWS], 1))


def listing(cfg, front, words):
    try:
        return run_bounded(lambda: _read(cfg, front, words), 2)
    except Exception as exc:
        debug_log(f"window list unavailable ({type(exc).__name__})", "autopilot")
        return ()


@dataclass(frozen=True)
class TabMove:
    """The full native strip order and selected runtime id before and after one adjacent swap."""
    before: tuple
    after: tuple


def foreground_chrome(windows):
    hwnd = ui._foreground_hwnd()
    return next((w for w in windows if w.hwnd == hwnd and not w.dialog and _app_key(w.process) == "chrome"), None)


def tab_focused(window, order, hit):
    """A page could intercept Chrome's shortcut. Only the native tab itself may have focus."""
    return bool(hit and hit.complete and hit.chain and (hit.hwnd, hit.pid) == (window.hwnd, window.pid)
                and _app_key(hit.process) == "chrome" and not hit.elevated
                and hit.chain[0].kind == "tabitem" and hit.chain[0].class_name == "Tab"
                and hit.chain[0].runtime_id == order[1] and not any(e.in_document for e in hit.chain))


def tab_order(cfg, window):
    """Read just ids and selection from the native Chrome strip. No titles or shared listing."""
    from ..platform.windows import browser_tabs

    def read():
        if not foreground_chrome((window,)):
            return None
        info = _allowed(cfg, ui._own_pids(), window.hwnd, window.pid, window.process)
        if not info or info["dialog"]:
            return None
        with browser_tabs._open_strip() as strip:
            elements = strip._elements(window.hwnd)
            if not 2 <= len(elements) <= browser_tabs.MAX_TABS:
                return None
            ids = tuple(browser_tabs._runtime_id(e) for e in elements)
            if not all(ids) or len(set(ids)) != len(ids):
                return None
            selected = [i for i, e in zip(ids, elements) if strip.client.pattern(e, "selectionitem").CurrentIsSelected]
            if len(selected) == 1 and foreground_chrome((window,)) and ui._window_pid_of(window.hwnd) == window.pid:
                return ids, selected[0]
        return None

    try:
        return run_bounded(read, 1)
    except Exception as exc:
        debug_log(f"tab order unavailable ({type(exc).__name__})", "autopilot")
        return None


def matching(windows, name, entry):
    """Never route by a window caption, or treat a shortcut with arguments as its host program."""
    if isinstance(entry, apps.Application):
        if entry.arguments.strip() or entry.uninstaller:
            return None
        stem = apps.launcher_stem(entry)
        if stem:
            return next((w for w in windows if _app_key(w.process) == _app_key(stem)), None)
    names = {_app_key(name), _app_key(getattr(entry, "name", ""))} - {""}
    return next((w for w in windows if names & {_app_key(w.application), _app_key(w.process)}), None)


def _destination(act, cfg):
    """The displays the window is on and goes to, and all of them. Raises ``ValueError`` for an unknown one."""
    w = act.window
    monitors = displays.list_monitors()
    current = next((m for m in monitors if m.device == w.monitor), None)
    if not current:
        raise ValueError()
    monitor = current
    if act.monitor == "other":
        if len(monitors) != 2:
            raise ValueError()
        monitor = next(m for m in monitors if m != current)
    elif act.monitor:
        monitor = displays.resolve_monitor(act.monitor, monitors, getattr(cfg, "windows_monitor_aliases", {}))
    return current, monitor, monitors


def bound(act, cfg, known):
    """``act`` with its display named outright. ``known`` keeps each window's destination for the request, so "other"
    never turns round once the window is there."""
    key = act.window.hwnd, act.window.pid
    if act.monitor == "other" and key in known:
        return replace(act, monitor=known[key])
    try:
        known[key] = _destination(act, cfg)[1].device
    except (ValueError, OSError):
        return act  # refused in plain words when it is done
    return replace(act, monitor=known[key])


def _placement(act, monitor):
    w = act.window
    if act.text == "move":
        return monitor, None, "maximise" if w.state == "maximised" else "restore"
    return monitor, displays.zone_rectangle(monitor, PLACES[act.text]), "restore"


def landing(act, front, cfg, known):
    """``act`` with the display its new window goes to named outright: the one asked for, or that of the window in
    front when the request began. ``known`` holds that display, because each new window comes to the front."""
    if not (act.place or act.monitor):
        return act
    try:
        monitors = displays.list_monitors()
        if "front" not in known:
            try:
                device = ui.window_facts(front or ui._foreground_hwnd())["monitor"]
            except Exception:  # Windows without a front window still has a primary display.
                device = ""
            known["front"] = next((m for m in monitors if m.device == device),
                                  None) or next(m for m in monitors if m.primary)
        monitor = known["front"]
        if act.monitor == "other":
            monitor, = (m for m in monitors if m != monitor)
        elif act.monitor:
            monitor = displays.resolve_monitor(act.monitor, monitors, getattr(cfg, "windows_monitor_aliases", {}))
    except (ValueError, OSError, StopIteration):
        from .control import CannotAct
        raise CannotAct("I cannot identify that display. Please specify a connected screen.") from None
    return replace(act, monitor=monitor.device)


def perform(act, cfg, stop):
    """Never look a disappeared handle up by name, or let its operation reach a replacement process."""
    from .control import CannotAct, Changed, _check
    w = act.window
    deadline, steps = time.monotonic() + 10, 0

    def before():
        """Ahead of every step: the request still stands, and the handle is still this window's."""
        nonlocal steps
        _check(stop)
        if time.monotonic() >= deadline or ui._window_pid_of(w.hwnd) != w.pid:
            raise Changed()
        steps += 1

    def run():
        _check(stop)
        try:
            current, monitor, monitors = _destination(act, cfg) if act.text in PLACED else (None, None, ())
        except (ValueError, OSError):
            raise CannotAct("I cannot identify that display. Please specify a connected screen.") from None
        info = _allowed(cfg, ui._own_pids(), w.hwnd, w.pid, w.process)
        if (not info or info["monitor"] != w.monitor or info["state"] != w.state
                or info["dialog"] != w.dialog or (info["application"] or w.process) != w.application):
            raise Changed()
        if w.dialog and (w.dialog < 0 or act.text != "switch"):
            raise CannotAct("That window is waiting for an answer to a dialog"
                            + (" that I may not use. Please answer it yourself." if w.dialog < 0 else "."))
        number = displays.display_number(monitor.device, monitors) if monitor else ""
        if act.text == "move" and monitor == current:
            return f"already on display {number}, nothing left to move"
        try:
            if monitor:
                wm.place_window(w.hwnd, *_placement(act, monitor), deadline=deadline, before=before)
            elif act.text == "switch":
                if not wm._focus_window(w.dialog or w.hwnd, before):
                    raise CannotAct("Windows did not let me switch to that window.")
            else:
                before()
                wm._show_window(w.hwnd, act.text)
        except (OSError, ValueError, RequestCancelled, Changed) as exc:
            if steps:
                raise ActionOutcomeUnknown("The window was only partly arranged.") from exc
            if isinstance(exc, (RequestCancelled, Changed)):
                raise
            if ui._window_pid_of(w.hwnd) != w.pid:
                raise Changed() from None
            raise CannotAct("Windows could not verify that window arrangement.") from None
        debug_log(f"window action verified ({act.text})", "autopilot")
        return "verified by Windows" + (f", now on display {number}" if number else "")

    return run_bounded(run, 12, mutating=True)
