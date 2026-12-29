"""Speak a reply sentence by sentence while the model is still writing it.

``next_unit`` cuts the text into pieces worth saying on their own, and ``VoiceReply`` hands them to
speech, holds back what must not be heard and keeps one record of the turn. See ``streaming.spec.md``.
"""
from __future__ import annotations

import re
import threading
import unicodedata
from typing import Callable, Collection, Iterator, Optional, Protocol

from ..debug import debug_log
from ..llm.backend import StreamError
from ..utils.redact import can_split, scrub_secrets
from .cancellation import wait_for_approval

INTERRUPTED = "[interrupted]"
BROKE_OFF = "Sorry, I lost the rest of that answer."
NOT_LOOKED_UP = "I did not look anything up for that, so please ask again if you need me to."

# ── Cutting text into sentences ─────────────────────────────────────────────

_CLOSERS = "\"'”’»)\\]*_`」』】）"
# A full-width mark ends a sentence on its own. The others need whitespace, which decimals, addresses and
# file names do not have.
_ENDING = re.compile(rf"[。！？｡]+[{_CLOSERS}]*|[.!?…؟۔।॥։።៕။]+[{_CLOSERS}]*(?=\s)|\n")
_BULLET = re.compile(r"\s*(?:[-*+]|\d{1,2}[.)])\s+")
_LONE_STAR = re.compile(r"(?<!\*)\*(?!\*)")


def _has_words(text: str) -> bool:
    return any(char.isalnum() for char in text)


def _inside_markup(line: str) -> bool:
    """Whether a line stops part way through code, emphasis or a link, whose marks would then be read out."""
    line = _BULLET.sub("", line, count=1)
    line = re.sub(r"(?<=\s)\*(?=\s)", "", line)  # a multiplication sign
    return bool(line.count("`") % 2 or line.count("**") % 2 or len(_LONE_STAR.findall(line)) % 2
                or line.count("[") > line.count("]") or line.rfind("](") > line.rfind(")"))


def _is_shortening(word: str, following: str) -> bool:
    """Whether the full stop after ``word`` more likely belongs to it than ends the sentence.

    Judged by shape in any language. Being wrong only joins two sentences, so short words lean this way.
    """
    word = word.lstrip("\"'“‘«([{*_`")
    if word.isdigit():
        return len(word) <= 2  # a list number, an ordinal
    letters = word.replace(".", "")
    if not letters.isalpha():
        return False
    if "." in word:
        return all(len(part) <= 2 for part in word.split("."))  # initials
    if word.lower() == word.upper():
        return False  # a script without capitals
    if len(word) == 1 or (word[0].isupper() and len(word) <= 4):
        return True
    if following.isdigit() and len(word) <= 6:
        return True
    plain = unicodedata.normalize("NFD", word.lower())
    latin = "a" <= plain[0] <= "z"
    return latin and len(word) <= 5 and not re.search("[aeiouy]", plain)


def next_unit(text: str, start: int, final: bool = False) -> Optional[int]:
    """Where the next piece worth saying ends, or None while more text is needed (never with ``final``).

    A piece is a sentence, a line or a whole fenced block. It never ends where redaction could still
    change it (``utils.redact.can_split``).
    """
    for match in _ENDING.finditer(text, start):
        end = match.start() if match.group() == "\n" else match.end()
        piece, rest = text[start:end], text[end:]
        if not _has_words(piece) or len(re.findall(r"(?m)^\s*```", piece)) % 2:
            continue
        if match.group() != "\n":
            following = rest.lstrip()[:1]
            if following.islower() or _inside_markup(piece.rsplit("\n", 1)[-1]):
                continue
            if match.group().rstrip(_CLOSERS) == ".":
                before = text[start:match.start()].split()
                if before and _is_shortening(before[-1], following):
                    continue
        if can_split(piece, rest):
            return end
    return len(text) if final else None


def split_units(text: str) -> Iterator[str]:
    """Every piece of a finished text, in order. Joined, they are the text."""
    start = 0
    while start < len(text):
        end = next_unit(text, start, final=True)
        yield text[start:end]
        start = end


# ── What must never be heard ────────────────────────────────────────────────

# Tool calls written as text, model control tokens and reasoning tags. ``engine._extract_text_tool_call``
# and ``engine._is_malformed_model_output`` read the same shapes in a finished response.
_PROTOCOL = re.compile(
    r"\btool_calls\s*(?::|$)|```\s*tool_call|\btool_(?:code|output)\b"
    r"|</?(?:tool_call|tool_response|function)\b"
    r"|(?P<control><unused\d+>|<\|\w|</?think(?:ing)?>)", re.IGNORECASE)
