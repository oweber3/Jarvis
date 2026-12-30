"""Only a fresh, complete PC utterance can answer the current Control question."""
from __future__ import annotations

import time

from ..debug import debug_log
from ..listening.spoken_answers import Reading, read
from ..tools import confirmation
from ..tools.confirmation import ORIGIN_VOICE, SafetyTier, VoiceResponseStatus, match_voice_response
from ..utils.redact import redact
from . import session


def playback(text, private_sources):
    """Pin completion to the question that is about to play. A later question may have identical words."""
    if session.PRIVATE_SOURCE not in private_sources:
        return None
    service = session.get_service()
    loop = service.loop if service else None
    question = confirmation.get_confirmation_store().autopilot_question() if loop else None
    pending = loop.asking(question) if question else None
    if not pending or not pending.question or pending.question != redact(text):
        return None

    def finished(played=True, begun=False):
        if loop.asking(question) is pending and confirmation.get_confirmation_store().autopilot_question() is question:
            if begun and not played:
                # Part of a question is no question. With no sound at all it stays, in writing.
                debug_log("the question was cut off by the speaker; withdrawn", "autopilot")
                confirmation.get_confirmation_store().discard_pending(question.request.id)
                service._phase(pending.session, "listening", "The speaker stopped while I was asking. Please ask again.")
                return
            if not played:
                service._phase(pending.session, "asking", pending.question[:120])
            if not question.spoken_at:
                question.spoken_at = time.time()

    return finished


def answer(listener, live, query, onset, end, echo_possible, speaker_accepted):
    """Return true only for an answer. Other requests still go through the usual session routing."""
    service = session.get_service()
    loop = service.loop if service else None
    if not loop or live is not None and (live.is_set() or live.session.loop is not loop):
        return False
    store = confirmation.get_confirmation_store()
    question = store.autopilot_question()
    if not question and not loop.expired_question and not loop.waiting_for_answer:
        return False
    pending = loop.asking(question) if question else None
    if pending is None:
        reading = Reading(match_voice_response(query, listener._last_detected_language or "en", autopilot=True))
    else:
        reading = read(listener, query, question, pending.question, onset, end)
    if reading.status == VoiceResponseStatus.UNRELATED:
        return False
    if live is not None:
        live.settled.set()  # an answer takes nothing back, so what it allows need not wait for it
    if pending is None:
        if not echo_possible:
            service._deliver_text("That question has expired. Please ask again.")
        return True

    def explain(reason):
        service._phase(pending.session, "asking", reason)
        if not pending.explained:
            pending.explained = True
            service._deliver_text(reason, pending.session)
        return True

    if question.request.tier != SafetyTier.CONFIRM_VOICE:
        return explain("Please use the confirmation dialog on this PC.")
    if question.execution_context.get("origin") != ORIGIN_VOICE:
        return explain("Please answer in the desktop chat.")
    if not reading.own:
        return explain("I could not separate your answer from my voice. Please answer after I finish.")
    if reading.status == VoiceResponseStatus.NEGATIVE:
        store.settle(question, reading.status)
        pending.question = ""
        service._deliver_text("Action cancelled.", pending.session)
        return True
    if live is not None and live.cut:
        return explain("I need a complete answer. Please repeat it.")
    if listener._speaker_verifier is not None and not speaker_accepted:
        return explain("I could not verify your voice. Please repeat your answer.")
    if live is None and listener._capture_owner is not service.capture:
        return explain("Please answer again in the current session.")
    _status, action = store.settle(question, reading.status)
    if action is not None:
        service._phase(pending.session, "acting", "")
        store.schedule(action, db=listener.db, cfg=listener.cfg)
    else:
        service._deliver_text("That question has expired. Please ask again.")
    return True
