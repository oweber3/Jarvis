"""An utterance belongs to one visible session and level, from onset to the last action."""
from __future__ import annotations

import re
import threading

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..reply.cancellation import Progress
from ..utils.redact import redact
from .session import AnyCancel, NO_MODEL
from .trace import Trace


def words(text):
    return re.findall(r"\w+", text.casefold())


class Speech:
    """One decision in flight. More words replace the queued prefix, never the action record."""

    def __init__(self, service, session, valid):
        self.service, self.session, self.valid = service, session, valid
        self.number = session.utterances
        self.trace = Trace(session.log)
        self.level = session.level
        self.cancel = threading.Event()
        self.progress = Progress()
        self.idle = threading.Event()
        self.idle.set()
        self._lock = threading.Lock()
        self._next = self._first = None
        self._last = self._deciding = ""
        self._revision = threading.Event()
        self.aside = None
        self.previous = ""
        self.cut = False
        self._finished = False
        self.history, self.done = [], []
        self.steps = 0
        self.shown = None
        self.failed = False      # the last reading could not be answered; the finished sentence may try again
        self.addressed = False   # the user said Jarvis's name
        self.uncertain = False
        threading.Thread(target=self._prepare, daemon=True, name="autopilot-look").start()

    def is_set(self):
        return (self.cancel.is_set() or self.session.ended.is_set() or self.level != self.session.level
                or not self.valid())

    def _prepare(self):
        service, session = self.service, self.session
        try:
            if self.is_set() or service._observer.locked():
                return
            session.brain.prepare(service._planner.system(self.level))
            started = service._clock()
            seen = self.trace.look(service._observer, capture=False, cancel=self,
                                   read_text=not session.loop or not session.brain.sees_images)
            if not self.is_set() and not self.steps:
                self._first = started, seen
        except RequestCancelled:
            return
        except Exception as exc:
            debug_log(f"early look unavailable ({type(exc).__name__})", "autopilot")

    def first_look(self):
        first, self._first = self._first, None
        if first is not None and self.steps == 0 and self.service._clock() - first[0] < 3:
            return first
        return None

    def submit(self, text, language, *, final=False):
        text = redact(text).strip()
        if not text or self.is_set():
            return
        with self._lock:
            current = words(text)
            if self._finished or self.uncertain or not final and self.failed:
                return
            if not final and words(self._last)[:len(current)] == current:
                return
            if not self.service.claim_speech(self):
                self.cancel.set()
                return
            self.trace.request(text, final=final, addressed=self.addressed, control=bool(self.session.loop))
            self._finished = final
            deciding = words(self._deciding)
            if deciding and current[:len(deciding)] != deciding:
                self._revision.set()  # only revisions to words already being acted on invalidate a decision
                self._revision = threading.Event()
            self._last = text
            self._next = text, language, final, self._revision
            if not self.idle.is_set():
                return
            self.idle.clear()
        threading.Thread(target=self._run, daemon=True, name="autopilot-speech").start()

    def _run(self):
        from ..daemon import query_lock
        from ..tools.request_scope import request_scope
        service = self.service
        while True:
            with self._lock:
                if self._next is None or self.is_set() or self.uncertain or self.failed and not self._next[2]:
                    self.idle.set()
                    return
                self.failed = False
                (text, language, final, revision), self._next = self._next, None
                self._deciding = text
            signal = AnyCancel(self, revision)
            try:
                if self.shown and words(self.shown[0]) == words(text):
                    if final:
                        task = self.session.task
                        if task and task.voice is self and service._is_current(self.session, task):
                            task.partial = False
                            self.progress.stop()
                            self.trace.event("reply", say=self.shown[1])
                            if not task.following:
                                self.trace.finish("verified partial step")
                            service._deliver_text(self.shown[1])
                    continue
                with query_lock(timeout=10), request_scope("voice", text):
                    reply = service.instruct(text, language, signal, voice=self, partial=not final)
                if not self.uncertain and not signal.is_set() and final:
                    if reply is None and self.aside and not self.done and not self.shown:
                        self.aside(text)
                    else:
                        if reply:
                            self.progress.stop()
                        service.answer_speech(self, reply or "")
            except RequestCancelled:
                continue
            except TimeoutError:
                if final:
                    self.trace.finish("query lock timeout")
                self.failed = True
                if final and not signal.is_set():
                    self.progress.stop()
                    service.answer_speech(self, "Another request is still running. Please try again in a moment.")
            except Exception as exc:
                self.trace.exception(exc)
                if final:
                    self.trace.finish("speech failed")
                debug_log(f"speech step failed ({type(exc).__name__})", "autopilot")
                self.failed = True
                if final and not signal.is_set():
                    self.progress.stop()
                    service.answer_speech(self, NO_MODEL)
            finally:
                if self.uncertain and not self.is_set():
                    from ..tools.types import OUTCOME_UNKNOWN_REPLY
                    self.progress.stop()
                    self.trace.event("reply", say=OUTCOME_UNKNOWN_REPLY)
                    self.trace.finish("unknown outcome")
                    service._deliver_text(OUTCOME_UNKNOWN_REPLY)
