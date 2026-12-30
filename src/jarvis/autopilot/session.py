"""An Autopilot session: started and ended by the user, always visible, and guiding step by step while it is on, or in
Control doing what the user asks (``loop.py``).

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
from ..reply.cancellation import Progress
from . import brains, diagnostics, direct
from .brains import BrainError
from .observer import CannotLook, Glance, Observation
from .planner import Mark, Step
from .protocol import LEVEL_CONTROL, LEVEL_GUIDE
from .trace import Trace

# What a step says can quote the screen, so its turn is private under this name: withheld from the console log, never in
# the diary and never shared with a cloud model (``memory.activity_log``).
PRIVATE_SOURCE = "autopilot"

SHOWN_TIMEOUT_SEC = 5.0
WATCH_SEC = 1.0
MIN_ADVANCE_SEC = 3.0
HISTORY_STEPS = 8
HEAR_OUT_SEC = 1.2           # the longest an action waits for words that have just begun
BRAIN_TIMEOUT_SEC = 20.0

NO_PLAN = "I could not work out what to show you there. Try asking in another way."
NO_MODEL = "My model did not answer, so I cannot help with that now. Ask me again in a moment."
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


@dataclass
class _Opening:
    """A session whose overlay has not appeared yet."""
    number: int
    level: str = LEVEL_GUIDE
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
    reply_cancel: Any = None                # belongs to the entire instruction, including later approvals
    own_words: bool = True                  # a model interpretation cannot match a window title
    typed: bool = False                     # asked in the text chat, which also gets any question
    voice: Any = None
    partial: bool = False
    control: bool = False
    progress: Progress = field(default_factory=Progress)
    trace: Trace = field(default_factory=Trace)

    def request(self):
        request = self.instruction
        if self.voice and self.voice.previous:
            request = ("Previous spoken request for context only: " + self.voice.previous +
                       "\nCurrent instruction (a correction takes precedence): " + request)
        if self.partial and self.control:
            return (request + "\n\nLive speech, perhaps not finished. Your answer counts only if no more words follow, "
                    "so decide for all of these words. If they are incomplete, ambiguous, paused or corrected, answer "
                    "with kind say and say 'Waiting' to wait. Never guess missing words or type unfinished text. "
                    "Respect the latest correction.")
        if self.partial:
            return (request + "\n\nLive speech, still speaking. Take only the first clear, complete "
                    "instruction. If incomplete, ambiguous, paused or corrected, answer with kind say and "
                    "say 'Waiting' to wait. Never guess missing words or type unfinished text. Respect the latest "
                    "correction. Do not repeat completed steps.")
        return request


@dataclass
class _Session:
    number: int
    active_at: float
    mode: str
    level: str = LEVEL_GUIDE
    brain: Any = None
    loop: Any = None                        # what does the work in Control
    ended: threading.Event = field(default_factory=threading.Event)
    task: Optional[_Task] = None
    marks: Tuple[Mark, ...] = ()
    seen: Optional[Glance] = None           # the screen as it was when the current step was shown
    pending: Optional[Glance] = None        # a changed screen, waiting to settle
    advanced_at: float = 0.0
    phase: str = ""                         # as the overlay shows it
    phase_at: float = 0.
    detail: str = ""
    slow: bool = False
    speech: Any = None
    hearing: Any = None                     # the newest utterance, from its first sound
    trouble: str = ""                       # the failure last said to live speech, until something works
    generation: int = 0
    utterances: int = 0
    log: Any = None


def _reply_mode() -> str:
    from ..bridge import modes
    return modes.active_mode()


@dataclass(frozen=True, eq=False)
class CaptureOwner:
    """Compared by identity. A session with no level is changing its frame and accepts no audio."""
    session: int = 0
    level: str = ""


class AutopilotService:
    def __init__(self, cfg: Any, observer: Any, planner: Any, *, executor: Any = None,
                 make_brain: Callable[[Any, str], Any] = brains.create, run_tool: Optional[Callable[..., Any]] = None,
                 reply_mode: Callable[[], str] = _reply_mode,
                 clock: Callable[[], float] = time.monotonic, watch: bool = True,
                 shown_timeout: float = SHOWN_TIMEOUT_SEC):
        self._cfg, self._observer, self._planner = cfg, observer, planner
        self._executor, self._make_brain, self._run_tool = executor, make_brain, run_tool
        self._reply_mode, self._clock, self._watch_on = reply_mode, clock, watch
        self._shown_timeout = shown_timeout
        self._lock = threading.RLock()
        self._present_lock = threading.RLock()
        self._deliver: Optional[Callable[[str], None]] = None
        self._progress = None
        self._silence: Optional[Callable[[], None]] = None
        self._session: Optional[_Session] = None
        self.capture = CaptureOwner()
        self._opening: Optional[_Opening] = None
        self._closed = False
        self._count = 0
        self._keys: Any = None

    # -- wiring ---------------------------------------------------------------------------------------

    def set_deliver(self, deliver: Optional[Callable[[str], None]]) -> None:
        """Says a step Jarvis brings up on its own, when the screen changed."""
        self._deliver = deliver

    def set_progress(self, announce) -> None:
        """Deliver transient status separately from answers and their history."""
        self._progress = announce

    def set_silence(self, silence: Optional[Callable[[], None]]) -> None:
        """How to cut off what a session that has ended is still saying."""
        self._silence = silence

    def set_keys(self, keys: Any) -> None:
        self._keys = keys

    def adopt(self, cfg: Any) -> None:
        """Settings saved while Jarvis runs. A session whose model or permissions they change ends."""
        changed = any(getattr(self._cfg, key, None) != getattr(cfg, key, None) for key in _SESSION_KEYS)
        self._cfg = cfg
        if self._executor is not None:
            self._executor.use(cfg)
        if changed:
            self.stop("settings changed")

    # -- state ----------------------------------------------------------------------------------------

    @property
    def cfg(self) -> Any:
        return self._cfg

    @property
    def active(self) -> bool:
        with self._lock:
            return self._session is not None

    @property
    def level(self) -> Optional[str]:
        """The level of the session that is on, or ``None``."""
        with self._lock:
            return self._session.level if self._session is not None else None

    @property
    def loop(self) -> Any:
        """What does the work of the session that is on in Control, or ``None``."""
        with self._lock:
            return self._session.loop if self._session is not None else None

    @property
    def brain_name(self) -> str:
        """Who sees the screen: empty for a model on this PC."""
        with self._lock:
            return self._session.brain.name if self._session is not None else ""

    def _is_current(self, session: _Session, task: Optional[_Task] = None) -> bool:
        with self._lock:
            return self._session is session and (task is None or session.task is task and not task.cancel.is_set()
                                                and not (task.reply_cancel and task.reply_cancel.is_set()))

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

    def _phase(self, session: _Session, phase: str, detail: Optional[str] = None) -> None:
        if session.phase != phase or detail is not None and session.detail != detail:
            if session.phase != phase:
                if session.slow:
                    session.detail = ""
                    session.slow = False
                session.phase_at = self._clock()
                session.phase = phase
            if detail is not None:
                session.detail = detail
            event = {"type": "phase", "phase": phase}
            if session.detail:
                event["detail"] = session.detail
            self._show(session, event)

    def speech(self, valid=lambda: True):
        """Pin a microphone utterance to the visible session, including its level."""
        from .live import Speech
        with self._lock:
            session = self._session
            if session is None or not valid():
                return None
            generation = session.generation
            session.utterances += 1
            session.hearing = Speech(self, session, lambda: session.generation == generation and valid())
            return session.hearing

    def hear_out(self, session: _Session, task: _Task, check: Callable[[], None]) -> None:
        """Someone has started to speak since this request. Give their words a moment to take it back before acting."""
        voice = session.hearing
        while (voice is not None and voice is not task.voice and not voice.is_set()
               and time.monotonic() - voice.began < HEAR_OUT_SEC and not voice.settled.wait(0.02)):
            check()
        check()

    def retire_speech(self, voice: Any) -> None:
        """An utterance ended without a finished instruction: its mark goes, and nothing decided for it counts."""
        session = voice.session
        with self._lock:
            task = session.task
            mine = session is self._session and task is not None and task.voice is voice
        if mine and voice.shown:
            self._set_marks(session, task, ())
        voice.cancel.set()
        voice.progress.stop()
        if mine:
            debug_log("speech ended without a finished instruction", "autopilot")
            self._phase(session, "listening", "")

    def claim_speech(self, voice):
        with self._lock:
            session = self._session
            if session is not voice.session or voice.is_set():
                return False
            if session.speech is not voice and session.speech is not None:
                if session.speech.number > voice.number:
                    return False
                # A pending answer takes the live confirmation path first. Preserve the old
                # cancellation signal until a side question has been distinguished.
                if session.phase != "asking":
                    if session.task and session.task.voice is session.speech:
                        voice.previous = session.task.instruction
                        if session.loop:
                            voice.history.extend(session.task.history[-HISTORY_STEPS:])
                    session.speech.cancel.set()
                    session.speech.progress.stop()
            if session.speech is not voice:
                session.speech = voice
            return True

    # -- starting and ending --------------------------------------------------------------------------

    def _refusal(self) -> Optional[str]:
        """Why no session may run now, or ``None``."""
        if self._closed:
            return "Jarvis is closing"
        if _presenter is None:
            return "the Jarvis desktop app has to be running to show that it is on"
        return None

    def _reserve(self, level: str) -> _Opening | _Session | None:
        """Pin the session to change or reserve a start before handing work to a thread, so Stop wins."""
        with self._lock:
            if self._session is not None:
                return self._session if self._session.level != level else None
            if self._opening is not None:
                return None
            self._count += 1
            self._opening = _Opening(self._count, level)
            return self._opening

    def start(self, level: str = LEVEL_GUIDE) -> str:
        """``"started"``, ``"changed"`` when the running session moves to another level, or ``"already"``. Only a
        user's own command, hotkey or tray click calls this. Raises ``AutopilotUnavailable`` with nothing left on
        screen, or with the running session as it was."""
        target = self._reserve(level)
        if target is None:
            return "already"
        return self._activate(target, level)

    def _activate(self, target: _Opening | _Session, level: str) -> str:
        if isinstance(target, _Session):
            self._change_level(target, level)
            return "changed"
        self._open(target)
        return "started"

    def _open(self, opening: _Opening) -> None:
        presenter, sent, session, why = _presenter, False, None, None
        brain = loop = None
        cfg, mode = self._cfg, self._reply_mode()
        try:
            why = self._refusal()
            if why is None and not opening.over:
                try:
                    brain = self._make_brain(cfg, brains.chosen(cfg, mode))
                    loop = self._new_loop(opening.level)
                    # Warmed and checked while the overlay appears: neither sends anything of the screen.
                    brain.prepare(self._planner.system(opening.level))
                    checked = _Check(brain.check)
                    with self._present_lock:
                        sent = self._send({"type": "open", "session": opening.number, "level": opening.level,
                                           "brain": brain.name})
                    if sent:
                        opening.answered.wait(self._shown_timeout)
                    if opening.shown and not opening.over:
                        checked.result(lambda: opening.over)
                    why = self._refusal()  # things may have changed while it appeared
                except (BrainError, AutopilotUnavailable) as exc:
                    why = str(exc)
        finally:
            with self._lock:
                self._opening = None
                if (why is None and opening.shown and not opening.over and _presenter is presenter
                        and not self._closed and cfg is self._cfg):
                    session = self._session = _Session(opening.number, self._clock(), mode, opening.level, brain, loop=loop)
                    session.log = diagnostics.start(cfg, session)
                    self.capture = CaptureOwner(session.number, session.level)
            if session is None:
                if loop is not None:
                    loop.close()
                if brain is not None:
                    brain.close()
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
        debug_log(f"session {session.number} started ({session.level}, {type(session.brain).__name__})", "autopilot")
        control = session.level == LEVEL_CONTROL
        print(f"🧭 Autopilot is on ({'Control' if control else 'Guide'})\n"
              + (f"   ☁️ Your screen goes to {session.brain.name} while it is on\n" if session.brain.name else "")
              + ("   👉 Tell me what to do. Move the mouse to pause me\n" if control else
                 "   👉 Ask where something is, or how to do something, without saying my name\n")
              + "   🛑 Say \"stop\", press Esc twice or click Stop to end it", flush=True)

    def _new_loop(self, level: str) -> Any:
        """What does the work in Control, already watching the user's own input; ``None`` in Guide."""
        if level != LEVEL_CONTROL:
            return None
        from .loop import ControlLoop
        if self._executor is None or self._run_tool is None:
            raise AutopilotUnavailable("I cannot control windows on this computer")
        loop = ControlLoop(self, self._executor, self._planner, self._observer, self._run_tool, self._clock)
        if not loop.watch():
            loop.close()
            raise AutopilotUnavailable("I cannot tell when you use the mouse or keyboard, so I would not know when "
                                       "to stop for you")
        return loop

    def _change_level(self, session: _Session, level: str) -> None:
        loop = self._new_loop(level)
        with self._lock:
            current = self._session is session
            if current:
                if session.task is not None:
                    session.task.cancel.set()
                    session.task.progress.stop()
                if session.speech is not None:
                    session.speech.progress.stop()
                if session.log:
                    session.log.send(0, "level", level=level)
                if session.task:
                    session.task.trace.finish("level changed")
                session.generation += 1
                session.speech = None
                session.detail = ""
                before, session.loop, session.level, session.task = session.loop, loop, level, None
                changing = self.capture = CaptureOwner(session.number)
                session.active_at = self._clock()
        if not current:
            before = loop
        if before is not None:
            before.close()
        if not current:
            raise AutopilotUnavailable("it was stopped")
        try:
            session.brain.prepare(self._planner.system(level))
            self._set_marks(session, None, ())
        except Exception:
            self._end(session, "level change failed")
            raise
        with self._present_lock:
            if self.capture is not changing or not self._show(session, {"type": "level", "level": level}):
                return
            with self._lock:
                if self.capture is not changing:
                    return
                self.capture = CaptureOwner(session.number, level)
        self._phase(session, "listening")
        debug_log(f"session {session.number} changed to {level}", "autopilot")

    def hand_back(self) -> str:
        """The user no longer wants Jarvis to act. Work in progress ends first. Returns what to say."""
        try:
            self.start(LEVEL_GUIDE)
        except Exception as exc:  # noqa: BLE001 - Control never outlives this request
            debug_log(f"could not return to Guide ({type(exc).__name__})", "autopilot")
            self.stop("handed back")
            return "I have stopped. Autopilot is off."
        return "You have control. I will only guide you now."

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
            self.capture = CaptureOwner()
            if session.task is not None:
                session.task.cancel.set()
                session.task.progress.stop()
            if session.speech:
                session.speech.progress.stop()
        if session.loop is not None:
            session.loop.close()  # lets go of every key and button first
        with self._present_lock:
            self._send({"type": "close", "session": session.number})
        self._fall_silent()
        if session.task:
            session.task.trace.finish(reason)
        if session.speech:
            session.speech.trace.finish(reason)
        if session.log:
            session.log.close(reason)
        if session.brain is not None:
            session.brain.close()
        debug_log(f"session {session.number} ended ({reason})", "autopilot")
        print("🧭 Autopilot is off", flush=True)
        return True

    def report_refusal(self, reason: str) -> None:
        """A user-initiated start failed. The desktop can show the same reason even with speech off."""
        self._send({"type": "refused", "reason": reason})

    def toggle(self, level: str = LEVEL_GUIDE) -> None:
        """The hotkey ends an active or opening session, or starts one at its configured level."""
        if not self.stop("toggled"):
            self._request_level(level)

    def _request_level(self, level: str) -> None:
        """Keep the desktop thread and the pipe free to answer the overlay while starting or switching."""
        target = self._reserve(level)
        if target is None:
            return

        def start() -> None:
            try:
                self._activate(target, level)
            except AutopilotUnavailable as exc:
                if isinstance(target, _Opening):
                    stopped, message = target.stopped, "Autopilot did not start"
                else:
                    stopped, message = target.ended.is_set(), "Autopilot could not switch levels"
                if stopped:
                    return
                self.report_refusal(str(exc))
                print(f"⚠️ {message}: {exc}", flush=True)
                self._deliver_text(f"{message}: {exc}")

        threading.Thread(target=start, daemon=True, name="autopilot-start").start()

    def handle_request(self, request: dict) -> None:
        """An answer or a click from the overlay or the tray."""
        kind = request["type"]
        if kind == "stop":
            self.stop("stop button")
        elif kind == "set_level":
            self._request_level(request["level"])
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
                self._session.task.trace.finish("interrupted")
                self._session.task.cancel.set()
                self._session.task.progress.stop()

    def instruct(self, text: str, language: Optional[str] = None, cancel: Any = None, *,
                 typed: bool = False, guide_only: bool = False, own_words: bool = True,
                 voice: Any = None, partial: bool = False) -> Optional[str]:
        """What to say to a request made during a session, or ``None`` when it is not about the screen (or no
        session is on), which the normal reply path then answers. Empty words mean that Control is at work and says
        how it ended later. Raises ``RequestCancelled`` when the session ends, or ``cancel`` is set, while it is
        worked out."""
        with self._lock:
            # A voice reply can spend time in the ordinary router before reaching this lock.
            if isinstance(cancel, threading.Event) and getattr(cancel, "capture_owner", self.capture) is not self.capture:
                cancel.set()
                raise RequestCancelled()
            session = self._session
            if session is None or guide_only and session.level != LEVEL_GUIDE:
                return None
            if voice is not None and (session.speech is not voice or cancel.is_set()):
                raise RequestCancelled()
            if voice is None and session.speech is not None and session.phase != "asking":
                session.speech.cancel.set()
                session.speech.progress.stop()
                session.speech = None
            before = session.task
            if before is not None:
                before.cancel.set()
                if voice is None or before.voice is not voice:
                    before.progress.stop()
            task = _Task(text, (language or "en").split("-")[0], typed=typed, reply_cancel=cancel,
                         own_words=own_words, voice=voice, partial=partial, control=session.loop is not None)
            task.trace = voice.trace if voice is not None else Trace(session.log)
            if voice is None:
                task.trace.request(text, typed=typed, control=session.loop is not None)
            if voice is not None:
                task.steps = voice.steps
                task.history = voice.history
                task.progress = voice.progress
            elif isinstance(getattr(cancel, "progress", None), Progress):
                task.progress = cancel.progress
            session.task = task
            session.active_at = self._clock()
            loop = session.loop

        def without_step(words: str) -> str:
            self._set_marks(session, task, ())
            self._phase(session, "listening")
            self._require(session, task)
            task.progress.stop()
            if not partial:
                task.trace.finish(words)
                if voice is None:
                    task.trace.event("reply", say=words)
            return words

        try:
            if loop is not None:
                words = loop.begin(session, task)
                if words is not None:
                    if words and not partial:
                        task.progress.stop()
                        if voice is None:
                            task.trace.event("reply", say=words)
                    return words
                step, seen = Step("other"), None
            else:
                step, seen = self._work(session, task, changed=False)
            if partial and (step is None or step.kind != "show"):
                self._phase(session, "listening")
                return ""
            if step is not None and step.kind == "other":
                task.trace.finish("side question")
                # A question on the side. The step on screen stays, and guiding carries on from it.
                with self._lock:
                    if self._is_current(session, task):
                        if before is not None:
                            before.cancel = threading.Event()
                        session.task = before
                self._phase(session, "showing" if session.marks else "listening")
                if loop is not None and before is not None:
                    loop.go_on(session, before)
                self._require(session)
                return None
            if step is None or step.kind in ("look", "wait"):
                return without_step(NO_PLAN)
            self._apply(session, task, step, seen)
            if partial:
                voice.shown = text, step.say
            else:
                task.progress.stop()
                if voice is None:
                    task.trace.event("reply", say=step.say)
                if not task.following:
                    task.trace.finish(step.kind)
            return step.say
        except (CannotLook, BrainError) as exc:
            task.trace.exception(exc)
            if voice is not None:
                voice.failed = True
            return without_step(str(exc))
        except RequestCancelled:
            if not partial:
                task.trace.finish("cancelled")
            self._phase(session, "listening")
            raise
        except Exception as exc:  # noqa: BLE001 - the model did not answer
            task.trace.exception(exc)
            debug_log(f"no step ({type(exc).__name__})", "autopilot")
            if voice is not None:
                voice.failed = True
            return without_step(NO_MODEL)
        finally:
            if before and before.trace is not task.trace and session.task is task:
                before.trace.finish("superseded")

    def _require(self, session: _Session, task: Optional[_Task] = None) -> None:
        """Go on only while the session (and the request) is current and Windows is unlocked."""
        if self._is_current(session, task) and self._observer.locked():
            self._end(session, "locked")
        if not self._is_current(session, task):
            raise RequestCancelled()

    def _work(self, session: _Session, task: _Task, *, changed: bool
              ) -> Tuple[Optional[Step], Optional[Observation]]:
        """Look and plan, looking again with a picture when the model asks for one. Returns the step and the look it
        was worked out from."""
        signal = AnyCancel(session.ended, task.cancel, task.reply_cancel)

        def check() -> None:
            if signal.is_set():
                raise RequestCancelled()
            self._require(session, task)

        capture = False
        data = direct.phrases(self._cfg, task.language) if task.own_words and not changed else {}
        commands = direct.parse(task.instruction, data, guide=True)
        while True:
            check()
            if task.steps >= int(getattr(self._cfg, "autopilot_max_steps", 25)):
                return Step("say", STEP_LIMIT), None
            self._phase(session, "looking")
            first = task.voice.first_look() if task.voice and not capture else None
            observation = first[1] if first else task.trace.look(self._observer, capture=capture, cancel=signal)
            check()
            task.steps += 1
            if task.voice:
                task.voice.steps = task.steps
            if commands and not capture:
                started = time.monotonic()
                step = direct.control(commands[0], observation, data)
                if step is not None:
                    task.trace.direct(step, started, early=task.partial)
                    debug_log("exact Guide target", "autopilot")
                    return step, observation
            self._phase(session, "thinking")
            step = task.trace.decide(self._planner.plan, session.brain, task.request(), observation,
                                     language=task.language, history=tuple(task.history[-HISTORY_STEPS:]), changed=changed, cancel=signal)
            check()
            if step is None or step.kind != "look" or observation.captured or not self._observer.captures_allowed:
                break
            capture = True
        return step, observation

    @staticmethod
    def _in_place(mark: Mark, glance: Glance) -> bool:
        """A marked control is where it was. Text read by OCR is held to its window only."""
        target = mark.target
        return not target.id.startswith("e") or glance.state_of(target) is not None

    def _apply(self, session: _Session, task: _Task, step: Step, observation: Optional[Observation]) -> None:
        """Show ``step``. Its marks appear only if everything is still where it was when it was read."""
        glance = self._observer.glance(cancel=AnyCancel(session.ended, task.cancel))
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

    def answer_speech(self, voice: Any, text: str) -> None:
        """Say the answer to a live request. In a session every sentence in the room is a request, so the same
        failure is said once and then only shown, until something works or the user calls Jarvis by name."""
        session = voice.session
        with self._lock:
            repeated = voice.failed and not voice.addressed and session.trouble == text
            session.trouble = text if voice.failed else ""
        if repeated:
            debug_log("the same failure again; shown, not said", "autopilot")
            self._phase(session, session.phase, text)
        else:
            if text:
                voice.trace.event("reply", say=text)
            self._deliver_text(text, session)

    def _deliver_text(self, text: str, session: Optional[_Session] = None) -> None:
        """Say ``text``. What belongs to a ``session`` is not said once that has ended."""
        if self._deliver is not None and text and not (session and session.ended.is_set()):
            try:
                self._deliver(text)
            except Exception as exc:  # noqa: BLE001
                debug_log(f"step not said ({type(exc).__name__})", "autopilot")
            if session and session.ended.is_set():
                self._fall_silent()  # it ended while these words were being queued

    def _fall_silent(self) -> None:
        if self._silence is not None:
            try:
                self._silence()
            except Exception as exc:  # noqa: BLE001 - the session ends all the same
                debug_log(f"speech not cut off ({type(exc).__name__})", "autopilot")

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
            task, marks, loop = session.task, session.marks, session.loop
        now = self._clock()
        if self._observer.locked():
            self._end(session, "locked")
            return
        if now - session.active_at >= 60.0 * float(getattr(self._cfg, "autopilot_idle_minutes", 5)):
            self._end(session, "idle")
            return
        if now - session.phase_at >= 2:
            slow = {"thinking": "The model is still working out the next step",
                    "looking": "Waiting for the window to respond",
                    "acting": "Waiting for Windows to finish"}
            if session.phase in slow and not session.slow and self._is_current(session, task):
                session.slow = True
                self._phase(session, session.phase, slow[session.phase])
                if task is not None and self._is_current(session, task):
                    text = slow[session.phase] + "."
                    if self._progress is not None:
                        task.trace.event("progress", say=text)
                        self._progress(text, task.progress)
                    elif task.progress.claim():
                        task.trace.event("reply", say=text)
                        self._deliver_text(text, session)
        if loop is not None:
            loop.tick(session)
            return
        following = task is not None and task.following and not task.partial and not task.cancel.is_set()
        if not marks and not following:
            return
        glance = self._observer.glance(cancel=session.ended)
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
        except Exception as exc:  # noqa: BLE001 - the model did not answer
            task.trace.exception(exc)
            debug_log(f"no next step ({type(exc).__name__})", "autopilot")
            step = None
        if step is None or step.kind in ("other", "look"):
            step = Step("say", LOST_TRACK)
        if step.kind == "wait":
            glance = self._observer.glance(cancel=AnyCancel(session.ended, task.cancel))
            with self._lock:
                session.seen, session.pending = glance, None
                session.advanced_at = self._clock()
            self._phase(session, "showing" if session.marks else "listening")
            return
        self._apply(session, task, step, seen)
        task.progress.stop()
        task.trace.event("reply", say=step.say)
        if not task.following:
            task.trace.finish(step.kind)
        self._deliver_text(step.say, session)


