"""Voice intent decisions stay ordered without delaying capture or Stop."""

import io
import threading
import time

import pytest

from jarvis import assistant_state
from jarvis.config import get_default_config
from jarvis.listening.intent_judge import IntentJudge, IntentJudgeConfig
from jarvis.listening.listener import _TranscriptionResult
from jarvis.listening.speaker_verification import Verdict
from jarvis.listening.state_manager import StateManager
from jarvis.listening.wake_detection import extract_query_after_wake, is_wake_word_detected
from jarvis.reply.cancellation import current_cancel
from test_llm_streaming_contract import model  # noqa: F401
from tests.test_hot_window_input import _create_listener, _install_intent_judge, _make_judgment


def hear(listener, text, verdict=Verdict.UNKNOWN, during=False):
    now = time.time()
    listener._handle_transcription_result(_TranscriptionResult(
        text, "en", (), now - 1, now, now, .1, listener._dictation_generation, during,
        listener.echo_detector._tts_start_time, verdict))


def until(listener, condition, timeout=2):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "listener made no progress"
        listener._check_query_timeout()
        time.sleep(.002)


@pytest.fixture
def blocked(monkeypatch):
    monkeypatch.setattr("jarvis.fastpath.dispatcher.match_command", lambda *a, **k: None)
    listener, _ = _create_listener()
    listener.cfg.intent_judge_timeout_sec = 6
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    calls = []

    def judge(current_text, **kwargs):
        calls.append((current_text, threading.get_ident(), current_cancel()))
        entered.set()
        if len(calls) == 1:
            release.wait(5)
        returned.set()
        return _make_judgment(query=current_text.removeprefix("jarvis "))

    _install_intent_judge(listener, None).judge.side_effect = judge
    try:
        yield listener, entered, release, returned, calls
    finally:
        release.set()
        listener.stop()


@pytest.mark.parametrize("during", [False, True])
def test_stop_preempts_five_second_judge_and_discards_late_verdict(blocked, during):
    listener, entered, release, returned, calls = blocked
    if during:
        listener.tts.is_speaking.return_value = True
        listener.track_tts_start("A completely different answer")
    start = time.monotonic()
    hear(listener, "jarvis explain the seasons", during=during)
    assert entered.wait(.5)
    assert time.monotonic() - start < .5
    start = time.monotonic()
    hear(listener, "stop" if during else "jarvis stop", during=during)
    assert calls[0][2].wait(.25)
    assert time.monotonic() - start < .3
    if during:
        assert listener.tts.interrupt.called
        listener.tts.is_speaking.return_value = False
    release.set()
    assert returned.wait(1)
    hear(listener, "jarvis")
    until(listener, listener.state_manager.is_collecting)
    assert listener.state_manager.get_pending_query() == ""


def test_ordered_collection_and_listener_thread(blocked):
    listener, entered, release, _, calls = blocked
    changes = []
    unsub = assistant_state.subscribe(lambda state: changes.append(threading.get_ident()))
    try:
        hear(listener, "jarvis explain tides")
        assert entered.wait(.5)
        hear(listener, "on the moon")
        assert not listener.state_manager.is_collecting()
        release.set()
        until(listener, lambda: listener.state_manager.get_pending_query() == "explain tides on the moon")
        assert calls[0][1] != threading.get_ident()
        assert changes and set(changes) == {threading.get_ident()}
    finally:
        unsub()


def test_bounded_backlog_preserves_order_and_stop_still_preempts(blocked, capsys):
    listener, entered, release, _, calls = blocked
    hear(listener, "jarvis request 0")
    assert entered.wait(.5)
    for i in range(1, 40):
        hear(listener, f"jarvis request {i}")
    assert len(calls) == 1
    assert "behind" in capsys.readouterr().out
    release.set()
    until(listener, lambda: not listener._speech_pending())
    assert 1 < len(calls) < 40
    assert [text for text, *_ in calls] == [f"jarvis request {i}" for i in range(len(calls))]


@pytest.mark.parametrize("reset", ["dictation", "manual", "shutdown"])
def test_invalidated_verdict_cannot_restore_a_request(blocked, reset):
    listener, entered, release, returned, calls = blocked
    hear(listener, "jarvis explain tides")
    assert entered.wait(.5)
    if reset == "dictation":
        listener._dictation_active = True
        listener._dictation_active = False
    elif reset == "manual":
        listener.toggle_manual_wake()
        listener._check_query_timeout()
    else:
        listener.stop()
    assert calls[0][2].wait(.25)
    release.set()
    assert returned.wait(1)
    until(listener, lambda: not listener._speech_pending())
    assert not listener.state_manager.is_collecting()