_REASONING = re.compile(r"\s*<(think|thinking)>.*?</\1>", re.IGNORECASE | re.DOTALL)
_DATA_START = re.compile(r"[{\[<`]|\"[^\"\n]*\"\s*:")


def _may_start_reasoning(text: str) -> bool:
    text = text.lstrip().lower()
    return any(tag.startswith(text[:len(tag)]) for tag in ("<think>", "<thinking>"))


def without_reasoning_block(text: str) -> str:
    """``text`` without a reasoning block written before the answer; nothing when it never ends."""
    if text.strip() and _may_start_reasoning(text):
        found = _REASONING.match(text)
        return text[found.end():] if found else ""
    return text


class Speech(Protocol):
    """The voice of one reply, opened by its first sentence. Supplied by the listener."""

    ready: bool  # the voice is loaded, so the first sentence does not wait for it
    interrupted: bool
    spoken_text: str  # the sentences that began to sound

    def say(self, sentence: str) -> None: ...
    def finish(self) -> None: ...
    def cancel(self) -> None: ...


class VoiceReply:
    """One voice request's reply on its way to speech and into the conversation.

    The engine opens a response with ``stream`` only when nothing the model writes can be replaced
    (``streaming.spec.md``, Which responses are spoken early). The first sentence handed over makes the
    response the answer. ``interrupt`` may be called from any thread.
    """

    def __init__(self, speech: Speech, on_first_text: Optional[Callable[[], None]] = None) -> None:
        self._speech = speech
        self._on_first_text = on_first_text
        self._raw = ""
        self._taken = 0  # characters of the response handed to speech or passed over
        self._held = True  # nothing more is spoken until the response is complete
        self._names: tuple = ()
        self._structured = False
        self._rest: Optional[str] = None  # what is left to say of an answer already begun
        self._list_number = 0
        self._closed = False
        self._lock = threading.Lock()
        self._recorded: Optional[tuple] = None  # (dialogue memory, timestamp) of the stored reply
        self._marked = False
        self.record: Optional[Callable[..., None]] = None  # set by the engine: show and store the turn
        self.begun = False  # part of the answer is with speech, so nothing may replace it
        self.opened = False  # speech has at least one sentence

    # -- while the model writes -------------------------------------------------

    def stream(self, tool_names: Collection[str], *, structured: bool = False) -> Callable[[str], None]:
        """Start listening to a response that is the answer once it begins with prose."""
        self._raw, self._taken, self._held = "", 0, False
        self._names = tuple(tool_names)
        self._structured = structured
        return self._add

    def _add(self, text: str) -> None:
        self._raw += text
        if self._held or not self._raw.strip():
            return
        if self._on_first_text is not None:
            self._on_first_text()
            self._on_first_text = None
        if not self.begun and not self._starts_as_prose():
            return
        while self._speech.ready or self.begun:
            end = next_unit(self._raw, self._taken)
            if end is None:
                return
            unit = self._raw[self._taken:end]
            if _PROTOCOL.search(unit):
                self._held = True
                debug_log("streamed reply: tool or control text withheld", "voice")
                return
            self._taken = end
            self._say(scrub_secrets(unit))

    def _starts_as_prose(self) -> bool:
        """Hold a response that opens like data, a tool call or reasoning until it is complete."""
        if not self._structured and self._taken == 0 and _may_start_reasoning(self._raw):
            found = _REASONING.match(self._raw)
            if found is None:
                return False
            self._taken = found.end()
        opening = self._raw[self._taken:].lstrip()
        called = re.match(r"([A-Za-z_]\w*)\s*[:(]", opening)
        if _DATA_START.match(opening) or (called and called.group(1) in self._names):
            self._held = True
            debug_log("streamed reply: response held until it is complete", "voice")
            return False
        return bool(opening)

    # -- when the response is complete ------------------------------------------

    def accepts_final(self, content: str) -> bool:
        """A validated final answer may revise only the part still waiting to be spoken."""
        prefix = self._raw[:self._taken]
        rest = content[self._taken:]
        if rest and self._raw[self._taken:self._taken + 1].isspace() and not rest[0].isspace():
            return False
        return (content.startswith(prefix)
                and scrub_secrets(content) == scrub_secrets(prefix) + scrub_secrets(rest))

    def settle(self, content: str, lookup_dropped: bool = False) -> str:
        """The delivered text of an answer that has begun. Raises when the response turned out malformed."""
        self._raw = content
        if self._structured:
            # Literal control tags can be the topic of a validated reply. They only delay early speech.
            self._rest = scrub_secrets(content[self._taken:])
            return scrub_secrets(content).strip()
        end = self._taken
        for unit in split_units(content[self._taken:]):
            if _PROTOCOL.search(unit):
                debug_log("streamed reply: tool or control text dropped", "voice")
                break
            end += len(unit)
        if any(found["control"] for found in _PROTOCOL.finditer(content, end)):
            raise StreamError("control text inside an answer")
        self._rest = scrub_secrets(content[self._taken:end])
        reply = scrub_secrets(without_reasoning_block(content[:end])).strip()
        if lookup_dropped:
            self._rest = f"{self._rest}\n{NOT_LOOKED_UP}"
            reply = f"{reply} {NOT_LOOKED_UP}"
        return reply

    def speak(self, reply: str, *, whole: bool = False) -> None:
        """Hand over the whole reply, or what is left of one already begun, and end it."""
        try:
            remaining = reply if self._rest is None else self._rest
            for unit in (remaining,) if whole else split_units(remaining):
                self._say(unit)
            if not self.opened and reply.strip():
                wait_for_approval()
                self.opened = True
                self._speech.say(reply)  # nothing in it to pronounce, but it still takes its turn
        finally:
            self.close()

    def broke_off(self) -> str:
        """End an answer the model could not finish. What was said stands and is never repeated."""
        debug_log("streamed reply: the model failed after the answer had begun", "voice")
        self._rest = BROKE_OFF
        said = without_reasoning_block(self._raw[:self._taken])
        reply = f"{scrub_secrets(said).strip()} {BROKE_OFF}"
        self.speak(reply)
        self.record(reply, error=True)
        return reply

    def _say(self, unit: str) -> None:
        text = self._aloud(unit)
        if not text:
            return
        wait_for_approval()
        self.begun = self.opened = True
        try:
            self._speech.say(text)
        except Exception as exc:  # a broken voice must not end the reply; its text is still delivered
            debug_log(f"streamed reply: speech failed ({type(exc).__name__})", "voice")

    def _aloud(self, unit: str) -> str:
        """Without the numbers of a list and lines that hold only markup, as a whole reply is read."""
        lines = []
        for line in unit.split("\n"):
            if not _has_words(line) and not line.lstrip().startswith("```"):
                continue
            number = re.match(r"\s*(\d{1,2})[.)]\s+", line)
            if number and int(number.group(1)) in (1, self._list_number + 1):
                self._list_number = int(number.group(1))
                line = line[number.end():]
            lines.append(line)
        return "\n".join(lines).strip()

    def close(self) -> None:
        """Seal the reply. Speech that is still queued plays to its end."""
        if self.opened and not self._closed:
            self._closed = True
            self._speech.finish()

    # -- an interrupted answer --------------------------------------------------

    def interrupt(self) -> None:
        """Silence the reply. When it was cut short, the conversation keeps only what was said."""
        self._speech.cancel()
        self._mark_interrupted()

    def stopped(self) -> None:
        """The request was stopped before the reply was stored: store what was heard of it, if anything."""
        self._speech.cancel()
        heard = self._speech.spoken_text
        if heard and self._recorded is None and self.record is not None:
            self.record(self._interrupted_text(heard))

    def stored(self, dialogue_memory, timestamp: float) -> None:
        """The turn is in the conversation. An interruption that came first still corrects it."""
        with self._lock:
            self._recorded = (dialogue_memory, timestamp)
        self._mark_interrupted()

    def _mark_interrupted(self) -> None:
        with self._lock:
            if self._marked or self._recorded is None or not self._speech.interrupted:
                return
            self._marked = True
            dialogue_memory, timestamp = self._recorded
            dialogue_memory.interrupt_message(timestamp, self._interrupted_text(self._speech.spoken_text))
        debug_log("interrupted reply: the conversation keeps only what was said", "voice")

    @property
    def owns_reply(self) -> bool:
        """This object speaks the reply and nobody else does."""
        return self.record is not None

    @staticmethod
    def _interrupted_text(heard: str) -> str:
        return f"{heard} {INTERRUPTED}".strip()