# Settings a running session was started with.
_SESSION_KEYS = ("autopilot_diagnostics", "autopilot_brain", "autopilot_local_model", "autopilot_codex_model",
                 "autopilot_codex_effort", "autopilot_codex_fast", "autopilot_claude_model", "autopilot_claude_effort",
                 "autopilot_share_with_cloud", "autopilot_input_enabled", "codex_enabled", "claude_enabled",
                 "api_enabled", "api_base_url", "api_model", "api_reasoning_effort")


class _Check:
    """A brain's readiness check on its own thread."""

    def __init__(self, check: Callable[[], None]):
        self._done, self._error = threading.Event(), None

        def work() -> None:
            try:
                check()
            except BaseException as exc:  # noqa: BLE001 - raised again where the answer is needed
                self._error = exc
            self._done.set()
        threading.Thread(target=work, daemon=True, name="autopilot-check").start()

    def result(self, given_up: Callable[[], bool]) -> None:
        deadline = time.monotonic() + BRAIN_TIMEOUT_SEC
        while not self._done.wait(0.02):
            if given_up():
                return
            if time.monotonic() >= deadline:
                raise BrainError("its model took too long to get ready")
        if isinstance(self._error, BrainError):
            raise self._error
        if self._error is not None:
            debug_log(f"brain check failed ({type(self._error).__name__})", "autopilot")
            raise BrainError("its model could not be started")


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


def capture_owner() -> Optional[CaptureOwner]:
    """A single, lock-free snapshot for the audio callback. Never retain a session or its screen."""
    service = _service
    return service.capture if service is not None else None


def get_service() -> Optional[AutopilotService]:
    return _service


def active() -> bool:
    """Whether a session is on."""
    service = _service
    return service is not None and service.active


def in_control() -> bool:
    """Whether a session is on that may act."""
    service = _service
    return service is not None and service.level == LEVEL_CONTROL


def stop(reason: str) -> bool:
    service = _service
    return service is not None and service.stop(reason)
