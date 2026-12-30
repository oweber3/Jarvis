"""Spoken answers to a question Jarvis asked aloud, for ordinary confirmations and for Control's.

A question names yes and no itself, so its own sound could answer it. What tells the two apart is when the question
finished playing (``PendingConfirmation.spoken_at``, set only when the speaker took its last sample) and what it said.
See ``listening.spec.md``, Answering a question.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..debug import debug_log
from ..tools import confirmation
from ..tools.confirmation import (
    ORIGIN_VOICE, VoiceResponseStatus, contains_words, match_voice_response, phrase_words,
    subject,
)

LATE_SEC = .25  # the end of playback can be noticed this late
ASK_AGAIN = "I need a clear answer. Please say it again."


@dataclass(frozen=True)
class Reading:
    status: VoiceResponseStatus
    own: bool = True    # surely the user's voice, not Jarvis's


def read(listener: Any, text: str, question: Any, asked: str, onset: float, end: float) -> Reading:
    """What ``text`` answers to ``question``, which Jarvis asked in the words ``asked``."""
    def match(words: str) -> VoiceResponseStatus:
        return match_voice_response(words, listener._last_detected_language or "en", about=subject(question.request),
                                    autopilot=question.request.tool_name == "autopilotAction")

    status, over = match(text), question.spoken_at
    words, said = phrase_words(text), phrase_words(asked)
    if over and onset > over:
        return Reading(status, not _said_since(listener, over, onset, words))
    if over and end > over:
        following = _following(words, said)
        if following:  # in one breath with the end of the question
            return Reading(match(" ".join(following)))
    if len(words) > 1 and contains_words(said, words):
        return Reading(VoiceResponseStatus.UNRELATED, False)
    # A no needs less certainty than a yes: the question's own can neither start this late nor use other words.
    own = status == VoiceResponseStatus.NEGATIVE and bool(said) and (
        bool(over) and onset > over - LATE_SEC or not contains_words(said, words))
    return Reading(status, own)


def _following(words: tuple, said: tuple) -> tuple:
    """What was heard after the last words of the question."""
    tail = said[-3:]
    ends = [i + len(tail) for i in range(len(words) - len(tail) + 1) if tail and words[i:i + len(tail)] == tail]
    return words[ends[-1]:] if ends else ()


def _said_since(listener: Any, over: float, onset: float, words: tuple) -> bool:
    """Whether something Jarvis began to say after the question could have been heard as these words."""
    playback = listener.echo_detector.playback
    return bool(playback and playback.start >= over and contains_words(phrase_words(playback.text), words)
                and (not playback.finish or onset < playback.finish + listener.echo_detector.echo_tolerance))


def answer(listener: Any, text: str, onset: float, end: float, *, near: bool, speaker_accepted: bool) -> bool:
    """Take a clear yes or no to an ordinary question, for as long as it is open. ``near`` means that the user spoke
    to Jarvis (its name or the follow-up window). Returns whether the words were an answer."""
    store = confirmation.get_confirmation_store()
    question = store.get_pending()
    if question is None or not question.asked or question.request.tool_name == "autopilotAction":
        return False
    context = question.execution_context
    if (not store.has_pending_voice() or context.get("origin") != ORIGIN_VOICE
            or end <= question.request.created_at):
        return False
    reading = read(listener, text, question, question.asked, onset, end)
    if reading.status == VoiceResponseStatus.UNRELATED:
        return False
    verified = near or speaker_accepted or listener._speaker_verifier is None
    if not reading.own or reading.status == VoiceResponseStatus.AFFIRMATIVE and not verified:
        debug_log("an answer that could not be told apart was not taken", "safety")
        if not question.explained:
            question.explained = True
            ask_again(listener, question)
        return True
    status, action = store.settle(question, reading.status)
    if status == VoiceResponseStatus.AFFIRMATIVE:
        store.schedule(action, db=listener.db, cfg=listener.cfg)
    elif status == VoiceResponseStatus.NEGATIVE:
        if listener._latest_spoken_reply is context["cancel_event"]:
            listener._stop_reply_in_progress()  # no need to hear the rest of the question
        listener._deliver_confirmed_result("Action cancelled.", False)
    else:
        return False
    return True


def ask_again(listener: Any, question: Any) -> None:
    """Keep the question open. These words hold no yes or no, so their sound cannot answer it."""
    confirmation.get_confirmation_store().extend(question)
    listener._deliver_confirmed_result(ASK_AGAIN, None)
