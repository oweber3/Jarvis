"""Only a fresh, complete PC utterance can answer the current Control question."""
from __future__ import annotations

import time

from ..tools.confirmation import ORIGIN_VOICE, SafetyTier, VoiceResponseStatus, get_confirmation_store, match_voice_response
from ..utils.redact import redact
from . import session


def playback(text, private_sources):
    """Pin completion to the question that is about to play. A later question may have identical words."""
    if session.PRIVATE_SOURCE not in private_sources:
        return None
    service = session.get_service()
    loop = service.loop if service else None
    question = get_confirmation_store().autopilot_question() if loop else None
    pending = loop.asking(question) if question else None
    if not pending or not pending.question or pending.question != redact(text):
        return None

    def finished(played=True):
        if loop.asking(question) is pending and get_confirmation_store().autopilot_question() is question:
            if not played:
                service._phase(pending.session, "asking", pending.question[:120])
            if not question.spoken_at:
                question.spoken_at = time.time()

    return finished


def answer(listener, live, query, onset, echo_possible, speaker_accepted):
    """Return true only for an answer. Other requests still go through the usual session routing."""
    service = session.get_service()
    loop = service.loop if service else None
    if not loop or live is not None and (live.is_set() or live.session.loop is not loop):
        return False
    store = get_confirmation_store()
    question = store.autopilot_question()
    if not question and not loop.expired_question and not loop.waiting_for_answer:
        return False
    language = listener._last_detected_language or "en"
    status = match_voice_response(query, language, autopilot=True)
    if status == VoiceResponseStatus.UNRELATED:
        return False
    if live is not None:
        live.settled.set()  # an answer takes nothing back, so what it allows need not wait for it
    pending = loop.asking(question) if question else None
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
    if live is not None and live.cut:
        return explain("I need a complete answer. Please repeat it.")
    if echo_possible or not question.spoken_at or onset <= question.spoken_at:
        return explain("I could not separate your answer from my voice. Please answer after I finish.")
    if listener._speaker_verifier is not None and not speaker_accepted:
        return explain("I could not verify your voice. Please repeat your answer.")
    if live is None and listener._capture_owner is not service.capture:
        return explain("Please answer again in the current session.")
    status, action = store.answer_autopilot(question, query, language, onset)
    if action is not None:
        service._phase(pending.session, "acting", "")
        store.schedule(action, db=listener.db, cfg=listener.cfg)
    elif status == VoiceResponseStatus.NEGATIVE:
        pending.question = ""
        service._deliver_text("Action cancelled.", pending.session)
    else:
        service._deliver_text("That question has expired. Please ask again.")
    return True
