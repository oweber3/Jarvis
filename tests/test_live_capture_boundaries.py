"""Session boundaries use real listener processing with simulated capture, speech and Windows."""
import queue
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis.listening import rolling
from jarvis.autopilot.planner import Step
from tests.audio_harness.listener_harness import ListenerHarness
from tests.test_autopilot_control import act, rig, wait

pytestmark = pytest.mark.unit


@pytest.fixture
def audio(monkeypatch):
    monkeypatch.setattr(rolling.Decoder, "start", lambda *_: None)
    with ListenerHarness({"autopilot_enabled": True, "fast_commands_enabled": False, "speech_detector": "auto",
                          "windows_tools_enabled": False},
                         capture_rate=48000, with_tts=True) as h:
        h.listener._vad = SimpleNamespace(is_speech=lambda pcm, _: any(pcm))
        h.listener._transcribe_audio = lambda clip, **kwargs: h._transcribe(clip)
        yield h
        h.listener.stop()


def queue_phrase(h, level=.15):
    for amplitude in [level] * 45 + [0.] * 60:
        h.clock.advance(.02)
        h.listener._on_audio(np.full((960, 2), amplitude, np.float32), 960, None, None)


def drain_capture(h):
    while not h.listener._audio_q.empty():
        h.listener._consume_audio_block(h.listener._audio_q.get_nowait())


@pytest.mark.parametrize("before", ["off", "guide", "previous"])
def test_queued_speech_cannot_command_new_control(audio, rig, before):
    if before == "off":
        rig.service.stop()
    elif before == "guide":
        rig.service.start("guide")
    audio.transcriber = lambda *_: "Click Save"
    queue_phrase(audio)
    if before == "previous":
        rig.service.stop()
    rig.service.start("control")
    rig.planner.steps = [act(last=True, say="Saved.")]
    drain_capture(audio)
    audio._drain()
    speech = rig.service._session.speech
    if speech:
        assert speech.idle.wait(2)
    assert not rig.planner.asked and not rig.hands.done


def test_level_change_cannot_accept_audio_while_the_frame_still_says_guide(audio, rig, monkeypatch):
    rig.service.start("guide")
    audio.transcriber = lambda *_: "Click Save"
    with monkeypatch.context() as switch:
        switch.setattr(rig.service._session.brain, "prepare", lambda *_: queue_phrase(audio))
        rig.service.start("control")
    rig.planner.steps = [act(last=True, say="Saved.")]
    drain_capture(audio)
    audio._drain()
    speech = rig.service._session.speech
    if speech:
        assert speech.idle.wait(2)
    assert not rig.planner.asked and not rig.hands.done


def test_queued_session_words_are_not_logged_or_dispatched_after_stop(audio, rig, capsys):
    audio.transcriber = lambda *_: "Jarvis read confidential note"
    queue_phrase(audio)
    rig.service.stop()
    drain_capture(audio)
    audio._drain()
    audio.play(np.zeros(48000, np.float32))
    assert "confidential" not in capsys.readouterr().out
    assert not audio.dispatched


def test_full_previous_queue_does_not_lose_the_question_following_stop(audio, rig):
    audio.listener._audio_q = queue.Queue(maxsize=105)
    queue_phrase(audio, .04)
    assert audio.listener._audio_q.full()
    rig.service.stop()
    audio.transcriber = lambda pcm, *_: "Jarvis what time is it" if pcm.max() > .1 else "Click Save"
    queue_phrase(audio)
    drain_capture(audio)
    audio._drain()
    audio.play(np.zeros(48000, np.float32))
    assert audio.dispatched == ["what time is it"]


@pytest.mark.parametrize("transition", ["stop", "guide", "control", "restart", "start", "round trip"])
def test_question_immediately_after_transition_reaches_only_new_destination(audio, rig, transition):
    if transition == "start":
        rig.service.stop()
    elif transition == "control":
        rig.service.start("guide")
    audio.play(np.full(16000, .2, np.float32), text="show me this")
    if transition in ("stop", "restart"):
        rig.service.stop()
    if transition in ("guide", "round trip"):
        rig.service.start("guide")
    if transition not in ("stop", "guide"):
        rig.service.start("control")
    rig.planner.steps = [Step("other")]
    rig.planner.plan = lambda *args, **kwargs: rig.planner.steps.pop(0)
    replies = []
    audio.listener._reply_to_aside = lambda text, *_: replies.append(text)
    audio.play(np.zeros(1600, np.float32))
    audio.play(np.full(16000, .15, np.float32), text="Jarvis what time is it")
    audio.play(np.zeros(48000, np.float32))
    if rig.service.active and rig.service._session.speech:
        assert rig.service._session.speech.idle.wait(2)
    assert replies + audio.dispatched == ["what time is it"]