def test_configured_aliases_do_not_turn_ordinary_words_into_a_wake():
    cfg = get_default_config()
    name, aliases = cfg["wake_word"], cfg["wake_aliases"]
    text = "the jar is empty"
    assert not is_wake_word_detected(text, name, aliases)
    assert extract_query_after_wake(text, name, aliases) == text
    for variant in (name, *aliases, "jarvas"):
        assert is_wake_word_detected(f"hello {variant}!", name, aliases)
    assert not is_wake_word_detected("megajarvisland", name, aliases)
    assert extract_query_after_wake("alpha alphabet", "alpha", []) == "alphabet"


@pytest.mark.parametrize("terminal", [False, True])
def test_console_shows_the_turn_but_debug_and_issue_reports_omit_its_content(monkeypatch, terminal):
    import sys
    from types import SimpleNamespace

    listener, _ = _create_listener()
    secret = "silver hummingbird"
    output = io.StringIO()
    output.isatty = lambda: terminal
    monkeypatch.setattr(sys, "stdout", output)
    saved = io.StringIO()
    monkeypatch.setattr(sys, "stderr", saved)
    monkeypatch.setattr("jarvis.debug._is_debug_enabled", lambda: True)
    monkeypatch.setattr("jarvis.fastpath.dispatcher.match_command", lambda *a, **k: None)
    listener._intent_judge = IntentJudge(IntentJudgeConfig(cfg=listener.cfg))
    response = '{"directed":true,"query":"silver hummingbird","reasoning":"silver hummingbird"}'
    backend = SimpleNamespace(chat=lambda *a, **k: {"message": {"content": response}})
    monkeypatch.setattr("jarvis.listening.intent_judge.get_llm_backend", lambda cfg: backend)
    try:
        hear(listener, "jarvis " + secret)
        until(listener, listener.state_manager.is_collecting)
        listener.state_manager.clear_collection()
        assert secret not in saved.getvalue()
        from desktop_app.report_filter import report_safe_log
        console = output.getvalue()
        assert console.count("📝 Heard:") == 1
        assert f'📝 Heard: "jarvis {secret}"' in console
        assert f'Intent (wake word): directed → "{secret}"' in console
        assert f"Working on it: {secret}" in console
        assert secret not in report_safe_log(console)
    finally:
        listener.stop()


def test_hot_expiry_cannot_publish_idle_over_new_collection(monkeypatch):
    manager = StateManager(echo_tolerance=0, hot_window_seconds=60)
    manager.schedule_hot_window_activation()
    deadline = time.monotonic() + 1
    while not manager.is_hot_window_active():
        assert time.monotonic() < deadline
        time.sleep(.002)
    try:
        def start_on_expiry(message, category):
            if "expired" in message:
                manager.start_collection("new request")

        monkeypatch.setattr("jarvis.listening.state_manager.debug_log", start_on_expiry)
        manager.expire_hot_window()
        assert manager.is_collecting()
        assert assistant_state.current() is assistant_state.AssistantState.LISTENING
    finally:
        manager.stop()


def test_stop_closes_a_stalled_judge_connection(model, monkeypatch):
    model.stall = "headers"
    listener, _ = _create_listener()
    listener._intent_judge = IntentJudge(IntentJudgeConfig(cfg=listener.cfg, timeout_sec=5))
    monkeypatch.setattr("jarvis.listening.intent_judge.get_llm_backend", lambda cfg: model.backend)
    try:
        hear(listener, "jarvis explain the seasons")
        assert model.waiting.wait(2)
        hear(listener, "jarvis stop")
        assert model.disconnected.wait(.3)
        assert listener._intent_judge.available
    finally:
        listener.stop()


def test_console_shows_each_transcript_once_before_judgement_including_stop(blocked, capsys):
    voice, started, *_ = blocked
    hear(voice, "jarvis explain the seasons")
    assert started.wait(1)
    hear(voice, "jarvis stop")
    assert [line for line in capsys.readouterr().out.splitlines() if "Heard:" in line] == [
        '📝 Heard: "jarvis explain the seasons"', '📝 Heard: "jarvis stop"']


def test_console_shows_unavailable_reason_and_detected_echo(capsys):
    listener, tts = _create_listener()
    judge = _install_intent_judge(listener, None)
    judge.last_failure_reason = "no response from backend"
    try:
        hear(listener, "jarvis explain seasons")
        until(listener, listener.state_manager.is_collecting)
        assert "Intent judge: unavailable (no response from backend)" in capsys.readouterr().out
        listener.track_tts_start("this text is a spoken answer")
        tts.is_speaking.return_value = True
        hear(listener, "this text is a spoken answer", during=True)
        assert 'Heard (echo): "this text is a spoken answer"' in capsys.readouterr().out
    finally:
        listener.stop()
