"""PC voice from capture to reply, with no device or external provider."""
import threading
import time

import numpy as np
import pytest

from jarvis.listening import speech_detector
from tests.test_listener_speech_detector import make_listener, feed, ready, Session
from tests.test_judge_worker import blocked, hear, until


@pytest.mark.parametrize("rate", [44100, 48000])
def test_configured_stereo_reaches_whisper_at_16khz(make_listener, rate):
    listener = make_listener(sample_rate=rate, rate=rate)
    for level in [.25] * 20 + [0] * 7:
        listener._process_audio_block(np.full((rate // 50, 2), level, np.float32))
    audio = listener._transcription_jobs_q.get_nowait().audio
    assert audio.shape == (6400,)
    np.testing.assert_allclose(audio, .25)


def test_auto_uses_only_local_model(make_listener, monkeypatch):
    def load(model, folder, download):
        if download:
            raise AssertionError("Unexpected download")
        return Session()

    monkeypatch.setattr(speech_detector.Model, "session", load)
    listener = make_listener(speech_detector="auto")
    ready(listener)
    feed(listener, [.25] * 10 + [-.01] * 14)
    assert not listener.is_speech_active


def test_unverified_auto_model_reports_fallback(make_listener, monkeypatch, capsys):
    def fail(*args):
        raise ValueError

    events = []
    monkeypatch.setattr("jarvis.listening.listener.emit_desktop_event", events.append)
    monkeypatch.setattr(speech_detector.Model, "session", fail)
    listener = make_listener(speech_detector="auto")
    ready(listener)
    feed(listener, [-.01] * 8 + [0] * 6)
    assert listener._transcription_jobs_q.get_nowait().speech_end_time == pytest.approx(100.16)
    assert "WebRTC" in capsys.readouterr().out
    assert "detector_fallback" in events


def test_stalled_judge_cannot_block_leading_request_or_the_next_one(blocked):
    listener, entered, release, returned, calls = blocked
    dispatched = []
    listener._dispatch_query = dispatched.append
    listener.state_manager.voice_collect_seconds = .05
    hear(listener, "jarvis explain tides")
    assert entered.wait(.5)
    until(listener, lambda: dispatched, timeout=1)
    assert calls[0][2].is_set()
    hear(listener, "jarvis explain seasons")
    until(listener, lambda: len(dispatched) == 2, timeout=1)
    release.set()
    assert returned.wait(1)
    listener._check_query_timeout()
    assert dispatched == ["explain tides", "explain seasons"]


@pytest.mark.parametrize("case", ["stable", "changing", "ambient", "other", "resumes"])
def test_continuing_background_speech_can_end_only_a_stable_addressed_request(case):
    from tests.audio_harness.listener_harness import ListenerHarness
    from jarvis.listening.speaker_verification import Verdict

    class Verifier:
        def check(self, audio):
            return Verdict.OTHER if case == "other" else Verdict.OWNER

    def transcript(audio, start, end):
        if case == "ambient":
            return "two different stories"
        if case == "changing":
            return f"Jarvis explain page {len(audio)}"
        return "Jarvis explain the tides"

    with ListenerHarness({"speech_detector": "auto", "fast_commands_enabled": False},
                         transcriber=transcript, speaker_verifier=Verifier()) as h:
        h.listener._vad = AlwaysSpeech()
        audio = np.full(16000 * 8, .01, np.float32)
        audio[:16000 * 3] = .25
        if case == "resumes":
            audio[16000 * 4:] = .25
        h.play(audio)
        if case == "stable":
            assert h.dispatched == ["explain the tides"]
        else:
            assert not h.dispatched


class AlwaysSpeech:
    def is_speech(self, pcm, rate):
        return True


@pytest.fixture
def question():
    from jarvis.tools.confirmation import ConfirmationRequest, SafetyTier, get_confirmation_store
    store = get_confirmation_store()
    flag = threading.Event()
    request = ConfirmationRequest("test", SafetyTier.CONFIRM_VOICE, "clear", "sample", {})
    store.set_pending(request, {"cancel_event": flag, "origin": "voice"})
    try:
        yield flag, store
    finally:
        store.clear_pending()


def test_only_live_speech_after_the_spoken_question_can_approve(question):
    from jarvis.tools.confirmation import VoiceResponseStatus
    from tests.test_hot_window_input import _create_listener
    flag, store = question
    listener, tts = _create_listener()
    try:
        listener._speak_reply("Clear sample?", reply_flag=flag)
        before = time.time()
        assert store.handle_voice_response("yes", started_at=before) == VoiceResponseStatus.UNRELATED
        tts.speak.call_args.kwargs["first_audio_callback"]()
        tts.speak.call_args.kwargs["completion_callback"]()
        assert store.handle_voice_response("yes", started_at=before) == VoiceResponseStatus.UNRELATED
        assert store.handle_voice_response("yes", started_at=time.time() + .1) == VoiceResponseStatus.AFFIRMATIVE
    finally:
        listener.stop()


def test_failed_speaker_discards_question_and_never_opens_a_window(question, monkeypatch, capsys):
    from tests.test_voice_latency import make_tts, FakeVoice
    from tests.test_hot_window_input import _create_listener
    from jarvis import assistant_state

    flag, store = question
    listener, _ = _create_listener(echo_tolerance=.01)
    listener.tts = make_tts(FakeVoice())
    failed = threading.Event()

    def unavailable(**kwargs):
        failed.set()
        raise OSError("private device")

    monkeypatch.setattr("sounddevice.OutputStream", unavailable)
    monkeypatch.setattr("sounddevice._terminate", lambda: None)
    monkeypatch.setattr("sounddevice._initialize", lambda: None)
    try:
        listener._speak_reply("Clear sample?", reply_flag=flag)
        assert failed.wait(1)
        until(listener, lambda: not store.has_pending())
        assert not listener.state_manager.was_speech_during_hot_window(0)
        assert assistant_state.current() == assistant_state.AssistantState.IDLE
        out = capsys.readouterr().out
        assert "speaker" in out and "private device" not in out
    finally:
        listener.tts.stop()
        listener.stop()


def test_queued_yes_cannot_approve_a_later_question(question, mock_config, dialogue_memory):
    from jarvis.reply.cancellation import cancel_scope
    from jarvis.reply.engine import run_reply_engine

    flag, store = question
    with cancel_scope(threading.Event()):
        run_reply_engine(None, mock_config, None, "yes", dialogue_memory, origin="voice")
    assert store.has_pending_voice()


def test_slow_reply_names_its_provider_once_without_opening_a_hot_window(monkeypatch):
    from jarvis.bridge import modes
    from jarvis.listening.latency import TurnLatency
    from tests.test_hot_window_input import _create_listener

    entered, release = threading.Event(), threading.Event()
    listener, tts = _create_listener()
    listener._turn = TurnLatency(time.time() - 8)
    tts.ready = True
    events = []
    monkeypatch.setattr(modes, "active_mode", lambda: "codex")
    monkeypatch.setattr("jarvis.listening.listener.emit_desktop_event", events.append)

    def wait(*args, **kwargs):
        entered.set()
        release.wait(5)
        return "An answer."

    monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", wait)
    try:
        listener._dispatch_query("private text")
        assert entered.wait(2)
        listener._check_query_timeout()
        listener._check_query_timeout()
        assert [event.value for event in events] == ["waiting_codex"]
        assert len(tts.speak.call_args_list) == 1
        assert "Codex" in tts.speak.call_args.args[0]
        tts.speak.call_args.kwargs["completion_callback"]()
        assert not listener.state_manager.was_speech_during_hot_window(0)
        release.set()
        until(listener, lambda: len(tts.speak.call_args_list) > 1)
        assert tts.speak.call_args.args[0] == "An answer."
    finally:
        release.set()
        listener.stop()


def test_deadline_stops_only_the_stalled_request_and_reports_failure(monkeypatch):
    from tests.test_hot_window_input import _create_listener
    from jarvis.reply.cancellation import current_cancel

    listener, tts = _create_listener()
    started, release = threading.Event(), threading.Event()
    signals = []

    def stall(*args, **kwargs):
        signals.append(current_cancel())
        started.set()
        release.wait(4)
        return "Late."

    monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", stall)
    monkeypatch.setattr("jarvis.listening.listener.REPLY_LIMIT", .1, raising=False)
    try:
        listener._dispatch_query("private text")
        assert started.wait(2)
        until(listener, lambda: tts.speak.called, timeout=1)
        assert signals[0].is_set()
        release.set()
        until(listener, lambda: not listener._pending_replies)
        assert "too long" in tts.speak.call_args.args[0]
    finally:
        release.set()
        listener.stop()


def test_bare_wake_after_idle_prepares_local_chat_without_waiting_or_repeating(monkeypatch):
    from jarvis.bridge import modes
    from tests.test_hot_window_input import _create_listener

    listener, _ = _create_listener()
    listener.cfg.llm_chat_model = "offline"
    listener.cfg.llm_provider = "ollama"
    listener.cfg.low_power_mode = False
    listener._last_model_use = time.monotonic() - 3600
    monkeypatch.setattr(modes, "active_mode", lambda: "local")
    loaded, release = threading.Event(), threading.Event()
    calls = []

    def warm(cfg, model, timeout):
        calls.append(model)
        loaded.set()
        release.wait(2)
        return True

    monkeypatch.setattr("jarvis.listening.listener.warm_up_chat_model", warm)
    try:
        hear(listener, "jarvis")
        assert listener.state_manager.is_collecting() and loaded.wait(.5)
        hear(listener, "jarvis")
        assert calls == ["offline"]
    finally:
        release.set()
        listener.stop()


def test_voice_deadline_does_not_interrupt_other_speech(question, monkeypatch):
    from tests.test_hot_window_input import _create_listener
    from tests.test_voice_latency import FakeVoice, FakeOutputStream, make_tts

    monkeypatch.setattr("sounddevice.OutputStream", FakeOutputStream)
    listener, _ = _create_listener()
    listener.tts = make_tts(FakeVoice())
    flag, store = question
    try:
        previous = listener.tts.open_utterance()
        listener._watch_reply(flag)
        listener._speak_reply("Clear sample?", reply_flag=flag)
        listener._waits[flag].deadline = 0
        listener._report_wait()
        assert flag.is_set() and not store.has_pending_voice()
        assert not previous.interrupted
        previous.append("Earlier reply.")
        previous.finish()
        until(listener, lambda: previous.spoken_text)
        assert previous.spoken_text == "Earlier reply."
    finally:
        listener.tts.stop()
        listener.stop()
