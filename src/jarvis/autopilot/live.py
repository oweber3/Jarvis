"""An utterance belongs to one visible session and level, from onset to the last action."""
from __future__ import annotations

import re
import threading
import time

from ..debug import debug_log
from ..llm.errors import RequestCancelled
from ..reply.cancellation import Progress
from ..utils.redact import redact
from .session import AnyCancel, NO_MODEL
from .trace import Trace


def words(text):
    return re.findall(r"\w+", text.casefold())


class Speech:
    """One decision in flight. More words replace the queued prefix. Control acts on the full reading alone."""

    def __init__(self, service, session, valid):
        self.service, self.session, self.valid = service, session, valid
        self.number = session.utterances
        self.began = time.monotonic()
        self.trace = Trace(session.log)
        self.level = session.level
        self.cancel = threading.Event()
        self.settled = threading.Event()  # it has words that replaced the request before it, or none came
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
        self.history = []
        self.steps = 0
        self.prepared = None     # Control's decision on a partial reading: words, step, look and its time
        self.shown = None
        self.failed = False      # the last reading could not be answered; the finished sentence may try again
        self.addressed = False   # the user said Jarvis's name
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
            if self._finished or not final and self.failed:
                return
            if not final and words(self._last)[:len(current)] == current:
                return
            if not self.service.claim_speech(self):
                self.cancel.set()
                return
            self.trace.request(text, final=final, addressed=self.addressed, control=bool(self.session.loop))
            self._finished = final
            self.settled.set()
            deciding = words(self._deciding)
            if deciding and (current if final else current[:len(deciding)]) != deciding:
                self._revision.set()  # those words were taken back, or are not all that was said
                self._revision = threading.Event()
            self._last = text
            self._next = text, language, final, self._revision
            if not self.idle.is_set():
                return
            self.idle.clear()
        threading.Thread(target=self._run, daemon=True, name="autopilot-speech").start()

    def take(self, text):
        """The decision already made on exactly these words, once."""
        ready, self.prepared = self.prepared, None
        return ready[1:] if ready and words(ready[0]) == words(text) else None

    def close(self):
        """The full reading is over. Words that never became a finished instruction do and show nothing."""
        with self._lock:
            unfinished = not self._finished
        if unfinished and not self.cancel.is_set():
            self.service.retire_speech(self)
        self.settled.set()

    def _run(self):
        from ..daemon import query_lock
        from ..tools.request_scope import request_scope
        service = self.service
        while True:
            with self._lock:
                if self._next is None or self.is_set() or self.failed and not self._next[2]:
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
                            service._deliver_text(self.shown[1], self.session)
                    continue
                with query_lock(timeout=10), request_scope("voice", text):
                    reply = service.instruct(text, language, signal, voice=self, partial=not final)
                if not signal.is_set() and final:
                    if reply is None and self.aside and not self.shown:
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
