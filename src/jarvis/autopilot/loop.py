"""Control: look, decide, act and look again until the user's request is done.

``ControlLoop`` belongs to one session at the level Control. The first look and its actions run on the thread of the
request, so a simple request is over when its reply comes. Anything longer goes on in a worker and says how it ended.
Every action is one call of the internal ``autopilotAction`` tool, so it passes central safety like any other: what
needs a confirmation waits for it, and is done once. See ``autopilot.spec.md``, Control.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, List, Optional, Tuple

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..platform.windows._bounded import ActionOutcomeUnknown
from ..tools.types import OUTCOME_UNKNOWN_REPLY
from . import destination, direct
from .brains import BrainError
from .control import (APP, CLICKS, CONFIRM, DENY, DESKTOP, DIALOG, SAFE, SITE, WAIT, WINDOW, Act, CannotAct, Changed, Judgement,
                      _field, _same_field, unidentified)
from .observer import CannotLook, Glance, MIN_NAMED_CONTROLS, Observation, Target, changed_share
from .planner import Step, told
from .windows import PLACES, bound, landing, matching

ACTION_TOOL = "autopilotAction"
MAX_IDLE = 3                 # looks in a row after which nothing had changed
MAX_REFUSED = 2
HISTORY = 16
ON_IT = "On it."
NOT_PLACED = "opened, but not where it was wanted; do not open it again"

_POLL_SEC = 0.03
_FIRST_CHANGE_SEC = 0.6      # how long an action may take to show at all
_SETTLE_SEC = 2.5
_CALM_SEC = 0.4             # controls that stand still this long are ready, although a picture may play on
_SPARSE, _SPARSE_SEC = 12, 1.0   # a page that has just come up with less on it than this may only be its frame
_FIND_AGAIN = 3              # times a control that has moved is looked up before the brain is asked
_LATE_SEC = 6.0             # how long something the brain named may take to come up
_ABSENT_SEC = 1.2           # it is not coming when the controls have stood still this long without it
_FOCUS_SEC = 0.6            # how long a shortcut may take to put the cursor in its field
_WINDOW_SEC = 6.0            # how long an application or website may take to come to the front
_WAIT_SEC = 1.0
_GAP_SEC = 0.04
_RECHECK_SEC = 0.25          # how old the last reading of a destination may be at dispatch
_VISIBLE_SHARE = 0.001       # of a small picture: more than a blinking caret

LOST = "I could not work out how to go on. Tell me what to do next."
NO_PROGRESS = "Nothing changes when I try, so I have stopped. Tell me how you would like to go on."
STEP_LIMIT = "That is as many steps as I take for one request. Tell me to carry on if it is not finished."


@dataclass
class _Work:
    """How far the loop has come with a request."""
    history: List[str] = field(default_factory=list)
    capture: bool = False        # the control list was not enough, so every look brings a picture
    last_window: Optional[Act] = None
    displays: dict = field(default_factory=dict)  # where this request puts each window
    idle: int = 0
    refused: int = 0
    asked: Optional[str] = None  # the action that waits for the user's answer
    typed_in: Any = None        # the field that last received text, as Windows reported it
    direct: tuple = ()          # only a local match may authorise an early placement


@dataclass
class _Pending:
    """One action on its way through central safety. Its token is all that the tool call carries."""
    token: str
    session: Any
    task: Any
    act: Act
    seen: Observation
    looked: float
    before: Optional[Glance]   # a named window is verified by handle, without a screen glance
    batch_hits: dict = field(default_factory=dict)
    judgement: Optional[Judgement] = None
    focus: Any = None           # before asking, never the approval dialog
    destination: Any = None     # whom or what the question named
    problem: Optional[Exception] = None
    done: Optional[str] = None
    running: bool = False
    question_logged: bool = False
    explained: bool = False
    question: str = ""           # spoken read-back, only for matching its own playback
    missing: int = 0             # looks in a row at which its question was gone


@dataclass(frozen=True)
class _ActionStop:
    """User input invalidates this action, including during a Windows lookup, without cancelling the task."""
    cancel: Any
    loop: "ControlLoop"
    looked: float
    trace: Any = None
    early: Any = None

    def is_set(self) -> bool:
        # Windows can take time to answer. Check takeover and cancellation after the lookup too.
        if self.early:
            from ..tools.confirmation import get_confirmation_store
            if self.early.cut or self.early.hold_moves or get_confirmation_store().has_pending():
                return True
        return (self.cancel.is_set() or self.loop._observer.locked() or not self.loop._watcher.alive
                or self.loop._user_at >= self.looked or self.cancel.is_set())


def _seems_changed(before: Optional[Glance], after: Optional[Glance]) -> bool:
    if before is None or after is None:
        return before is not after
    if not before.same_place(after) or before.controls != after.controls or before.texts != after.texts:
        return True
    return (before.thumb is not None and after.thumb is not None
            and changed_share(before.thumb, after.thumb) > _VISIBLE_SHARE)


def _spoken_action(act: Act) -> Act:
    """Listing ids and toggle state may change as a result of the very click we must not replay."""
    if act.target:
        return replace(act, target=replace(act.target, id="", state=""))
    if act.window:
        return replace(act, window=replace(act.window, id="", title="", state="", monitor=""))
    if act.kind == APP:
        return replace(act, text=act.text.casefold())
    return act


_CLICK_CHANGES = {("off", "on"), ("on", "off"), ("collapsed", "expanded"), ("expanded", "collapsed"),
                  ("", "selected")}


def _expected_effect(previous: Act, old: tuple, new: tuple) -> bool:
    """A toggle or edit may change the control it used, in place."""
    target = previous.target
    if target is None or not target.id.startswith("e"):
        return False
    kind, name, rect, state = old
    new_kind, new_name, new_rect, new_state = new
    if (kind, name, rect) != (target.kind, target.name, target.rect) or (kind, rect) != (new_kind, new_rect):
        return False
    if previous.kind == "type":
        return ((name == new_name and new_state == previous.text and "disabled" not in new_state)
                or (new_name == previous.text and state == new_state))
    return previous.kind == "click" and name == new_name and (state, new_state) in _CLICK_CHANGES


def _expected_change(before: Glance, after: Glance | None, previous: Act) -> bool:
    if after is None or not before.same_place(after) or before.texts != after.texts:
        return False
    if before.controls == after.controls:
        return True
    lost, gained = before.controls - after.controls, after.controls - before.controls
    return (len(lost) == len(gained) == 1
            and _expected_effect(previous, next(iter(lost)), next(iter(gained))))


def _same_focus(before: Any, after: Any, previous: Act) -> bool:
    if not before or not after or not before.chain or not after.chain:
        return False
    if before == after:
        return True
    old, new = before.chain[0], after.chain[0]
    updated = replace(old, name=new.name, state=new.state)
    return (replace(before, chain=(updated, *before.chain[1:])) == after
            and _expected_effect(previous, (old.kind, old.name, old.rect, old.state),
                                 (new.kind, new.name, new.rect, new.state)))


# These put the cursor in a field of the window itself, whatever the page is doing.
_TO_FIELD = frozenset({"ctrl+t", "ctrl+l", "ctrl+f", "alt+d", "ctrl+n", "f6"})


def _still_typing(previous: Act, act: Act, field: Any, now: Any, was: Optional[Glance], view: Optional[Glance]) -> bool:
    """Enter belongs to the text just typed while the cursor is still in its field, whatever a list of suggestions
    does. A window or dialog that came up in between has to be looked at first."""
    return bool(previous.kind == "type" and act.kind == "key" and act.text == "enter" and was and view
                and was.hwnd == view.hwnd and was.dialogs == view.dialogs
                and field and now and now.chain and _same_field(now, field))


def _verified(step: Step, before: Optional[Glance], after: Optional[Glance]) -> bool:
    """Finish locally only for a single visible state change on the intended control."""
    if before is None or after is None or not before.same_place(after) or before.texts != after.texts or len(step.actions) != 1:
        return False
    act = step.actions[0]
    target = act.target
    if act.kind != "click" or target is None or not target.id.startswith("e"):
        return False
    old, new = before.state_of(target), after.state_of(target)
    return (len(before.controls ^ after.controls) == 2 and (old, new) in _CLICK_CHANGES)


def _was_launched(result: Any) -> bool:
    """A window that came up in the wrong place is still open, so opening it again would make a second one."""
    try:
        return json.loads(result.reply_text or "").get("launch") == "accepted"
    except (ValueError, AttributeError):
        return False


class ControlLoop:
    def __init__(self, service: Any, executor: Any, planner: Any, observer: Any, run_tool: Callable[..., Any],
                 clock: Callable[[], float]):
        self._service, self._executor, self._planner, self._observer = service, executor, planner, observer
        self._run_tool, self._clock = run_tool, clock
        self._lock = threading.RLock()
        self._pending: Optional[_Pending] = None
        self.expired_question = False
        self._work: dict = {}                    # by the identity of the task it belongs to
        self._user_at = float("-inf")            # the user's last own input
        self._watcher: Any = None
        self._closed = threading.Event()

    # -- the user's own input -------------------------------------------------------------------------------------

    def watch(self) -> bool:
        self._watcher = self._executor.hands.watcher(self._user_input)
        return bool(self._watcher.start())

    def _user_input(self, hwnd: int = 0) -> None:
        if hwnd:
            from ..tools.confirmation import get_confirmation_store
            pending = self._pending
            if pending is not None:
                waiting = get_confirmation_store().pending_for_ref(pending.token)
                if waiting is not None and waiting.dialog_hwnd == hwnd:
                    return
        self._user_at = self._clock()

    def _resume_after(self) -> float:
        return int(getattr(self._service._cfg, "autopilot_resume_ms", 1500)) / 1000.0

    def _wait_for_the_user(self, session: Any, check: Callable[[], None]) -> None:
        """Hold while the user is using the mouse or the keyboard."""
        paused = False
        deadline = time.monotonic() + 60
        while self._clock() - self._user_at < self._resume_after():
            if time.monotonic() >= deadline:
                raise CannotAct("I stopped while you were using the mouse or keyboard. Ask me to carry on.")
            if not paused:
                paused = True
                if session.task:
                    session.task.trace.event("pause", reason="mouse or keyboard input")
                debug_log("paused: the user is using the mouse or keyboard", "autopilot")
                self._service._phase(session, "paused")
            check()
            self._closed.wait(_POLL_SEC)
        if not self._watcher.alive:
            raise CannotAct("I can no longer tell when you use the mouse or keyboard, so I have stopped.")

    # -- a request ------------------------------------------------------------------------------------------------

    def _checker(self, session: Any, task: Any) -> Tuple[Any, Callable[[], None]]:
        from .session import AnyCancel
        signal = AnyCancel(session.ended, task.cancel, self._closed, task.reply_cancel)

        def check() -> None:
            if signal.is_set():
                raise RequestCancelled()
            self._service._require(session, task)
        return signal, check

    def begin(self, session: Any, task: Any) -> Optional[str]:
        """Take on a new request: the words of the reply, empty when the work goes on, or ``None`` when it is not
        about the PC's windows."""
        with self._lock:
            before = dict(self._work)
            self.expired_question = False
            work = self._work[id(task)] = _Work(history=task.history)
        aside = False
        try:
            signal, check = self._checker(session, task)
            try:
                step, seen, looked = self._decide(session, task, work, signal, check, first_request=True)
                aside = step is not None and step.kind == "other" and not task.partial
                if task.partial and not work.direct and step is not None and step.kind == "act":
                    task.voice.prepared = task.instruction, step, seen, looked
            finally:
                if not aside:
                    self._drop_pending()  # a side question leaves an open question open
            if aside:
                with self._lock:
                    self._work.pop(id(task), None)
                return None
            if work.direct and step.actions and step.actions[0].kind in DESKTOP | {"key"}:
                words = self._arrange(session, task, work, step, seen, looked, check)
            else:
                words = "" if task.partial else self._advance(session, task, work, step, seen, looked, signal, check)
        except RequestCancelled:
            with self._lock:
                self._work.pop(id(task), None)
            raise
        except CannotAct as exc:
            words = str(exc)
        with self._lock:
            for key in before:
                self._work.pop(key, None)  # a side question keeps the request before it; a new request does not
        if task.partial:
            self._rest(session, work)
            return ""
        if words is None:
            self._spawn(session, task, work)
            return ON_IT if task.typed else ""
        self._rest(session, work)
        task.trace.result(work, words)
        return words

    def go_on(self, session: Any, task: Any) -> None:
        """Carry on with a request that a side question interrupted."""
        with self._lock:
            work = self._work.get(id(task))
        if work is None:
            return
        if work.asked is None:
            self._spawn(session, task, work)
        else:
            self._service._phase(session, "asking")

    def _spawn(self, session: Any, task: Any, work: _Work) -> None:
        threading.Thread(target=self._run, args=(session, task, work), daemon=True, name="autopilot-control").start()

    def _run(self, session: Any, task: Any, work: _Work) -> None:
        signal, check = self._checker(session, task)
        words: Optional[str] = None
        try:
            while words is None:
                step, seen, looked = self._decide(session, task, work, signal, check)
                words = self._advance(session, task, work, step, seen, looked, signal, check)
            check()
        except RequestCancelled:
            return
        except (CannotLook, CannotAct, BrainError) as exc:
            task.trace.exception(exc)
            words = str(exc)
        except Exception as exc:  # noqa: BLE001 - the request ends, the session does not
            task.trace.exception(exc)
            debug_log(f"control stopped ({type(exc).__name__})", "autopilot")
            words = LOST
        if self._service._is_current(session, task):
            self._rest(session, work)
            if not signal.is_set():
                task.progress.stop()
                task.trace.result(work, words)
                task.trace.event("reply", say=words)
                self._service._deliver_text(words, session)

    def _rest(self, session: Any, work: _Work) -> None:
        with self._lock:
            if work.asked is None:
                self._work = {k: w for k, w in self._work.items() if w is not work}
        self._service._phase(session, "asking" if work.asked else "listening")

    # -- one round ------------------------------------------------------------------------------------------------

    def _window_plan(self, session, task, work, todo, data, check):
        """An exact application or site name needs only the permitted window list. No screen contents are needed."""
        done = task.voice.placed if task.voice else []
        self._service._phase(session, "looking")
        started = time.monotonic()
        looked = self._clock()
        windows = self._executor.hands.windows(self._service.cfg, 0, "")
        check()
        tab = any(c.name in data["active_tab"] and c.operation in direct.PLACEMENTS for c in todo)
        if tab:
            if len(todo) != 1 or done:
                return (Step("wait"), None, 0.) if task.partial else None
            actions = (direct.tab(todo[0], windows, self._executor, self._service.cfg),)
            check()
        else:
            actions = tuple(direct.resolve(c, windows) for c in todo)
        if None in actions:
            return None
        # Short audio can make Whisper repeat a whole clause several times, even across
        # consecutive passes. Bind the limit to the window so an alias cannot replay it.
        identities = [direct.identity(a) for a in (*(a for _, a in done), *actions)]
        if len(set(identities)) != len(identities):
            return (Step("wait"), None, 0.) if task.partial else None
        if task.steps + len(actions) > int(getattr(self._service.cfg, "autopilot_max_steps", 25)):
            return Step("say", STEP_LIMIT), None, 0.
        front = actions[0].window if tab else None
        seen = Observation(front.hwnd if front else 0, front.application if front else "",
                           (0, 0, 0, 0), (), windows=windows)
        work.direct = todo
        say = data["reply"]["switch" if todo[0].operation == "switch" else
                            "opened" if todo[0].operation == "open" else "placed"]
        step = Step("act", say, actions=actions, last=True)
        task.trace.direct(step, started, early=task.partial)
        return step, seen, looked

    def _arrange(self, session, task, work, step, seen, looked, check):
        """Every operation has its own token. Windows verifies the placement before another may start."""
        voice = task.voice
        for index, (command, act) in enumerate(zip(work.direct, step.actions)):
            check()
            if task.partial and (voice.cut or voice.hold_moves or command.operation not in direct.EARLY):
                return ""
            try:
                if index and act.window:
                    windows = self._executor.hands.windows(self._service.cfg, 0, "")
                    check()
                    fresh = direct.resolve(command, windows)
                    if not fresh or direct.identity(fresh) != direct.identity(act):
                        raise Changed()
                    act, seen = fresh, replace(seen, windows=windows)
                if act.window and self._user_at >= looked:
                    raise Changed()
                act = self._aimed(act, seen, work)
                task.steps += 1
                if voice:
                    voice.steps = task.steps
                session.active_at = self._clock()
                task.trace.action(act)
                result = self._do(session, task, work, act, seen, looked, None, {})
                if work.asked:
                    return result
            except ActionOutcomeUnknown:
                task.trace.unknown()
                if voice:
                    voice.interrupted = OUTCOME_UNKNOWN_REPLY
                return OUTCOME_UNKNOWN_REPLY
            except (Changed, CannotAct) as exc:
                reason = str(exc) or "The window changed, so I stopped."
                if voice:
                    voice.interrupted = reason
                return reason
            description = f"moved active Chrome tab {command.operation} one position" if act.tab_move else told(act)
            work.history.append(f"{description}: {result}")
            if result == NOT_PLACED:
                note = direct.phrases(self._service.cfg, task.language)["reply"]["unplaced"]
                if voice:
                    voice.note = note
                step = replace(step, say=note)
            if task.partial:
                voice.placed.append((command, act))
                debug_log("completed a verified placement during speech", "autopilot")
        check()
        return voice and voice.note or step.say

    def _aimed(self, act: Act, seen: Observation, work: _Work) -> Act:
        """A window or launch with its display named outright, once for the whole request."""
        if act.kind == WINDOW:
            return bound(act, self._service.cfg, work.displays) if act.monitor else act
        return landing(act, seen.hwnd, self._service.cfg, work.displays) if act.kind in (APP, SITE) else act

    def _decide(self, session: Any, task: Any, work: _Work, signal: Any, check: Callable[[], None], *,
                first_request: bool = False
                ) -> Tuple[Optional[Step], Optional[Observation], float]:
        """Look and ask the brain, once more with a picture when it wants one."""
        brain = session.brain
        work.direct = ()
        if task.voice and task.voice.interrupted:
            return Step("say", task.voice.interrupted), None, 0.
        data = direct.phrases(self._service.cfg, task.language) if first_request and task.own_words else {}
        after = None
        if data and task.voice and task.voice.placed:
            done = task.voice.placed
            remaining = direct.remaining(task.instruction, data, done)
            if remaining:
                task.instruction = remaining  # this reading alone, the next reading starts with the whole transcript
                after = done[-1][0]
            elif task.partial:
                return Step("wait"), None, 0.
            elif direct.parse(task.instruction, data) == tuple(c for c, _ in done):
                return Step("done", task.voice.note or data["reply"]["placed"]), None, 0.
            else:
                data = {}  # the full reading revised an earlier clause, let the model see that correction
        commands = direct.parse(task.instruction, data, partial=task.partial, after=after)
        if commands is not None:
            check()
            if task.voice:
                task.voice.prepared = None
            if task.partial:
                from ..tools.confirmation import get_confirmation_store
                moves = any(c.operation not in direct.OPENINGS for c in commands)
                if (not commands or commands[0].operation not in direct.EARLY
                        or task.voice.cut or task.voice.hold_moves or get_confirmation_store().has_pending()
                        or moves and self._user_at >= task.voice.began):
                    return Step("wait"), None, 0.
            if commands and commands[0].operation in (*direct.PLACEMENTS, *direct.OPENINGS, "switch"):
                if any(c.operation not in direct.OPENINGS for c in commands):
                    self._wait_for_the_user(session, check)
                check()
                planned = self._window_plan(session, task, work, commands, data, check)
                if planned:
                    return planned
                commands = None
        ready = task.voice.take(task.instruction) if task.voice and not task.partial else None
        if ready:
            debug_log("using the decision made while the user was speaking", "autopilot")
            return ready
        while True:
            check()
            if task.steps >= int(getattr(self._service._cfg, "autopilot_max_steps", 25)):
                return Step("say", STEP_LIMIT), None, 0.0
            self._wait_for_the_user(session, check)
            check()
            self._service._phase(session, "looking")
            looked = self._clock()
            sees = brain.sees_images
            first = task.voice.first_look() if task.voice and not work.capture else None
            if not commands and first and first[0] > self._user_at:
                looked, seen = first
            else:
                try:
                    options = {"controls_only": True} if commands and not work.capture else {}
                    seen = task.trace.look(self._observer, capture=work.capture, read_text=not sees,
                                           cancel=signal, **options)
                except CannotLook as exc:
                    # Another window can still be brought forward, and it may be all the user wants.
                    seen = Observation(0, "", (0, 0, 0, 0), (), unreadable=str(exc))
            check()
            if commands and not work.capture:
                started = time.monotonic()
                # Placing a background window does not focus it. A following "click Save"
                # could refer to that window or to the one the user is looking at.
                placed = task.voice.placed if task.voice else ()
                same_window = not placed or placed[-1][1].window and placed[-1][1].window.hwnd == seen.hwnd
                step = direct.control(commands[0], seen, data) if same_window else None
                if step:
                    task.trace.direct(step, started, early=False)
                    work.direct = commands
                    task.steps += 1
                    if task.voice:
                        task.voice.steps = task.steps
                    debug_log("exact Control target", "autopilot")
                    return step, seen, looked
                commands = None
                if self._observer.captures_allowed and sum(bool(t.name) for t in seen.targets) < MIN_NAMED_CONTROLS:
                    continue  # the normal look includes a picture if Windows says too little
            windows = self._executor.hands.windows(self._service.cfg, seen.hwnd,
                                                    task.instruction if task.own_words else "")
            if seen.unreadable and not windows:
                raise CannotLook(seen.unreadable)
            seen = replace(seen, windows=windows)
            check()
            self._service._phase(session, "thinking")
            task.steps += 1
            session.active_at = looked
            if task.voice:
                task.voice.steps = task.steps
            step = task.trace.decide(self._planner.act, brain, task.request(), seen, language=task.language,
                                     history=tuple(work.history[-HISTORY:]),
                                     can_look=self._observer.captures_allowed, cancel=signal)
            check()
            if step and step.actions and windows:
                step = replace(step, actions=tuple(self._reused(a, windows, task) for a in step.actions))
            if step and task.voice and task.voice.placed:
                rest = tuple(a for a in step.actions if not direct.repeated(a, task.voice.placed))
                if step.actions and not rest:
                    return Step("say", "I already made that move. What should I do next?"), None, 0.
                step = replace(step, actions=rest)
            if step is None or step.kind != "look":
                return step, seen, looked
            if seen.unreadable:
                raise CannotLook(seen.unreadable)
            if seen.captured or not self._observer.captures_allowed:
                return None, seen, looked
            work.capture = True

    def _reused(self, act: Act, windows: Any, task: Any) -> Act:
        """An application that is already open is brought forward or placed, not started a second time."""
        if act.kind != APP or act.new:
            return act
        request, identity = self._launch_request(act, task)
        window = matching(windows, act.text, identity[-1]) if request.tier.value == SAFE else None
        if window is None:
            return act
        operation = act.place or ("move" if act.monitor else "switch")
        return Act(WINDOW, text=operation, window=window, monitor="" if act.place == "maximise" else act.monitor)

    def _advance(self, session: Any, task: Any, work: _Work, step: Optional[Step], seen: Optional[Observation],
                 looked: float, signal: Any, check: Callable[[], None]) -> Optional[str]:
        """Do what was decided. Returns the words that end the request (or ask something), or ``None`` to go on."""
        if step is None:
            return LOST
        if step.kind != "act" or seen is None:
            if step.kind == "say" and task.voice:
                work.history.append(f"Jarvis said (context only, never approval): {step.say}")
            return step.say or LOST
        # These act on named windows and new ones, so nothing in the window in front can make them wrong.
        desktop = all(a.kind in DESKTOP for a in step.actions)
        # A placed window is verified by its handle. One that opens by itself can only be seen to come.
        watched = not desktop or any(a.kind != WINDOW and not (a.place or a.monitor) for a in step.actions)
        before = seen.baseline if work.direct else None
        if watched and before is None:
            before = self._observer.glance(picture=not work.direct, cancel=signal)
        if (not desktop and not seen.unreadable
                and (before is None or before.hwnd != seen.hwnd or before.rect != seen.rect)):
            task.trace.event("outcome", outcome="changed", reason="window changed")
            work.history.append("the window changed before anything was done")
            return self._stuck(work)
        if any(a.target and a.target.id.startswith("e") and a.target.state
               and before.state_of(a.target) != a.target.state for a in step.actions):
            task.trace.event("outcome", outcome="changed", reason="target changed state")
            work.history.append("a target changed state before anything was done")
            return self._stuck(work)
        complete = True
        # A batch can only continue while it still describes the same controls and focus.
        hands = self._executor.hands
        focus = hands.focused() if len(step.actions) > 1 and not desktop else None
        # A point can change parent without any visible change to the window or focus.
        # Keep only the points later actions could use, for this batch alone.
        batch_hits = {}
        for later in step.actions[1:]:
            for point in (later.point, later.end):
                if point and point not in batch_hits:
                    check()
                    batch_hits[point] = (self._executor.at_point(later, seen.hwnd)
                                         if point == later.point else hands.hit(*point))
        current = before
        judged_on = seen
        for index, act in enumerate(step.actions):
            if index and act.window:
                fresh = next((w for w in hands.windows(self._service.cfg, seen.hwnd, task.instruction if task.own_words else "")
                              if (w.hwnd, w.pid) == (act.window.hwnd, act.window.pid)), None)
                if fresh is None:
                    work.history.append(f"{told(act)}: not done, the window had gone")
                    complete = False
                    break
                act = replace(act, window=fresh)
                judged_on = replace(seen, windows=(fresh,))
            elif act.name or index and act.kind == "type" and step.actions[index - 1].kind == APP:
                opened = index and step.actions[index - 1].kind in (APP, SITE)
                came = not opened or not watched or self._appeared(before, signal, check)
                found = self._awaited(act, check, signal, step.actions[index - 1].kind == SITE if index else False) if came else None
                if found is None:
                    what = f'"{act.name}"' if act.name else "its text field"
                    task.trace.event("outcome", outcome="changed", reason="named control not found")
                    work.history.append(f"{told(act)}: not done, no single {what} came up")
                    complete = False
                    break
                act, judged_on, looked = found
                if act.kind == "click" and act.target.state in ("on", "off"):
                    # The brain did not know which. Pressing it could undo what the user wants.
                    work.history.append(f"{told(act)}: not done yet, it is {act.target.state} now")
                    complete = False
                    break
                seen, batch_hits = judged_on, {}
                before = current = seen.baseline or self._observer.glance(cancel=signal)
                focus = hands.focused()
            elif index and act.kind not in DESKTOP:
                # Only an unidentified point needs a local picture for a possible approval.
                picture = any(unidentified(batch_hits[p]) for p in (act.point, act.end) if batch_hits.get(p))
                next_view = self._observer.glance(picture=picture, cancel=signal)
                next_focus = hands.focused()
                previous = step.actions[index - 1]
                if previous.kind == "key" and previous.text in _TO_FIELD and act.kind == "type" and not act.point:
                    next_focus = self._field_ready(next_focus, focus, check)
                    if next_focus is not None:
                        next_view = self._observer.glance(cancel=signal) or next_view
                    follows = next_focus is not None and next_view is not None and next_view.hwnd == current.hwnd
                else:
                    follows = _still_typing(previous, act, work.typed_in, next_focus, current, next_view)
                if follows:
                    # What Enter does depends on the buttons there are now.
                    judged_on = self._refreshed(seen, next_view)
                elif (not (_same_focus(focus, next_focus, previous) and _expected_change(current, next_view, previous))
                      and act.target and all(a.target != act.target for a in step.actions[:index])
                      and (again := self._refound(act, current, next_view))):
                    judged_on, batch_hits = self._refreshed(seen, next_view), {}
                    act = replace(again, target=next(t for t in judged_on.targets if t.rect == again.target.rect
                                                     and (t.kind, t.name) == (again.target.kind, again.target.name)))
                elif not _same_focus(focus, next_focus, previous) or not _expected_change(current, next_view, previous):
                    task.trace.event("outcome", outcome="changed", reason="screen or focus changed")
                    work.history.append("the screen or focus changed, so the batch ended")
                    complete = False
                    break
                current, focus = next_view, next_focus
            if act.kind not in (APP, SITE):
                self._wait_for_the_user(session, check)
            if act.kind not in (APP, SITE) and self._user_at >= looked:
                work.history.append("the user used the mouse or keyboard, so the screen may have changed")
                return None  # look again with their change in it
            check()
            try:
                act = self._aimed(act, seen, work)
                task.trace.action(act)
                for attempt in range(_FIND_AGAIN):
                    try:
                        outcome = self._do(session, task, work, act, judged_on, looked, current, batch_hits)
                        break
                    except Changed:
                        # A list that is still loading pushes its rows about. The same control is worth one more try.
                        view = (self._observer.glance(cancel=signal) if act.kind in CLICKS and self._user_at < looked
                                and attempt + 1 < _FIND_AGAIN else None)
                        again = self._refound(act, before, view)
                        if again is None:
                            raise
                        debug_log("the target had moved; found it again", "autopilot")
                        act, current, batch_hits = again, view, {}
            except ActionOutcomeUnknown:
                task.trace.unknown()
                debug_log("action outcome unknown, ending the request", "autopilot")
                return OUTCOME_UNKNOWN_REPLY
            except Changed:
                task.trace.event("outcome", outcome="changed")
                if self._user_at >= looked:
                    work.history.append("the user took over during the action, check what happened before continuing")
                    return None
                debug_log("the target changed before the action; looking again", "autopilot")
                work.history.append(f"{told(act)}: not done, the control had moved or gone")
                complete = False
                break
            except CannotAct as exc:
                task.trace.event("outcome", outcome="refused", reason=str(exc))
                work.refused += 1
                if work.refused >= MAX_REFUSED:
                    return str(exc)
                work.history.append(f"{told(act)}: not possible ({exc})"
                                    + (" Say which field by its id or name." if act.kind == "type" and not act.point else ""))
                complete = False
                break
            if work.asked is not None:
                return outcome
            work.history.append(f"{told(act)}: {outcome}")
            complete = complete and outcome != NOT_PLACED  # the others still open, then the brain says what is left
            if index + 1 < len(step.actions):
                self._closed.wait(_GAP_SEC)
        check()
        if desktop and complete and step.last:
            if not watched:
                return step.say  # Windows confirmed every one of them
            if self._appeared(before, signal, check):
                return step.say
            work.history.append("nothing new came to the front yet")
            return self._stuck(work)
        if complete and step.actions[-1].kind == WINDOW:
            # A verified background placement can leave the front exactly as it was.
            # End the batch and use a fresh list and controls, including after a switch.
            current_window = _spoken_action(act)
            if current_window == work.last_window:
                return self._stuck(work)
            work.last_window = current_window
            work.idle = 0
            return None
        if all(a.kind == WINDOW for a in step.actions):
            return self._stuck(work)
        work.last_window = None
        self._service._phase(session, "looking")
        clicked = complete and bool(work.direct) and work.direct[0].operation == "click"
        if clicked:
            # A request for one click can acknowledge dispatch after one result check. Never infer
            # that the application finished its work, even if something on the screen changed.
            after = self._observer.glance(controls_only=True, cancel=signal)
            check()
            changed = after is not None and _seems_changed(before, after)
        else:
            changed, after = self._settle(before, signal, check, step.actions[-1].kind, picture=not work.direct)
        task.trace.event("screen", outcome="changed" if changed else "nothing changed")
        if work.direct and complete:
            if clicked and changed or _verified(step, before, after):
                return step.say
            return direct.phrases(self._service.cfg, task.language)["reply"]["unchanged"]
        if changed:
            work.idle = 0
            if step.last and complete and self._user_at < looked:
                if _verified(step, before, after):
                    return step.say
                debug_log("checking the outcome of the last action", "autopilot")
            return None
        if complete and step.actions[-1].kind != WAIT:
            work.history.append("nothing changed on the screen after that")
        return self._stuck(work)

    def _awaited(self, act: Act, check: Callable[[], None], signal: Any, paged: bool) -> Optional[tuple]:
        """The action on the one control of its name once that is on the screen and stands still, with that look, or
        ``None``. Without a name: once the cursor is in a text field."""
        fields = ("edit", "document", "combobox")
        wanted = " ".join(act.name.casefold().split())
        began = still_since = found_at = time.monotonic()
        last = place = None
        while True:
            looked = self._clock()
            try:
                view = self._observer.look(controls_only=True, cancel=signal)
            except CannotLook:  # a window that is still opening
                view = None
            check()
            now = time.monotonic()
            controls = view and view.targets
            blank = paged and view is not None and view.baseline is not None and not view.baseline.page
            if view is None or controls != last or blank:
                last, still_since = controls, now
            chosen = None
            if view is not None and wanted:
                named = [t for t in view.targets if t.kind in fields] if act.kind == "type" else [
                    t for t in view.targets if t.kind not in ("text", "edit", "document")]
                same = [t for t in named if " ".join(t.name.casefold().split()) == wanted]
                chosen = same[0] if len(same) == 1 and "disabled" not in same[0].state else None
            elif view is not None:
                focus = self._executor.hands.focused()
                chosen = _field(focus) if focus and focus.chain and focus.hwnd == view.hwnd else None
            where = chosen and (view.hwnd, chosen.kind, tuple(chosen.rect))
            if where != place:
                place, found_at = where, now
            if chosen and now - found_at >= _CALM_SEC / 2:
                if not wanted:
                    return act, view, looked
                left, top, right, bottom = chosen.rect
                return replace(act, target=chosen, point=((left + right) // 2, (top + bottom) // 2)), view, looked
            if now - began >= _LATE_SEC or not chosen and now - still_since >= _ABSENT_SEC:
                return None
            self._closed.wait(_POLL_SEC)

    @staticmethod
    def _refound(act: Act, before: Optional[Glance], view: Optional[Glance]) -> Optional[Act]:
        """The action on the same control where it is now, or ``None`` when that is not certain: only one of its kind,
        name and state, in the same window without a new dialog, and most of what was there still is."""
        target = act.target
        if (before is None or view is None or target is None or not target.id.startswith("e") or not target.name
                or act.kind not in (*CLICKS, "type") or before.hwnd != view.hwnd or before.dialogs != view.dialogs):
            return None
        was, now = ({(kind, name) for kind, name, _, _ in g.controls} for g in (before, view))
        found = [rect for kind, name, rect, state in view.controls
                 if (kind, name, state) == (target.kind, target.name, target.state)]
        if len(found) != 1 or 2 * len(was & now) < len(was):
            return None
        left, top, right, bottom = found[0]
        return replace(act, target=replace(target, rect=found[0]), point=((left + right) // 2, (top + bottom) // 2))

    def _field_ready(self, now: Any, before: Any, check: Callable[[], None]) -> Any:
        """The focus once a shortcut has put the cursor in a field of the window itself, not of the page, or ``None``."""
        deadline = time.monotonic() + _FOCUS_SEC
        while True:
            if (now and now.chain and now.chain[0].kind in ("edit", "combobox")
                    and not any(e.in_document for e in now.chain) and (before is None or now.pid == before.pid)):
                return now
            if time.monotonic() >= deadline:
                return None
            self._closed.wait(_POLL_SEC)
            check()
            now = self._executor.hands.focused()

    @staticmethod
    def _refreshed(seen: Observation, view: Glance) -> Observation:
        """The look with the controls there are now, for judging what a key would do."""
        targets = tuple(Target(f"e{n}", kind, name, rect, state)
                        for n, (kind, name, rect, state) in enumerate(sorted(view.controls), 1))
        return replace(seen, targets=targets, texts=view.texts)

    def _appeared(self, before: Optional[Glance], signal: Any, check: Callable[[], None]) -> bool:
        """Whether an application or site has come up. How far it has loaded does not matter to who asked for it."""
        deadline = time.monotonic() + _WINDOW_SEC
        while True:
            now = self._observer.glance(cancel=signal)
            check()
            if _seems_changed(before, now):
                return True
            if time.monotonic() >= deadline:
                return False
            self._closed.wait(_POLL_SEC)

    @staticmethod
    def _stuck(work: _Work) -> Optional[str]:
        work.idle += 1
        return NO_PROGRESS if work.idle >= MAX_IDLE else None

    def _settle(self, before: Optional[Glance], signal: Any, check: Callable[[], None], kind: str, *, picture=True
                ) -> Tuple[bool, Optional[Glance]]:
        """Report progress and the settled screen. Controls that stand still are enough: a video or an animation
        beside them never would."""
        first_change = _WINDOW_SEC if kind in (APP, SITE) else _FIRST_CHANGE_SEC
        if kind == WAIT:
            first_change += _WAIT_SEC
        began = time.monotonic()
        last, changed, calm, loading = before, False, None, kind == SITE
        next_read = began
        while True:
            # A requested wait can end as soon as the new screen settles. Poll less often while it is loading.
            if kind == WAIT and not changed:
                self._closed.wait(4 * _POLL_SEC)
            else:
                self._closed.wait(max(0., next_read - time.monotonic()))
            check()
            next_read = time.monotonic() + _POLL_SEC
            options = {} if picture else {"controls_only": True}
            # A picture tells whether anything happened at all. After that the controls say when it is over.
            now = self._observer.glance(picture=picture and not changed, cancel=signal, **options)
            check()
            waited = time.monotonic() - began
            if now is not None:
                steady = not _seems_changed(last, now)
                blank = (waited < _WINDOW_SEC and not now.page
                         and (kind == SITE or bool(before and before.page and before.hwnd == now.hwnd)))  # its browser stands still while it loads
                loading = loading or blank
                need = _SPARSE_SEC if loading and 0 < now.page < _SPARSE else _CALM_SEC
                still = (last is not None and last.same_place(now) and last.controls == now.controls
                         and last.texts == now.texts)
                calm = (calm or time.monotonic()) if still else None
                changed = changed or _seems_changed(before, now)
                last = now
                if changed and not blank and (steady and need == _CALM_SEC
                                              or calm and time.monotonic() - calm >= need):
                    return _seems_changed(before, now) or not steady, now
                if blank and changed:
                    continue
            if waited >= first_change and not changed or waited >= max(_SETTLE_SEC, first_change):
                return changed, None

    # -- one action -----------------------------------------------------------------------------------------------

    def _do(self, session: Any, task: Any, work: _Work, act: Act, seen: Observation, looked: float,
            before: Optional[Glance], batch_hits: dict) -> str:
        """Take one action through central safety. Returns what came of it, or the question to ask with
        ``work.asked`` set. Raises ``Changed`` and ``CannotAct``."""
        if act.kind == WAIT:
            task.trace.event("outcome", outcome="done", method="waited")
            return "waited"  # the normal settle loop watches for readiness
        self._service._phase(session, "acting")
        signal, check = self._checker(session, task)
        check()
        pending = _Pending(uuid.uuid4().hex, session, task, act, seen, looked, before, batch_hits)
        with self._lock:
            self._pending = pending
        from ..reply.cancellation import cancel_scope
        try:
            with cancel_scope(signal):
                result = self._run_tool(ACTION_TOOL, {"token": pending.token}, task, pending.token)
        except RequestCancelled:
            self._drop_pending(pending)
            # The registry checks cancellation again *after* the tool has finished. The final
            # reading can arrive there. Preserve the actual Windows result for this utterance.
            if task.partial and task.trace.uncertain:
                raise ActionOutcomeUnknown() from None
            if task.partial and pending.done is not None:
                return pending.done
            raise
        if result.outcome_unknown:
            self._forget(pending)
            raise ActionOutcomeUnknown()
        if pending.problem is not None:
            self._forget(pending)
            raise pending.problem
        if pending.done is not None:
            self._forget(pending)
            work.typed_in = pending.judgement.hit if act.kind == "type" else None
            return pending.done
        judged = pending.judgement
        if judged is not None and judged.tier not in (SAFE, DENY) and result.reply_text:
            if judged.tier == CONFIRM and not task.typed:
                from ..utils.redact import redact
                pending.question = redact(result.reply_text)
            work.asked = pending.token
            debug_log(f"waiting for the user's answer ({judged.tier})", "autopilot")
            return result.reply_text
        self._forget(pending)
        work.refused = MAX_REFUSED  # refused by the safety rules: no other way round is looked for
        raise CannotAct(judged.reason if judged is not None and judged.reason else
                        result.error_message or "I may not do that.")

    def _forget(self, pending: _Pending) -> None:
        with self._lock:
            if self._pending is pending:
                self._pending = None

    def _found(self, token: str) -> Optional[_Pending]:
        with self._lock:
            pending = self._pending
        if pending is None or pending.token != token or self._closed.is_set():
            return None
        return pending if self._service._is_current(pending.session, pending.task) else None

    @property
    def waiting_for_answer(self):
        pending = self._pending
        return bool(pending and pending.question and not pending.running)

    def asking(self, question):
        """The current session owns this question, including while its reply is being played."""
        return self._found(question.execution_context.get("request_ref"))

    def judge(self, token: str) -> Judgement:
        """How safe the action behind ``token`` is, for ``autopilotAction``."""
        pending = self._found(token)
        if pending is None:
            return Judgement(DENY, "act in Autopilot", "That action is no longer wanted.")
        # The approval path asks central safety again. It must get the original
        # question, even if the replacement control would be routine.
        with self._lock:
            if pending.judgement is not None:
                return pending.judgement
        act = pending.act
        try:
            if act.kind in (APP, SITE):
                judgement = self._launch_judgement(act, pending.task)
            else:
                signal, _ = self._checker(pending.session, pending.task)
                stop = _ActionStop(signal, self, pending.looked, pending.task.trace,
                                   pending.task.voice if pending.task.partial else None)
                try:
                    judgement = self._executor.judge(act, pending.seen, stop)
                except RequestCancelled:
                    if signal.is_set():
                        raise
                    raise Changed() from None  # the user took over
                for point, hit in ((act.point, judgement.hit), (act.end, judgement.destination)):
                    if point in pending.batch_hits and pending.batch_hits[point] != hit:
                        raise Changed()
            pending.task.trace.safety(judgement)
            if pending.task.partial and (judgement.tier != SAFE or not (act.kind == WINDOW or act.tab_move or act.place)):
                return Judgement(DENY, reason="That action needs the finished instruction.")
            if judgement.tier in (CONFIRM, DIALOG) and act.kind not in (APP, SITE, WINDOW):
                pending.focus = self._executor.hands.focused()
                pending.destination = self._destination(pending, judgement)
        except (Changed, CannotAct) as exc:
            pending.problem = exc
            return Judgement(DENY, reason="I could not verify the target.")
        except Exception as exc:
            pending.task.trace.exception(exc)
            debug_log(f"control not identified ({type(exc).__name__})", "autopilot")
            return Judgement(DENY, reason="I could not verify the target.")
        with self._lock:
            if pending.judgement is None:
                pending.judgement = judgement
            judgement = pending.judgement
        if judgement.tier in (CONFIRM, DIALOG):
            point = act.point
            if not point and judgement.hit:
                left, top, right, bottom = judgement.hit.chain[0].rect
                point = (left + right) // 2, (top + bottom) // 2
            if point:
                self._service._show(pending.session, {"type": "cursor", "x": point[0], "y": point[1],
                                                     "action": act.cursor}, pending.task)
        return judgement

    def _destination(self, pending: _Pending, judged: Judgement) -> Any:
        """Read now, not from the look: an earlier action of the batch may have filled the recipient in."""
        if judged.effect not in destination.EFFECTS:
            return None
        view = self._observer.glance(cancel=self._checker(pending.session, pending.task)[0])
        if view is None:
            raise Changed()
        return destination.read(view, judged.effect,
                                read_lines=[t for t in pending.seen.targets if t.id.startswith("t")])

    def question(self, token: str) -> str:
        """What the action behind ``token`` does, with its destination, or ``""`` when nothing is known of one."""
        pending = self._found(token)
        named = pending.destination.spoken if pending and pending.destination else ""
        return f"{pending.judgement.action}, {named}" if named else ""

    def _same_destination(self, pending: _Pending, view: Any) -> bool:
        if pending.destination is None:
            return True
        now = destination.read(view, pending.judgement.effect)
        return now.evidence == pending.destination.evidence

    def _launch_request(self, act: Act, task: Any) -> Any:
        from ..tools.confirmation import evaluate_safety
        from ..tools.builtin.windows.desktop_control import _catalogue_entry
        tool, args = (("appControl", {"action": "open", "target": act.text}) if act.kind == APP
                      else ("openWebsite", {"url": act.text}))
        if act.place or act.monitor:
            args = {**args, "monitor": act.monitor or "primary",
                    "state": "maximise" if act.place == "maximise" else "restore"}
        cfg = self._service.cfg
        request = evaluate_safety(tool, args, cfg, language=task.language)
        target = _catalogue_entry(act.text, cfg) if act.kind == APP else act.text
        task.trace.launch(request)
        return request, (request.tier.value, request.action, request.target, request.consequence, act.place, act.monitor, target)

    def _launch_judgement(self, act: Act, task: Any) -> Judgement:
        request, identity = self._launch_request(act, task)
        tier = request.tier.value
        if tier == SAFE and act.kind == APP and identity[-1] is None:
            raise CannotAct("I could not identify that application in the catalogue.")
        return self._executor.allowed(Judgement(tier, f'open "{act.text}"', request.reason or "", proposed=act,
                                                destination=identity, rule=request.tool_name))

    def _launch(self, pending: _Pending, stop: _ActionStop) -> str:
        from ..reply.cancellation import cancel_scope
        from ..tools.confirmation import run_grants
        act, task = pending.act, pending.task
        request, identity = self._launch_request(act, task)
        if identity != pending.judgement.destination:
            raise Changed()
        from ..platform.windows._bounded import LaunchGuard, launch_guard
        guard = launch_guard.set(LaunchGuard(identity[-1], stop, PLACES.get(act.place)))
        try:
            with cancel_scope(stop), run_grants([request]):
                if stop.is_set():
                    raise RequestCancelled()
                try:
                    result = self._run_tool(request.tool_name, request.parameters, task, pending.token)
                except RequestCancelled as exc:
                    # The launch may have reached Windows before the tool noticed cancellation.
                    raise ActionOutcomeUnknown() from exc
        finally:
            launch_guard.reset(guard)
        if result.outcome_unknown:
            raise ActionOutcomeUnknown()
        if not result.success:
            if _was_launched(result):
                return NOT_PLACED
            raise CannotAct("I could not open that.")
        return f"opened on the {act.place}, verified by Windows" if act.place in ("left", "right") else "opened"

    def _check_approval(self, pending: _Pending, signal: Any) -> None:
        """Window and focus must return. The executor rechecks the exact live target at dispatch."""
        if pending.act.kind in (APP, SITE, WINDOW):
            return  # the launch or window operation checks its own destination at dispatch
        judged = pending.judgement
        points = [point for point, hit in ((pending.act.point, judged.hit), (pending.act.end, judged.destination))
                  if point and hit and unidentified(hit)]
        points += pending.destination.places if pending.destination else ()
        current = self._observer.glance(picture=bool(points), cancel=signal)
        if (current is None or not pending.before.same_place(current)
                or pending.focus is None or pending.focus != self._executor.hands.focused()):
            raise Changed()
        if not self._same_destination(pending, current):
            debug_log("the destination changed since the question; looking again", "autopilot")
            raise Changed()
        if any(not pending.before.same_picture_at(current, point) for point in points):
            raise Changed()
        if judged.contextual:
            # OK also stands for the specific consequence described by the dialog.
            from ..tools.builtin.windows.ui_control import autopilot_risk
            def effects(view):
                labels = (*view.texts, *(name for _, name, _, _ in view.controls))
                return {label for label in labels if autopilot_risk(label)}
            if effects(pending.before) != effects(current):
                raise Changed()

    def _still_there(self, pending: _Pending, signal: Any) -> Optional[Callable[[], None]]:
        """Read the destination again at dispatch, which Windows can hold up after the approval was checked."""
        named = pending.destination
        if pending.judgement.tier == SAFE or named is None or not (named.evidence or named.places):
            return None
        checked = time.monotonic()

        def verify() -> None:
            nonlocal checked
            if time.monotonic() - checked < _RECHECK_SEC:
                return
            view = self._observer.glance(picture=bool(named.places), cancel=signal)
            if (view is None or not self._same_destination(pending, view)
                    or any(not pending.before.same_picture_at(view, place) for place in named.places)):
                raise Changed()
            checked = time.monotonic()
        return verify

    def perform(self, token: str) -> Tuple[bool, str]:
        """Do the action behind ``token`` once. One the user was asked about then carries the request on by itself."""
        pending = self._found(token)
        with self._lock:
            if pending is None or pending.running or pending.judgement is None:
                return False, "That action is no longer wanted."
            pending.running = True
        session, task, act = pending.session, pending.task, pending.act
        signal, check = self._checker(session, task)
        # A launch touches nothing the user's own mouse or keyboard is busy with.
        launch = act.kind in (APP, SITE)
        stop = _ActionStop(signal, self, float("inf") if launch else pending.looked, task.trace,
                           task.voice if task.partial else None)
        if pending.problem is None:
            try:
                if not launch:
                    self._wait_for_the_user(session, check)
                self._service.hear_out(session, task, check)
                if stop.is_set():
                    raise RequestCancelled()
                self._service._phase(session, "acting")
                if act.point:
                    self._service._show(session, {"type": "cursor", "x": act.point[0], "y": act.point[1],
                                                  "action": act.cursor}, task)
                check()
                if pending.judgement.tier != SAFE:
                    self._check_approval(pending, signal)
                    check()
                try:
                    if act.kind in (APP, SITE):
                        pending.done = self._launch(pending, stop)
                    else:
                        pending.done = self._executor.perform(act, pending.seen, pending.judgement, stop,
                                                              self._still_there(pending, signal))
                except (Changed, CannotAct, RequestCancelled, ActionOutcomeUnknown):
                    raise
                except Exception as exc:
                    # A failed acknowledgement (including partial SendInput) cannot prove no effect.
                    raise ActionOutcomeUnknown() from exc
                task.trace.event("outcome", outcome="done", method=pending.done)
            except ActionOutcomeUnknown as exc:
                task.trace.exception(exc.__cause__ or exc)
                task.trace.unknown()
                # Windows might still act. Never send this back to the planner as a failed attempt.
                self._forget(pending)
                with self._lock:
                    work = self._work.get(id(task))
                if work is not None and work.asked == token:
                    work.asked = None
                    self._rest(session, work)
                    debug_log("approved action outcome unknown, ending the request", "autopilot")
                raise
            except (Changed, CannotAct) as exc:
                task.trace.event("safety", stage="recheck", tier=DENY, rule="verification", reason=type(exc).__name__)
                pending.problem = exc
            except RequestCancelled:
                check()  # session or request cancelled: leave at once
                if not stop.is_set():
                    raise
                pending.problem = Changed()  # user takeover or watcher loss: discard the batch
            except Exception as exc:  # noqa: BLE001 - Windows refused it
                task.trace.exception(exc)
                debug_log(f"action failed ({type(exc).__name__})", "autopilot")
                pending.problem = CannotAct("Windows did not let me do that.")
        with self._lock:
            work = self._work.get(id(task))
        goes_on = work is not None and work.asked == token
        if goes_on:
            task.trace.approved(pending, direct=bool(work.direct))
            self._forget(pending)
            work.asked = None
            work.history.append(f"{told(act)}: " + (pending.done or "not done, the screen had changed"))
            if work.direct:
                self._rest(session, work)
                task.trace.finish("approved click" if pending.done else "target changed")
                return (True, "I clicked it.") if pending.done else (False, "The target changed, so I stopped.")
            self._spawn(session, task, work)
        if pending.done is not None:
            return True, ON_IT if goes_on else "Done."
        return False, ("The screen has changed, so I am looking again." if isinstance(pending.problem, Changed)
                       else str(pending.problem))

    # -- waiting for an answer, and the end -----------------------------------------------------------------------

    def tick(self, session: Any) -> None:
        """Let go of a question that was answered with no or has expired."""
        with self._lock:
            pending = self._pending
        if pending is None or pending.running or pending.problem or pending.judgement is None:
            return
        if pending.task.reply_cancel is not None and pending.task.reply_cancel.is_set():
            self._drop_pending(pending)
            self._service._phase(session, "listening")
            return
        with self._lock:
            work = self._work.get(id(pending.task))
        if work is None or work.asked != pending.token:
            return
        from ..tools.confirmation import get_confirmation_store
        if get_confirmation_store().pending_for_ref(pending.token) is not None:
            pending.missing = 0
            return
        pending.missing += 1  # one look may fall between a yes and the action it allows
        if pending.missing > 1 and not pending.running:
            pending.task.trace.finish("not approved")
            debug_log("question not approved; the request ends", "autopilot")
            self.expired_question = bool(pending.question)
            work.asked = None
            self._forget(pending)
            self._rest(session, work)

    def _drop_pending(self, expected: Optional[_Pending] = None) -> None:
        with self._lock:
            if expected is not None and self._pending is not expected:
                pending = expected
            else:
                pending, self._pending = self._pending, None
        if pending is not None:
            from ..tools.confirmation import get_confirmation_store
            store = get_confirmation_store()
            waiting = store.pending_for_ref(pending.token)
            if waiting is not None:
                store.discard_pending(waiting.request.id, "cancelled")

    def close(self) -> None:
        """Nothing more is done: every key and button is let go and an open question is withdrawn."""
        self._closed.set()
        self._executor.hands.release_all()
        self._drop_pending()
        if self._watcher is not None:
            threading.Thread(target=self._watcher.stop, daemon=True, name="autopilot-input-stop").start()
