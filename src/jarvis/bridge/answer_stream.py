"""Read only the reply of a status-first, completed answer on the owning query thread."""
from __future__ import annotations

import json
import re
from typing import Callable

from ..reply.cancellation import wait_for_approval
from ..reply.streaming import VoiceReply
from .broker import BrokerLimits

# An anchored prefix of the exact schema. Other spellings and orders wait for final validation.
_HEADER = re.compile(r'[ \t\r\n]*\{[ \t\r\n]*"status"[ \t\r\n]*:[ \t\r\n]*"completed"'
                     r'[ \t\r\n]*,[ \t\r\n]*"reply"[ \t\r\n]*:[ \t\r\n]*"')
_LIMIT = BrokerLimits.max_reply_chars
_WIRE_LIMIT = 12 * _LIMIT + 256
_SURROGATE = re.compile(r"[\ud800-\udfff]")


class AnswerReader:
    """Emit each decoded character once. Only the provider's final object can complete a turn."""

    def __init__(self) -> None:
        self._wire = ""
        self._sent = 0
        self.invalid = False

    def feed(self, delta: str) -> str:
        # Bound the prefix even for endless whitespace or escapes (12 bytes for a surrogate pair).
        if len(self._wire) >= _WIRE_LIMIT or self._sent >= _LIMIT:
            return ""
        self._wire += delta[:_WIRE_LIMIT - len(self._wire)]
        header = _HEADER.match(self._wire)
        if not header:
            return ""
        # A temporary closing quote lets the JSON decoder handle escapes and pairs. An unfinished
        # escape cannot decode yet. A real closing quote may be followed only by the object end.
        try:
            reply, end = json.decoder.scanstring(self._wire + '"', header.end())
        except ValueError:
            return ""
        if self._wire[end:].strip(" \t\r\n") not in ("", "}"):
            self.invalid = True
            return ""
        if _SURROGATE.search(reply):
            return ""
        piece = reply[self._sent:_LIMIT]
        self._sent += len(piece)
        return piece


class AnswerStream:
    """After speech begins, only the original block can contribute more early text."""

    def __init__(self, voice: VoiceReply, active: Callable[[], bool]) -> None:
        self.voice = voice
        self._active = active
        self.replace()

    def replace(self, key: str | int | None = None) -> None:
        if self.voice.begun:
            self.key = None  # keep the spoken prefix intact until the validated final answer
            return
        self.key = key
        self._started = False
        self._reader = AnswerReader()
        self._write = self.voice.stream(("jarvis_execute", "StructuredOutput"), structured=True)

    def feed(self, key: str | int, delta: str) -> None:
        if self.key is None or key != self.key or not isinstance(delta, str):
            return
        text = self._reader.feed(delta)
        if self._reader.invalid:
            self.replace()
            return
        if not self._started:
            text = text.lstrip()  # finish_turn strips the final answer
        if text and wait_for_approval(self._active) and self._active():
            self._started = True
            self._write(text)
