"""An Autopilot session: started and ended by the user, always visible, and guiding step by step while it is on.

``AutopilotService`` owns the one session. The overlay that shows it is a *presenter*: a callable that takes the
events of ``protocol.py`` and answers through ``handle_request``. A session exists only while a presenter shows it.
See ``autopilot.spec.md``.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from .observer import CannotLook, Glance, Observation
from .planner import Mark, Step
from .protocol import LEVEL_GUIDE

# What a step says can quote the screen, so its turn is private under this name: withheld from the console log, never in
# the diary and never shared with a cloud model (``memory.activity_log``).
PRIVATE_SOURCE = "autopilot"

SHOWN_TIMEOUT_SEC = 5.0
WATCH_SEC = 1.0
MIN_ADVANCE_SEC = 3.0
HISTORY_STEPS = 8

NO_PLAN = "I could not work out what to show you there. Try asking in another way."
NO_MODEL = "My local model did not answer, so I cannot show you that now. Ask me again in a moment."
LOST_TRACK = "I have lost track of where we are. Tell me what you see, or ask me again."
STEP_LIMIT = "That is as many steps as I take for one request. Ask me to carry on if you are not finished."


class AutopilotUnavailable(Exception):
    """A session cannot start; the message says why in plain words."""


class AnyCancel:
    """Set as soon as any of the given signals is. Model calls only ask ``is_set``."""

    def __init__(self, *events: Any):
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)


def runs_on_this_pc(cfg: Any) -> bool:
    """Whether the chat model that would see the screen is served from this PC: a loopback address, and not one of
    the models Ollama passes on to its own cloud."""
    from urllib.parse import urlsplit
    from ..llm import Tier, get_llm_backend, resolve_model
    from ..utils.local_guard import is_loopback_host
    try:
        host = (urlsplit(get_llm_backend(cfg).base_url).hostname or "").lower()
    except ValueError:
        return False
    return is_loopback_host(host) and not resolve_model(cfg, Tier.CHAT).lower().endswith(("-cloud", ":cloud"))


@dataclass
class _Opening:
    """A session whose overlay has not appeared yet."""
    number: int
    answered: threading.Event = field(default_factory=threading.Event)
    shown: bool = False
    failed: bool = False
    stopped: bool = False

    @property
    def over(self) -> bool:
        return self.failed or self.stopped


@dataclass
class _Task:
    """What the user last asked for, and how far guiding has come."""
    instruction: str
    language: str
    history: List[str] = field(default_factory=list)
    steps: int = 0
    following: bool = False                 # further steps come when the screen changes
    cancel: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Session:
    number: int
    active_at: float
    mode: str
    ended: threading.Event = field(default_factory=threading.Event)
    task: Optional[_Task] = None
    marks: Tuple[Mark, ...] = ()
    seen: Optional[Glance] = None           # the screen as it was when the current step was shown
    pending: Optional[Glance] = None        # a changed screen, waiting to settle
    advanced_at: float = 0.0


def _reply_mode() -> str:
    from ..bridge import modes
    return modes.active_mode()


class AutopilotService:
    def __init__(self, cfg: Any, observer: Any, planner: Any, *, reply_mode: Callable[[], str] = _reply_mode,
                 clock: Callable[[], float] = time.monotonic, watch: bool = True,
                 shown_timeout: float = SHOWN_TIMEOUT_SEC):
        self._cfg, self._observer, self._planner = cfg, observer, planner
        self._reply_mode, self._clock, self._watch_on = reply_mode, clock, watch
        self._shown_timeout = shown_timeout
        self._lock = threading.RLock()
        self._present_lock = threading.RLock()
        self._deliver: Optional[Callable[[str], None]] = None
        self._session: Optional[_Session] = None
        self._opening: Optional[_Opening] = None
        self._closed = False
        self._count = 0
        self._keys: Any = None

    # -- wiring ---------------------------------------------------------------------------------------

    def set_deliver(self, deliver: Optional[Callable[[str], None]]) -> None:
        """Says a step Jarvis brings up on its own, when the screen changed."""
        self._deliver = deliver

    def set_keys(self, keys: Any) -> None:
        self._keys = keys

    # -- state ----------------------------------------------------------------------------------------

    @property
    def active(self) -> bool:
        with self._lock:
            return self._session is not None

    def _is_current(self, session: _Session, task: Optional[_Task] = None) -> bool:
        with self._lock:
            return self._session is session and (task is None or session.task is task and not task.cancel.is_set())

    # Presenting happens in order under ``_present_lock`` and never while ``_lock`` is held, so an overlay that is slow
    # to take an event holds up neither ``active`` nor the end of a session. Take ``_present_lock`` first, or not at all.

    def _send(self, event: dict) -> bool:
        presenter = _presenter
        if presenter is None:
            return False
        try:
            presenter(event)
            return True
        except Exception as exc:  # noqa: BLE001 - an overlay that cannot be told is an overlay that is gone
            debug_log(f"overlay not reached ({type(exc).__name__})", "autopilot")
            return False

    def _show(self, session: _Session, event: dict, task: Optional[_Task] = None) -> bool:
        """Send an event of a running session; one that ended meanwhile sends nothing. Losing the overlay ends it."""
        with self._present_lock:
            if not self._is_current(session, task):
                return False
            if self._send({**event, "session": session.number}):
                return True
        self._end(session, "overlay gone")
        return False

    def _phase(self, session: _Session, phase: str) -> None:
        self._show(session, {"type": "phase", "phase": phase})

    # -- starting and ending --------------------------------------------------------------------------

    def _refusal(self) -> Optional[str]:
        """Why no session may run now, or ``None``."""
        if self._closed:
            return "Jarvis is closing"
        mode = self._reply_mode()
        if mode != "local":
            debug_log(f"session refused: reply mode {mode}", "autopilot")
            return ("it works only with the local model, so your screen is never sent to a cloud provider. "
                    "Switch to local mode first")
        if not runs_on_this_pc(self._cfg):
            debug_log("session refused: the chat model does not run on this PC", "autopilot")
            return "your chat model does not run on this PC, and your screen never leaves it"
        if _presenter is None:
            return "the Jarvis desktop app has to be running to show that it is on"
        return None

    def _reserve(self) -> Optional[_Opening]:
        """Claim the one session there can be, or ``None`` when one is on or appearing."""
        with self._lock:
            if self._session is not None or self._opening is not None:
                return None
            self._count += 1
            self._opening = _Opening(self._count)
            return self._opening

    def start(self) -> str:
        """``"started"`` or ``"already"``. Only a user's own command, hotkey or tray click calls this. Raises
        ``AutopilotUnavailable`` with nothing left on screen."""
        opening = self._reserve()
        if opening is None:
            return "already"
        self._open(opening)
        return "started"

    def _open(self, opening: _Opening) -> None:
        presenter, sent, session, why = _presenter, False, None, None
        try:
            why = self._refusal()
            if why is None and not opening.over:
                with self._present_lock:
                    sent = self._send({"type": "open", "session": opening.number, "level": LEVEL_GUIDE})
                if sent:
                    opening.answered.wait(self._shown_timeout)
                why = self._refusal()  # things may have changed while it appeared
        finally:
            with self._lock:
                self._opening = None
                if why is None and opening.shown and not opening.over and _presenter is presenter and not self._closed:
                    session = self._session = _Session(opening.number, self._clock(), "local")
        if session is None:
            if sent:
                with self._present_lock:
                    self._send({"type": "close", "session": opening.number})
            debug_log("session not started", "autopilot")
            raise AutopilotUnavailable(why or ("it was stopped before it began" if opening.stopped else
                                               "I could not show on screen that it is on, so I left it off"))
        if self._reply_mode() != session.mode:  # switched between the check and the session
            self._end(session, "reply mode changed")
            raise AutopilotUnavailable("the reply mode changed")
        if self._watch_on:
            threading.Thread(target=self._watch, args=(session,), daemon=True, name="autopilot-watch").start()
        self._phase(session, "listening")
        debug_log(f"session {session.number} started (guide)", "autopilot")
        print("🧭 Autopilot is on (Guide)\n"
              "   👉 Ask where something is, or how to do something, without saying my name\n"
              "   🛑 Say \"stop\", press Esc twice or click Stop to end it", flush=True)

    def stop(self, reason: str = "asked") -> bool:
        """End the session at once: nothing more is shown or said for it. Returns whether one was on or appearing."""
        with self._lock:
            session, opening = self._session, self._opening
            if opening is not None:
                opening.stopped = True
                opening.answered.set()
        return self._end(session, reason) if session is not None else opening is not None

    def _end(self, session: _Session, reason: str) -> bool:
        with self._lock:
            if self._session is not session:
                return False
            self._session = None
            session.ended.set()
            if session.task is not None:
                session.task.cancel.set()
        with self._present_lock:
            self._send({"type": "close", "session": session.number})
        debug_log(f"session {session.number} ended ({reason})", "autopilot")
        print("🧭 Autopilot is off", flush=True)
        return True

    def toggle(self) -> None:
        """The hotkey or the tray item: end the session (or one that is appearing), or start Guide. Never blocks
        its caller for the start."""
        if self.stop("toggled"):
            return
        opening = self._reserve()
        if opening is None:
            return

        def start() -> None:
            try:
                self._open(opening)
            except AutopilotUnavailable as exc:
                if not opening.stopped:
                    print(f"⚠️ Autopilot did not start: {exc}", flush=True)
                    self._deliver_text(f"Autopilot did not start: {exc}")

        threading.Thread(target=start, daemon=True, name="autopilot-start").start()

    def handle_request(self, request: dict) -> None:
        """An answer or a click from the overlay (already checked by ``protocol``)."""
        kind = request["type"]
        if kind == "stop":
            self.stop("stop button")
        elif kind == "toggle":
            self.toggle()
        else:
            with self._lock:
                opening, session = self._opening, self._session
                if opening is not None and opening.number == request["session"]:
                    if kind == "shown":
                        opening.shown = True
                    else:
                        opening.failed = True
                    opening.answered.set()
            if kind == "failed" and session is not None and session.number == request["session"]:
                self._end(session, "overlay lost")

    def on_reply_mode(self, mode: str, _enabled: Any = None) -> None:
        with self._lock:
            session = self._session
        if session is not None and mode != session.mode:
            self._end(session, "reply mode changed")

    def close(self) -> None:
        """Jarvis is closing: no session is left, and none can start any more."""
        with self._lock:
            self._closed = True
        self.stop("shutdown")
        keys, self._keys = self._keys, None
        if keys is not None:
            keys.stop()

    # -- guiding --------------------------------------------------------------------------------------

    def interrupt(self) -> None:
        """The user is saying something new: drop the step being worked out."""
        with self._lock:
            if self._session is not None and self._session.task is not None:
                self._session.task.cancel.set()

    def instruct(self, text: str, language: Optional[str] = None, cancel: Any = None) -> Optional[str]:
        """What to say to a request made during a session, or ``None`` when it is not about the screen (or no
        session is on), which the normal reply path then answers. Raises ``RequestCancelled`` when the session
        ends, or ``cancel`` is set, while it is worked out."""
        with self._lock:
            session = self._session
            if session is None:
                return None
            self.interrupt()
            before = session.task
            task = _Task(text, (language or "en").split("-")[0])
            session.task = task
            session.active_at = self._clock()
        def without_step(words: str) -> str:
            self._set_marks(session, task, ())
            self._phase(session, "listening")
            self._require(session, task)
            return words

        try:
            step, seen = self._work(session, task, changed=False, cancel=cancel)
            if step is not None and step.kind == "other":
                # A question on the side. The step on screen stays, and guiding carries on from it.
                with self._lock:
                    if self._is_current(session, task):
                        if before is not None:
                            before.cancel = threading.Event()
                        session.task = before
                self._phase(session, "showing" if session.marks else "listening")
                self._require(session)
                return None
            if step is None or step.kind in ("look", "wait"):
                return without_step(NO_PLAN)
            self._apply(session, task, step, seen)
            return step.say
        except CannotLook as exc:
            return without_step(str(exc))
        except RequestCancelled:
            self._phase(session, "listening")
            raise
        except Exception as exc:  # noqa: BLE001 - the local model did not answer
            debug_log(f"no step ({type(exc).__name__})", "autopilot")
            return without_step(NO_MODEL)

    def _require(self, session: _Session, task: Optional[_Task] = None) -> None:
        """Go on only while the session (and the request) is current and Windows is unlocked."""
        if self._is_current(session, task) and self._observer.locked():
            self._end(session, "locked")
        if not self._is_current(session, task):
            raise RequestCancelled()

    def _work(self, session: _Session, task: _Task, *, changed: bool, cancel: Any = None
              ) -> Tuple[Optional[Step], Optional[Observation]]:
        """Look and plan, looking again with a picture when the model asks for one. Returns the step and the look it
        was worked out from."""
        signal = AnyCancel(session.ended, task.cancel, cancel)

        def check() -> None:
            if signal.is_set():
                raise RequestCancelled()
            self._require(session, task)

        capture = False
        while True:
            check()
            if task.steps >= int(getattr(self._cfg, "autopilot_max_steps", 25)):
                return Step("say", STEP_LIMIT), None
            self._phase(session, "looking")
            observation: Observation = self._observer.look(capture=capture, cancel=signal)
            check()
            self._phase(session, "thinking")
            task.steps += 1
            step = self._planner.plan(task.instruction, observation, language=task.language,
                                      history=tuple(task.history[-HISTORY_STEPS:]), changed=changed, cancel=signal)
            check()
            if step is None or step.kind != "look" or observation.captured or not self._observer.captures_allowed:
                break
            capture = True
        return step, observation

    @staticmethod
    def _in_place(mark: Mark, glance: Glance) -> bool:
        """A marked control is where it was. Text read by OCR is held to its window only."""
        target = mark.target
        return not target.id.startswith("e") or (target.kind, target.name, target.rect) in glance.places

    def _apply(self, session: _Session, task: _Task, step: Step, observation: Optional[Observation]) -> None:
        """Show ``step``. Its marks appear only if everything is still where it was when it was read."""
        glance = self._observer.glance()
        marks = step.marks
        if marks and (glance is None or observation is None or glance.hwnd != observation.hwnd
                      or glance.rect != observation.rect or not all(self._in_place(m, glance) for m in marks)):
            debug_log("the window changed while the step was worked out; nothing marked", "autopilot")
            marks = ()
        self._require(session, task)
        with self._lock:
            if not self._is_current(session, task):
                raise RequestCancelled()
            task.history.append(step.say)
            task.following = step.more
            session.seen, session.pending = glance, None
            session.active_at = session.advanced_at = self._clock()
        self._set_marks(session, task, marks)
        self._phase(session, "showing" if marks else "listening")
        self._require(session, task)

    def _set_marks(self, session: _Session, task: Optional[_Task], marks: Tuple[Mark, ...]) -> None:
        with self._present_lock:
            with self._lock:
                if not self._is_current(session, task) or (not marks and not session.marks):
                    return
                session.marks = marks
            self._show(session, {"type": "marks", "marks": [
                {"shape": m.shape, "rect": list(m.target.rect), "label": m.label} for m in marks]}, task)

    def _deliver_text(self, text: str) -> None:
        if self._deliver is not None and text:
            try:
                self._deliver(text)
            except Exception as exc:  # noqa: BLE001
                debug_log(f"step not said ({type(exc).__name__})", "autopilot")

    # -- watching -------------------------------------------------------------------------------------

    def _watch(self, session: _Session) -> None:
        pause = WATCH_SEC
        while not session.ended.wait(pause):
            began = time.monotonic()
            try:
                self.tick(session)
            except RequestCancelled:
                pass
            except Exception as exc:  # noqa: BLE001 - one bad look does not end the session
                debug_log(f"watching the screen failed ({type(exc).__name__})", "autopilot")
            # A slow application is looked at less often, so watching never takes more than half the time.
            pause = max(WATCH_SEC, time.monotonic() - began)

    def tick(self, session: Optional[_Session] = None) -> None:
        """One look at what has changed: ends an idle or locked session, removes marks that no longer fit and
        gives the next step once the user has done the last one."""
        with self._lock:
            session = session or self._session
            if session is None or self._session is not session:
                return
            task, marks = session.task, session.marks
        now = self._clock()
        if self._observer.locked():
            self._end(session, "locked")
            return
        if now - session.active_at >= 60.0 * float(getattr(self._cfg, "autopilot_idle_minutes", 5)):
            self._end(session, "idle")
            return
        following = task is not None and task.following and not task.cancel.is_set()
        if not marks and not following:
            return
        glance = self._observer.glance()
        if marks and (glance is None or session.seen is None or not glance.same_place(session.seen)
                      or not all(self._in_place(m, glance) for m in marks)):
            debug_log("marks removed: their window or controls changed", "autopilot")
            self._set_marks(session, task, ())
        if not following or glance is None or session.seen is None:
            return
        if glance.same_content(session.seen):
            session.pending = None
        elif session.pending is None or not glance.same_content(session.pending):
            session.pending = glance  # still changing: wait until two looks agree
        elif now - session.advanced_at >= MIN_ADVANCE_SEC:
            self._advance(session, task)

    def _advance(self, session: _Session, task: _Task) -> None:
        seen: Optional[Observation] = None
        try:
            step, seen = self._work(session, task, changed=True)
        except CannotLook:
            with self._lock:
                session.seen, session.pending = session.pending, None
                session.advanced_at = self._clock()
            self._phase(session, "listening")
            return
        except RequestCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - the local model did not answer
            debug_log(f"no next step ({type(exc).__name__})", "autopilot")
            step = None
        if step is None or step.kind in ("other", "look"):
            step = Step("say", LOST_TRACK)
        if step.kind == "wait":
            glance = self._observer.glance()
            with self._lock:
                session.seen, session.pending = glance, None
                session.advanced_at = self._clock()
            self._phase(session, "showing" if session.marks else "listening")
            return
        self._apply(session, task, step, seen)
        self._deliver_text(step.say)


_service: Optional[AutopilotService] = None
_presenter: Optional[Callable[[dict], None]] = None


def set_presenter(presenter: Optional[Callable[[dict], None]]) -> None:
    """The overlay that shows sessions, or ``None`` when there is none (which ends a running one)."""
    global _presenter
    if presenter is None:
        stop("overlay gone")
    _presenter = presenter


def handle_request(request: dict) -> None:
    """An answer or a click from the overlay; without a service there is nothing to do."""
    service = _service
    if service is not None:
        service.handle_request(request)


def set_service(service: Optional[AutopilotService]) -> None:
    """The service of this run, or ``None`` when Autopilot is not allowed. The one before it is closed."""
    global _service
    before, _service = _service, service
    if before is not None and before is not service:
        before.close()


def get_service() -> Optional[AutopilotService]:
    return _service


def active() -> bool:
    """Whether a session is on."""
    service = _service
    return service is not None and service.active


def stop(reason: str) -> bool:
    service = _service
    return service is not None and service.stop(reason)
