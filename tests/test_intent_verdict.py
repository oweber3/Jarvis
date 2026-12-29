"""Behaviour of the listener when a voice intent decision arrives."""

import pytest

from tests.judge_helpers import settle_judge
from tests.test_hot_window_input import _create_listener, _install_intent_judge, _make_judgment

REQUEST = "please explain the seasons"
WAKE = "jarvis " + REQUEST
EXTRACTED = "explain seasons"
ECHO = "it will be sunny"
MIXED = ECHO + " " + REQUEST


@pytest.mark.parametrize("confidence", ["low", "medium", "high"])
def test_negative_verdict_keeps_a_leading_wake_request(confidence):
    listener, _ = _create_listener()
    _install_intent_judge(listener, _make_judgment(directed=False, confidence=confidence))
    try:
        listener._process_transcript(WAKE, captured_during_tts=False, captured_tts_start_time=0)
        settle_judge(listener)
        assert listener.state_manager.get_pending_query() == REQUEST
        assert listener._is_engaged()
    finally:
        listener.stop()


# Each tuple gives the collected text for low, medium and high confidence.
# None means the listener ignores the utterance. A wake fallback removes the
# name, whereas a confident directed verdict without a query uses all speech.
@pytest.mark.parametrize("text, hot, reference, directed, query, reasoning, expected", [
    (WAKE, False, "", True, EXTRACTED, "", (EXTRACTED,) * 3),
    (WAKE, False, "", True, "", "", (REQUEST, REQUEST, WAKE)),
    (WAKE, False, "", False, EXTRACTED, "", (REQUEST,) * 3),
    (WAKE, False, "", False, "", "echo", (REQUEST,) * 3),
    (REQUEST, False, "", True, EXTRACTED, "", (None,) * 3),
    (REQUEST, False, "", True, "", "", (None,) * 3),
    (REQUEST, True, "", True, EXTRACTED, "", (EXTRACTED,) * 3),
    (REQUEST, True, "", True, "", "", (None, None, REQUEST)),
    (REQUEST, True, "", False, EXTRACTED, "", (None, None, REQUEST)),
    (REQUEST, True, "", False, "", "echo", (None, None, REQUEST)),
    (ECHO, True, ECHO, True, ECHO, "", (None,) * 3),
    (ECHO, True, ECHO, True, "xyz", "", (None,) * 3),
    (ECHO, True, ECHO, True, "", "", (None,) * 3),
    (ECHO, True, ECHO, False, "", "", (None,) * 3),
    (ECHO, True, ECHO, False, "", "echo", (None,) * 3),
    (ECHO + " xyz", True, ECHO, True, "xyz", "", ("xyz",) * 3),
    (MIXED, True, ECHO, True, REQUEST, "", (REQUEST,) * 3),
    (MIXED, True, ECHO, False, "", "echo", (None, None, MIXED)),
])
def test_verdict_collection(text, hot, reference, directed, query, reasoning, expected):
    for confidence, result in zip(("low", "medium", "high"), expected):
        verdict = _make_judgment(directed, query, confidence=confidence, reasoning=reasoning)
        assert apply(text, hot, reference, verdict) == result, confidence


@pytest.mark.parametrize("text, hot, reference, verdict, start, expected", [
    (WAKE, False, "", None, 20, REQUEST),
    (REQUEST, False, "", None, 20, None),
    (REQUEST, True, "", None, 20, REQUEST),
    (ECHO, True, ECHO, None, 20, None),
    (MIXED, True, ECHO, None, 20, REQUEST),
    (WAKE, False, "", _make_judgment(False, reasoning="echo"), 13, WAKE),
    (WAKE, False, "", _make_judgment(False, reasoning="echo"), 15, REQUEST),
    (ECHO, True, ECHO, _make_judgment(False, reasoning="echo"), 14, ECHO),
    (ECHO, True, ECHO, _make_judgment(False, reasoning="echo"), 15, None),
])
def test_fallback_and_echo_grace(text, hot, reference, verdict, start, expected):
    assert apply(text, hot, reference, verdict, start) == expected


def apply(text, hot, reference, verdict, start=20):
    listener, _ = _create_listener(hot_window_seconds=3)
    try:
        _install_intent_judge(listener, verdict)
        listener.echo_detector._last_tts_text = reference
        listener.echo_detector._last_tts_finish_time = 10
        listener._apply_intent(
            verdict, text_lower=text, could_be_hot_window=hot, hot_window_open=hot, echo_reference=reference,
            engaged_here=False, received_during_tts=False, active_tts_overlapped=False,
            captured_tts_start_time=0, spoken=None, utterance_start_time=start,
            last_finish=10, skip=False)
        if listener.state_manager.is_collecting():
            return listener.state_manager.get_pending_query()
    finally:
        listener.stop()


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("during, stop, expected", [
    (False, True, EXTRACTED),
    (True, True, None),
    (True, False, EXTRACTED),
])
def test_stop_applies_only_to_overlapping_playback(available, during, stop, expected):
    listener, tts = _create_listener(tts_speaking=during)
    judge = _install_intent_judge(listener, _make_judgment(query=EXTRACTED, stop=stop))
    judge.available = available
    try:
        listener._process_transcript(WAKE, captured_during_tts=during, captured_tts_start_time=0)
        settle_judge(listener)
        assert listener.state_manager.get_pending_query() == ((expected or "") if available else REQUEST)
        assert tts.interrupt.called == (available and during and stop)
    finally:
        listener.stop()