def test_stuck_voice_detector_cannot_convert_ended_live_speech_to_an_ordinary_probe(audio, rig, capsys):
    audio.listener._vad.is_speech = lambda *_: True
    audio.play(np.full(16000, .25, np.float32), text="Jarvis explain this private note")
    rig.service.stop()
    audio.play(np.full(96000, .01, np.float32))
    assert "private note" not in capsys.readouterr().out
    assert not audio.dispatched


@pytest.mark.parametrize("delayed", ["queue", "router"])
def test_ordinary_request_waiting_for_the_reply_engine_cannot_reach_new_control(audio, rig, monkeypatch, delayed):
    from jarvis import daemon
    from jarvis.reply.cancellation import current_cancel

    rig.service.stop()
    audio.play(np.zeros(3200, np.float32))
    listener = audio.listener
    flag = threading.Event()
    routed = []

    def route(*args, **kwargs):
        if delayed == "router":
            rig.service.start("control")
        routed.append(True)
        return rig.service.instruct("Click Save", "en", current_cancel())

    monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", route)
    rig.planner.steps = [act(last=True, say="Saved.")]
    with daemon.query_lock():
        listener._submit_reply("Click Save", flag, True)
        if delayed == "queue":
            rig.service.start("control")
    listener._reply_executor.shutdown(wait=True)
    assert routed == ([True] if delayed == "router" else [])
    assert not rig.planner.asked and not rig.hands.done and not audio.tts.spoken


@pytest.mark.parametrize("delay", ["capture", "transcription"])
@pytest.mark.parametrize("words", ["Click Save", "wait"])
def test_later_playback_cannot_erase_the_echo_reference_or_suppress_a_correction(audio, rig, delay, words):
    audio.transcriber = lambda *_: words
    rig.planner.steps = [Step("say", "Waiting.")]
    audio.tts.speaking = True
    audio.listener.track_tts_start("Click Save", private_sources=("autopilot",))
    queue_phrase(audio)
    if delay == "transcription":
        drain_capture(audio)
    audio.listener.echo_detector.track_tts_finish()
    audio.clock.advance(.1)
    audio.listener.track_tts_start("Please give me another moment.")
    drain_capture(audio)
    audio._drain()
    speech = rig.service._session.speech
    if speech:
        assert speech.idle.wait(2)
    assert [q.instruction for q in rig.planner.asked] == (["wait"] if words == "wait" else [])


def test_confidence_filter_blocks_truncated_probe_even_without_a_callback(audio, rig):
    rig.service.stop()
    listener = audio.listener
    listener._vad.is_speech = lambda *_: True
    listener.model = SimpleNamespace(supported_languages=["en"], transcribe=lambda *a, **kw: (
        [SimpleNamespace(avg_logprob=-.1, text="Jarvis open the file"),
         SimpleNamespace(avg_logprob=-.8, text="no wait")], SimpleNamespace(language="en")))
    listener._whisper_backend, listener._whisper_device = "faster-whisper", "cpu"
    del listener._transcribe_audio
    audio.play(np.full(48000, .25, np.float32))
    audio.play(np.full(80000, .01, np.float32))
    assert not audio.dispatched


def test_playback_tail_is_measured_at_capture_even_when_the_queue_stalls(audio, rig):
    audio.transcriber = lambda *_: "Click Save"
    rig.planner.steps = [act(last=True, say="Saved.")]
    audio.listener.track_tts_start("Click Save", private_sources=("autopilot",))
    audio.listener.echo_detector.track_tts_finish()
    queue_phrase(audio)
    audio.clock.advance(3)
    audio.listener.track_tts_start("Please give me another moment.")
    drain_capture(audio)
    audio._drain()
    speech = rig.service._session.speech
    if speech:
        assert speech.idle.wait(2)
    assert not rig.planner.asked and not rig.hands.done


def test_side_question_has_the_same_deadline_as_an_ordinary_reply(audio, monkeypatch):
    from jarvis.bridge import modes
    from jarvis.listening.latency import TurnLatency
    monkeypatch.setattr(modes, "active_mode", lambda: "codex")
    started, finish = threading.Event(), threading.Event()
    stopped = []

    def stall(query, language, turn, flag, *args, **kwargs):
        started.set()
        finish.wait(2)
        stopped.append(flag.is_set())

    listener = audio.listener
    listener._generate_reply = stall
    listener._turn = TurnLatency(audio.clock.now)
    listener._reply_to_aside("weather", "en", listener._turn, True)
    assert started.wait(1)
    audio.clock.advance(listener.cfg.codex_timeout_sec + 10)
    listener._report_wait()
    finish.set()
    wait(lambda: stopped)
    assert stopped == [True]
