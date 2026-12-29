"""Control: look, decide, act and look again until the user's request is done.

``ControlLoop`` belongs to one session at the level Control. The first look and its actions run on the thread of the
request, so a simple request is over when its reply comes. Anything longer goes on in a worker and says how it ended.
Every action is one call of the internal ``autopilotAction`` tool, so it passes central safety like any other: what
needs a confirmation waits for it, and is done once. See ``autopilot.spec.md``, Control.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..platform.windows._bounded import ActionOutcomeUnknown
from ..tools.types import OUTCOME_UNKNOWN_REPLY
from .brains import BrainError
from .control import APP, CONFIRM, DENY, SAFE, SITE, WAIT, Act, CannotAct, Changed, Judgement
from .observer import CannotLook, Glance, Observation, changed_share
from .planner import Step, told

ACTION_TOOL = "autopilotAction"
MAX_IDLE = 3                 # looks in a row after which nothing had changed
MAX_REFUSED = 2
HISTORY = 16
ON_IT = "On it."

_POLL_SEC = 0.03
_FIRST_CHANGE_SEC = 0.6      # how long an action may take to show at all
_SETTLE_SEC = 2.5
_WINDOW_SEC = 6.0            # how long an application or website may take to come to the front
_WAIT_SEC = 1.0
_GAP_SEC = 0.04
_VISIBLE_SHARE = 0.001       # of a small picture: more than a blinking caret

LOST = "I could not work out how to go on. Tell me what to do next."
NO_PROGRESS = "Nothing changes when I try, so I have stopped. Tell me how you would like to go on."
STEP_LIMIT = "That is as many steps as I take for one request. Tell me to carry on if it is not finished."


@dataclass
class _Work:
    """How far the loop has come with a request."""
    history: List[str] = field(default_factory=list)
    capture: bool = False        # the control list was not enough, so every look brings a picture
    idle: int = 0
    refused: int = 0
    asked: Optional[str] = None  # the action that waits for the user's answer
    blind: set = field(default_factory=set)  # windows in which the user allowed clicks on what has no name


@dataclass
class _Pending:
    """One action on its way through central safety. Its token is all that the tool call carries."""
    token: str
    session: Any
    task: Any
    act: Act
    seen: Observation
    looked: float
    judgement: Optional[Judgement] = None
    problem: Optional[Exception] = None
    done: Optional[str] = None
    running: bool = False
    missing: int = 0             # looks in a row at which its question was gone


@dataclass(frozen=True)
class _ActionStop:
    """User input invalidates this action, including during a Windows lookup, without cancelling the task."""
    cancel: Any
    loop: "ControlLoop"
    looked: float

    def is_set(self) -> bool:
        return self.cancel.is_set() or self.loop._user_at >= self.looked or not self.loop._watcher.alive


def _seems_changed(before: Optional[Glance], after: Optional[Glance]) -> bool:
    if before is None or after is None:
        return before is not after
    if not before.same_place(after) or before.controls != after.controls or before.texts != after.texts:
        return True
    return (before.thumb is not None and after.thumb is not None
            and changed_share(before.thumb, after.thumb) > _VISIBLE_SHARE)


def _verified(step: Step, before: Glance, after: Optional[Glance]) -> bool:
    """Finish locally only for a single visible state change on the intended control."""
    if after is None or not before.same_place(after) or before.texts != after.texts or len(step.actions) != 1:
        return False
    act = step.actions[0]
    target = act.target
    if act.kind != "click" or target is None or not target.id.startswith("e"):
        return False
    old, new = before.state_of(target), after.state_of(target)
    return (len(before.controls ^ after.controls) == 2 and (old, new) in {
        ("off", "on"), ("on", "off"), ("collapsed", "expanded"), ("expanded", "collapsed"), ("", "selected"),
    })


class ControlLoop:
    def __init__(self, service: Any, executor: Any, planner: Any, observer: Any, run_tool: Callable[..., Any],
                 clock: Callable[[], float]):
        self._service, self._executor, self._planner, self._observer = service, executor, planner, observer
        self._run_tool, self._clock = run_tool, clock
        self._lock = threading.RLock()
        self._pending: Optional[_Pending] = None
        self._work: dict = {}                    # by the identity of the task it belongs to
        self._user_at = float("-inf")            # the user's last own input
        self._watcher: Any = None
        self._closed = threading.Event()

    # -- the user's own input -------------------------------------------------------------------------------------

    def watch(self) -> bool:
        self._watcher = self._executor.hands.watcher(self._user_input)
        return bool(self._watcher.start())

    def _user_input(self) -> None:
        self._user_at = self._clock()

    def _resume_after(self) -> float:
        return int(getattr(self._service._cfg, "autopilot_resume_ms", 1500)) / 1000.0

    def _wait_for_the_user(self, session: Any, check: Callable[[], None]) -> None:
        """Hold while the user is using the mouse or the keyboard."""
        paused = False
        while self._clock() - self._user_at < self._resume_after():
            if not paused:
                paused = True
                debug_log("paused: the user is using the mouse or keyboard", "autopilot")
                self._service._phase(session, "paused")
            check()
            self._closed.wait(_POLL_SEC)
        if not self._watcher.alive:
            raise CannotAct("I can no longer tell when you use the mouse or keyboard, so I have stopped.")

    # -- a request ------------------------------------------------------------------------------------------------

    def _checker(self, session: Any, task: Any, cancel: Any = None) -> Tuple[Any, Callable[[], None]]:
        from .session import AnyCancel
        signal = AnyCancel(session.ended, task.cancel, self._closed, cancel)

        def check() -> None:
            if signal.is_set():
                raise RequestCancelled()
            self._service._require(session, task)
        return signal, check

    def begin(self, session: Any, task: Any, cancel: Any = None) -> Optional[str]:
        """Take on a new request: the words of the reply, empty when the work goes on, or ``None`` when it is not
        about the PC's windows."""
        with self._lock:
            before = dict(self._work)
            work = self._work[id(task)] = _Work()
        aside = False
        try:
            signal, check = self._checker(session, task, cancel)
            try:
                step, seen, looked = self._decide(session, task, work, signal, check)
                aside = step is not None and step.kind == "other"
            finally:
                if not aside:
                    self._drop_pending()  # a side question leaves an open question open
            if aside:
                return None
            words = self._advance(session, task, work, step, seen, looked, signal, check)
        except CannotAct as exc:
            words = str(exc)
        with self._lock:
            for key in before:
                self._work.pop(key, None)  # a side question keeps the request before it; a new request does not
        if words is None:
            self._spawn(session, task, work)
            return ON_IT if task.typed else ""
        self._rest(session, work)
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
            words = str(exc)
        except Exception as exc:  # noqa: BLE001 - the request ends, the session does not
            debug_log(f"control stopped ({type(exc).__name__})", "autopilot")
            words = LOST
        if self._service._is_current(session, task):
            self._rest(session, work)
            self._service._deliver_text(words)

    def _rest(self, session: Any, work: _Work) -> None:
        with self._lock:
            if work.asked is None:
                self._work = {k: w for k, w in self._work.items() if w is not work}
        self._service._phase(session, "asking" if work.asked else "listening")

    # -- one round ------------------------------------------------------------------------------------------------

    def _decide(self, session: Any, task: Any, work: _Work, signal: Any, check: Callable[[], None]
                ) -> Tuple[Optional[Step], Optional[Observation], float]:
        """Look and ask the brain, once more with a picture when it wants one."""
        brain = session.brain
        while True:
            check()
            if task.steps >= int(getattr(self._service._cfg, "autopilot_max_steps", 25)):
                return Step("say", STEP_LIMIT), None, 0.0
            self._wait_for_the_user(session, check)
            check()
            self._service._phase(session, "looking")
            looked = self._clock()
            sees = brain.sees_images
            seen = self._observer.look(capture=work.capture, read_text=not sees, cancel=signal)
            check()
            self._service._phase(session, "thinking")
            task.steps += 1
            session.active_at = looked
            step = self._planner.act(brain, task.instruction, seen, language=task.language,
                                     history=tuple(work.history[-HISTORY:]),
                                     can_look=self._observer.captures_allowed, cancel=signal)
            check()
            if step is None or step.kind != "look":
                return step, seen, looked
            if seen.captured or not self._observer.captures_allowed:
                return None, seen, looked
            work.capture = True

    def _advance(self, session: Any, task: Any, work: _Work, step: Optional[Step], seen: Optional[Observation],
                 looked: float, signal: Any, check: Callable[[], None]) -> Optional[str]:
        """Do what was decided. Returns the words that end the request (or ask something), or ``None`` to go on."""
        if step is None:
            return LOST
        if step.kind != "act" or seen is None:
            return step.say or LOST
        before = self._observer.glance(picture=True, cancel=signal)
        if before is None or before.hwnd != seen.hwnd or before.rect != seen.rect:
            work.history.append("the window changed before anything was done")
            return self._stuck(work)
        if any(a.target and a.target.id.startswith("e") and a.target.state
               and before.state_of(a.target) != a.target.state for a in step.actions):
            work.history.append("a target changed state before anything was done")
            return self._stuck(work)
        complete = True
        for act in step.actions:
            self._wait_for_the_user(session, check)
            if self._user_at >= looked:
                work.history.append("the user used the mouse or keyboard, so the screen may have changed")
                return None  # look again with their change in it
            check()
            try:
                outcome = self._do(session, task, work, act, seen, looked)
            except ActionOutcomeUnknown:
                debug_log("action outcome unknown, ending the request", "autopilot")
                return OUTCOME_UNKNOWN_REPLY
            except Changed:
                if self._user_at >= looked:
                    work.history.append("the user took over during the action, check what happened before continuing")
                    return None
                debug_log("the target changed before the action; looking again", "autopilot")
                work.history.append(f"{told(act)}: not done, the control had moved or gone")
                complete = False
                break
            except CannotAct as exc:
                work.refused += 1
                if work.refused >= MAX_REFUSED:
                    return str(exc)
                work.history.append(f"{told(act)}: not possible ({exc})")
                complete = False
                break
            if work.asked is not None:
                return outcome
            work.history.append(f"{told(act)}: {outcome}")
            self._closed.wait(_GAP_SEC)
        check()
        self._service._phase(session, "looking")
        changed, after = self._settle(before, signal, check, step.actions[-1].kind)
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

    @staticmethod
    def _stuck(work: _Work) -> Optional[str]:
        work.idle += 1
        return NO_PROGRESS if work.idle >= MAX_IDLE else None

    def _settle(self, before: Glance, signal: Any, check: Callable[[], None], kind: str
                ) -> Tuple[bool, Optional[Glance]]:
        """Report progress and the settled screen. An animation at the deadline proves no outcome."""
        first_change = _WINDOW_SEC if kind in (APP, SITE) else _FIRST_CHANGE_SEC
        if kind == WAIT:
            first_change += _WAIT_SEC
        began = time.monotonic()
        last, changed = before, False
        while True:
            # A requested wait can end as soon as the new screen settles. Poll less often while it is loading.
            self._closed.wait(4 * _POLL_SEC if kind == WAIT and not changed else _POLL_SEC)
            check()
            now = self._observer.glance(picture=True, cancel=signal)
            check()
            waited = time.monotonic() - began
            if now is not None:
                steady = not _seems_changed(last, now)
                changed = changed or _seems_changed(before, now)
                last = now
                if changed and steady:
                    return _seems_changed(before, now), now
            if waited >= first_change and not changed or waited >= max(_SETTLE_SEC, first_change):
                return changed, None

    # -- one action -----------------------------------------------------------------------------------------------

    def _do(self, session: Any, task: Any, work: _Work, act: Act, seen: Observation, looked: float) -> str:
        """Take one action through central safety. Returns what came of it, or the question to ask with
        ``work.asked`` set. Raises ``Changed`` and ``CannotAct``."""
        if act.kind == WAIT:
            return "waited"  # the normal settle loop watches for readiness
        self._service._phase(session, "acting")
        if act.kind in (APP, SITE):
            tool, args = (("appControl", {"action": "open", "target": act.text}) if act.kind == APP
                          else ("openWebsite", {"target": act.text}))
            result = self._run_tool(tool, args, task, None)
            if result.outcome_unknown:
                raise ActionOutcomeUnknown()
            if not result.success:
                raise CannotAct(result.error_message or result.reply_text or "I could not open that.")
            return "opened"
        pending = _Pending(uuid.uuid4().hex, session, task, act, seen, looked)
        with self._lock:
            self._pending = pending
        result = self._run_tool(ACTION_TOOL, {"token": pending.token}, task, pending.token)
        if result.outcome_unknown:
            self._forget(pending)
            raise ActionOutcomeUnknown()
        if pending.problem is not None:
            self._forget(pending)
            raise pending.problem
        if pending.done is not None:
            self._forget(pending)
            return pending.done
        judged = pending.judgement
        if judged is not None and judged.tier not in (SAFE, DENY) and result.reply_text:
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

    def judge(self, token: str) -> Judgement:
        """How safe the action behind ``token`` is, for ``autopilotAction``."""
        pending = self._found(token)
        if pending is None:
            return Judgement(DENY, "act in Autopilot", "That action is no longer wanted.")
        pending.problem = None
        try:
            pending.judgement = self._executor.judge(pending.act, pending.seen)
        except (Changed, CannotAct) as exc:
            pending.problem = exc
        except Exception as exc:  # noqa: BLE001 - what cannot be identified is asked about, never assumed
            debug_log(f"control not identified ({type(exc).__name__})", "autopilot")
            pending.judgement = Judgement(CONFIRM, "do something I cannot identify")
        with self._lock:
            work = self._work.get(id(pending.task))
        if pending.problem is None and pending.judgement.blind and work and pending.judgement.hwnd in work.blind:
            pending.judgement = Judgement(SAFE)
        # ``perform`` reports a problem without acting.
        return Judgement(SAFE) if pending.problem is not None else pending.judgement

    def perform(self, token: str) -> Tuple[bool, str]:
        """Do the action behind ``token`` once. One the user was asked about then carries the request on by itself."""
        pending = self._found(token)
        if pending is None or pending.running:
            return False, "That action is no longer wanted."
        pending.running = True
        session, task, act = pending.session, pending.task, pending.act
        signal, check = self._checker(session, task)
        stop = _ActionStop(signal, self, pending.looked)
        if pending.problem is None:
            try:
                self._wait_for_the_user(session, check)
                if stop.is_set():
                    raise RequestCancelled()
                self._service._phase(session, "acting")
                if act.point:
                    self._service._show(session, {"type": "cursor", "x": act.point[0], "y": act.point[1],
                                                  "action": act.cursor}, task)
                check()
                pending.done = self._executor.perform(act, pending.seen, stop)
            except ActionOutcomeUnknown:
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
                pending.problem = exc
            except RequestCancelled:
                check()  # session or request cancelled: leave at once
                if not stop.is_set():
                    raise
                pending.problem = Changed()  # user takeover or watcher loss: discard the batch
            except Exception as exc:  # noqa: BLE001 - Windows refused it
                debug_log(f"action failed ({type(exc).__name__})", "autopilot")
                pending.problem = CannotAct("Windows did not let me do that.")
        with self._lock:
            work = self._work.get(id(task))
        goes_on = work is not None and work.asked == token
        if goes_on:
            self._forget(pending)
            work.asked = None
            if pending.done is not None and pending.judgement is not None and pending.judgement.blind:
                work.blind.add(pending.judgement.hwnd)
            work.history.append(f"{told(act)}: " + (pending.done or "not done, the screen had changed"))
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
            debug_log("question not approved; the request ends", "autopilot")
            work.asked = None
            self._forget(pending)
            self._rest(session, work)

    def _drop_pending(self) -> None:
        with self._lock:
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
