"""The only bridge between the voice link and the rest of Jarvis: the speech model, the reply path, a voice."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Callable, Optional, Tuple

from ..debug import debug_log
from ..memory.conversation import DialogueMemory
from ..remote.backend import DaemonBackend as SpeechBackend
from ..tools.request_policy import SATELLITE_ORIGIN
from .voices import LinkVoice, available_voices

# A reply may take a web search and a slow local model; Home Assistant's side waits a little longer than this.
REPLY_TIMEOUT_SEC = 60.0
# One request runs at a time in Jarvis. A short wait hides the end of another one.
BUSY_WAIT_SEC = 8.0
MAX_CONVERSATIONS = 16
_STEP_SEC = 0.1


class LinkError(Exception):
    """Why there is no reply: ``busy``, ``timeout``, ``cancelled``, ``no_reply`` or ``unavailable``."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


class DaemonBackend:
    """What the voice link needs from the running daemon."""

    def __init__(self, *, voice=None, busy_wait_sec: float = BUSY_WAIT_SEC,
                 reply_timeout_sec: float = REPLY_TIMEOUT_SEC) -> None:
        from .. import daemon
        self._speech = SpeechBackend()
        self.voice = voice or LinkVoice(daemon.get_settings)
        self.busy_wait_sec, self.reply_timeout_sec = busy_wait_sec, reply_timeout_sec
        self._memories: "OrderedDict[Tuple[str, str], DialogueMemory]" = OrderedDict()
        self._lock = threading.Lock()

    # -- ears ----------------------------------------------------------------------

    def voice_reason(self) -> Optional[str]:
        """Why speech cannot be transcribed now, or ``None`` (phone access's rule: dictation's Whisper model)."""
        return self._speech.voice_reason()

    def transcribe(self, samples) -> str:
        return self._speech.transcribe(samples)

    # -- brain ---------------------------------------------------------------------

    def _memory(self, device_id: str, conversation_id: str) -> DialogueMemory:
        """The dialogue of one conversation: in memory, never in the owner's or in the diary."""
        from .. import daemon
        timeout = float(getattr(daemon.get_settings(), "dialogue_memory_timeout", 300.0) or 300.0)
        if not conversation_id:
            return DialogueMemory(inactivity_timeout=timeout)
        key = (device_id, conversation_id)
        with self._lock:
            memory = self._memories.pop(key, None) or DialogueMemory(inactivity_timeout=timeout)
            self._memories[key] = memory
            while len(self._memories) > MAX_CONVERSATIONS:
                self._memories.popitem(last=False)
            return memory

    def converse(self, device_id: str, text: str, conversation_id: str = "",
                 alive: Callable[[], bool] = lambda: True) -> str:
        """The reply to ``text``, through the normal reply path under the satellite policy. Raises ``LinkError``.
        A client that hangs up, or a reply that takes too long, ends this request and nothing else."""
        from .. import daemon
        memory = self._memory(device_id, conversation_id)
        cancel, done, busy = threading.Event(), threading.Event(), threading.Event()
        replies = []

        def complete(reply) -> None:
            replies.append(reply)
            done.set()

        waited_until = time.monotonic() + self.busy_wait_sec
        while True:
            busy.clear()
            daemon.submit_text_query(text, on_complete=complete, on_busy=lambda *_: busy.set(),
                                     origin=SATELLITE_ORIGIN, dialogue_memory=memory, cancel_event=cancel)
            if not busy.is_set():
                break
            if time.monotonic() >= waited_until:
                raise LinkError("busy")
            if not alive():
                raise LinkError("cancelled")
            time.sleep(_STEP_SEC)

        deadline = time.monotonic() + self.reply_timeout_sec
        while not done.wait(_STEP_SEC):
            why = "timeout" if time.monotonic() >= deadline else None if alive() else "cancelled"
            if why:
                debug_log(f"voice link request ended: {why}", "voicelink")
                daemon.cancel_text_query(cancel)
                raise LinkError(why)
        reply = (replies[0] or "").strip()
        if not reply:
            raise LinkError("no_reply")
        return reply

    # -- voice ---------------------------------------------------------------------

    def speak(self, text: str, voice: str = "") -> Optional[Tuple[bytes, int]]:
        return self.voice.render(text, voice)

    def voices(self):
        from .. import daemon
        return available_voices(daemon.get_settings())
