"""A producer supplies complete sentences. The fake device advances only when the test plays a block."""
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis.output import kokoro
from jarvis.output.tts import KokoroTTS, PiperTTS
from tests.test_tts_voice_outputs import (
    RATE, WAIT, FakeOutput, ManualStream, _chatterbox, fake_pygame, streams, to_output_pcm,
)
from tests.test_voice_latency import make_tts


class Voice:
    """One block per sentence, identifiable by the first letter."""

    config = SimpleNamespace(sample_rate=RATE)

    def synthesize(self, text, config):
        for part in text.split("."):
            if part.strip():
                yield SimpleNamespace(audio_int16_array=np.full(1024, ord(part.strip()[0]) * 100, dtype=np.int16))


@pytest.fixture
def player(streams):
    engine = make_tts(Voice())
    yield engine
    engine.stop()


def test_slow_producer_keeps_one_reply_and_one_output_open(player, streams):
    output = FakeOutput(lead_ms=0)
    player.voice_outputs = [output]
    started, synthesised, done = threading.Event(), threading.Event(), threading.Event()
    events = []

    def first():
        events.append("first")
        started.set()

    def duration(seconds):
        events.append(seconds)
        synthesised.set()

    def complete():
        events.append("complete")
        done.set()

    reply = player.open_utterance(completion_callback=complete, duration_callback=duration,
                                  first_audio_callback=first)
    reply.append("**One**.")
    assert started.wait(WAIT)
    stream, = streams
    sink, = output.sinks
    assert stream.play_block()
    assert np.all(stream.blocks[-1] == ord("O") * 100)
    assert player.get_last_spoken_text() == "One."
    for _ in range(12):
        assert stream.play_block()
        assert not stream.blocks[-1].any()
    assert player.is_speaking() and not sink.ended and events == ["first"]

    reply.append("Two.")
    reply.finish()
    reply.append("Late.")
    reply.finish()
    assert synthesised.wait(WAIT)
    assert player.get_last_spoken_text() == "One."  # still buffered
    stream.play_all()
    assert done.wait(WAIT)
    assert len(streams) == len(output.sinks) == 1
    assert np.all(stream.blocks[-1] == ord("T") * 100)
    assert bytes(sink.received) == to_output_pcm(np.concatenate([stream.blocks[0], stream.blocks[-1]]))
    assert sink.ended and not sink.aborted
    assert events == ["first", pytest.approx(2048 / RATE), "complete"]
    assert reply.spoken_text == player.get_last_spoken_text() == "One. Two."


@pytest.mark.parametrize("mode", ["cancel", "interrupt", "stop"])
def test_cancel_discards_buffered_and_future_text_and_keeps_only_played_echo(player, streams, mode):
    output = FakeOutput(lead_ms=0)
    player.voice_outputs = [output]
    synthesised, next_done = threading.Event(), threading.Event()
    events = []
    reply = player.open_utterance(completion_callback=lambda: events.append("completed"),
                                  duration_callback=lambda _: synthesised.set())
    reply.append("One.")
    reply.append("Two.")
    reply.finish()
    assert synthesised.wait(WAIT)
    assert streams[0].play_block()
    assert player.get_last_spoken_text() == "One."
    if mode == "cancel":
        reply.cancel()
    else:
        getattr(player, mode)()
    reply.cancel()
    reply.append("Late.")
    reply.finish()
    assert streams[0].aborted and output.sinks[0].aborted
    assert not streams[0].play_block()
    player.open_utterance(completion_callback=next_done.set).finish()
    assert next_done.wait(WAIT)
    assert not events and len(streams) == 1
    assert reply.spoken_text == player.get_last_spoken_text() == "One."


def test_cancel_wakes_a_waiting_consumer_and_does_not_cancel_another_reply(player, streams):
    started, ready, done = threading.Event(), threading.Event(), threading.Event()
    events = []
    one = player.open_utterance(completion_callback=lambda: events.append("one"), first_audio_callback=started.set)
    one.append("One.")
    assert started.wait(WAIT)
    streams[0].play_block()
    two = player.open_utterance(completion_callback=done.set, duration_callback=lambda _: ready.set())
    two.append("Two.")
    two.finish()
    other = player.open_utterance(completion_callback=lambda: events.append("other"))
    other.append("Other.")
    other.cancel()
    one.cancel()
    one.append("Discard.")
    assert ready.wait(WAIT)
    one.cancel()
    streams[1].play_all()
    assert done.wait(WAIT)
    assert not events
    assert one.spoken_text == "One."
    assert two.spoken_text == player.get_last_spoken_text() == "Two."


def test_empty_finish_completes_once_without_playback(player, streams):
    events = []
    reply = player.open_utterance(completion_callback=lambda: events.append("empty"),
                                  first_audio_callback=lambda: events.append("audio"))
    reply.append("  ")
    reply.finish()
    reply.finish()
    reply.append("Late.")
    done = threading.Event()
    player.open_utterance(completion_callback=done.set).finish()
    assert done.wait(WAIT)
    assert events == ["empty"]
    assert not streams and not player.is_speaking()


@pytest.mark.parametrize("incremental", [False, True])
def test_piper_pause_is_silence_between_sentences_on_both_outputs_and_in_duration(player, streams, incremental):
    def gap(seconds):
        player.sentence_silence = seconds
        output = FakeOutput(lead_ms=0)
        player.voice_outputs = [output]
        durations = []
        ready, done = threading.Event(), threading.Event()

        def duration(value):
            durations.append(value)
            ready.set()

        if incremental:
            reply = player.open_utterance(completion_callback=done.set, duration_callback=duration)
            reply.append("One.")
            reply.append("Two.")
            reply.finish()
        else:
            player.speak("One. Two.", completion_callback=done.set, duration_callback=duration)
        assert ready.wait(WAIT)
        stream = streams[-1]
        stream.play_all()
        assert done.wait(WAIT)
        heard = stream.played
        first_two = np.flatnonzero(heard == ord("T") * 100)[0]
        length = first_two + 1024
        assert np.all(heard[:1024] == ord("O") * 100)
        assert not heard[1024:first_two].any()
        assert durations == [pytest.approx(length / RATE)]
        assert bytes(output.sinks[0].received) == to_output_pcm(heard[:length])
        rendered, rate = player.render("One. Two.")
        assert rate == RATE and np.array_equal(rendered, heard[:length])
        return first_two - 1024

    assert gap(0) == 0
    assert gap(0.1) == round(RATE * 0.1)
    assert gap(0.35) == round(RATE * 0.35)


def test_interrupt_during_synthesis_drops_the_queue_and_never_opens_a_device(player, streams):
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    events = []

    class SlowVoice(Voice):
        def synthesize(self, text, config):
            entered.set()
            assert release.wait(WAIT)
            yield from super().synthesize(text, config)

    player._voice = SlowVoice()
    reply = player.open_utterance(completion_callback=lambda: events.append("completed"))
    reply.append("One.")
    assert entered.wait(WAIT)
    reply.append("Two.")
    player.speak("Another.", completion_callback=lambda: events.append("other"))
    player.interrupt()
    reply.append("Late.")
    release.set()
    player.open_utterance(completion_callback=done.set).finish()
    assert done.wait(WAIT)
    assert not streams and not events
    assert reply.spoken_text == player.get_last_spoken_text() == ""


def test_chatterbox_stop_during_generation_prevents_playback(fake_pygame):
    engine = _chatterbox(True)
    events = []
    interrupted = threading.Event()

    def generate(*args, **kwargs):
        engine.interrupt()
        interrupted.set()
        return np.ones((1, 24000), dtype=np.float32)

    engine._model.generate = generate
    try:
        engine.speak("Cancelled.", completion_callback=lambda: events.append("done"),
                     first_audio_callback=lambda: events.append("first"))
        assert interrupted.wait(WAIT)
        engine.stop()
        assert fake_pygame.played_at_volume is None
        assert not events
    finally:
        engine.stop()


def test_chatterbox_speaks_each_append_and_completes_once(fake_pygame):
    engine = _chatterbox(True)
    events = []
    started, done = threading.Event(), threading.Event()

    def first():
        events.append("first")
        started.set()

    def complete():
        events.append("done")
        done.set()

    try:
        reply = engine.open_utterance(completion_callback=complete, duration_callback=events.append,
                                      first_audio_callback=first)
        reply.append("One.")
        assert started.wait(WAIT)
        assert engine.get_last_spoken_text() == "One."
        reply.append("Two.")
        reply.finish()
        assert done.wait(WAIT)
        assert events == ["first", 2.0, "done"]
        assert reply.spoken_text == "One. Two."
    finally:
        engine.stop()


def test_interrupt_while_loading_drops_only_the_waiting_reply(monkeypatch, streams):
    loading, release, done = threading.Event(), threading.Event(), threading.Event()
    events = []
    engine = PiperTTS()

    def load():
        loading.set()
        assert release.wait(WAIT)
        engine._voice = Voice()

    monkeypatch.setattr(engine, "_load_voice", load)
    sender = threading.Thread(target=engine.speak, args=("Old.", lambda: events.append("old")))
    try:
        sender.start()
        assert loading.wait(WAIT)
        engine.interrupt()
        release.set()
        sender.join(WAIT)
        assert not sender.is_alive()
        engine.open_utterance(completion_callback=done.set).finish()
        assert done.wait(WAIT)
        assert not events and not streams
    finally:
        release.set()
        engine.stop()


def test_synthesis_failure_closes_the_handle_and_completion_can_queue_another_reply(player, streams):
    events = []
    done = threading.Event()

    class BrokenVoice:
        def synthesize(self, text, config):
            raise ValueError(text)

    def complete():
        events.append("done")
        player.open_utterance(completion_callback=done.set).finish()
        raise RuntimeError("broken callback")

    player._voice = BrokenVoice()
    reply = player.open_utterance(completion_callback=complete)
    reply.append("One.")
    assert done.wait(WAIT)
    reply.append("Two.")
    reply.finish()
    assert events == ["done"] and not streams and not player.is_speaking()
    assert reply.spoken_text == ""


def test_a_failed_lazy_start_cannot_leave_the_next_reply_waiting(monkeypatch, streams):
    engine = PiperTTS()

    def fail():
        raise RuntimeError("load failed")

    monkeypatch.setattr(engine, "_load_voice", fail)
    with pytest.raises(RuntimeError):
        engine.speak("Cannot start.")
    monkeypatch.setattr(engine, "_load_voice", lambda: setattr(engine, "_voice", Voice()))
    done = threading.Event()
    try:
        engine.open_utterance(completion_callback=done.set).finish()
        assert done.wait(WAIT)
        assert not streams
    finally:
        engine.stop()


def test_cancel_does_not_leave_the_following_reply_ducked(player, streams):
    first, second, done = threading.Event(), threading.Event(), threading.Event()
    reply = player.open_utterance(first_audio_callback=first.set)
    reply.append("One.")
    assert first.wait(WAIT)
    player.duck()
    reply.cancel()
    player.speak("Two.", completion_callback=done.set, duration_callback=lambda _: second.set())
    assert second.wait(WAIT)
    streams[1].play_all()
    assert done.wait(WAIT)
    assert np.all(streams[1].played == ord("T") * 100)


@pytest.mark.parametrize("point", ["convert", "open", "first", "duration"])
def test_stop_at_a_playback_boundary_releases_devices_without_completion(player, streams, monkeypatch, point):
    from jarvis.utils.audio_lock import open_stream_count

    stopped, done = threading.Event(), threading.Event()
    events = []

    def at(boundary):
        events.append(boundary)
        if point == boundary:
            player.interrupt()
            stopped.set()

    class Output(FakeOutput):
        def convert(self, samples, rate):
            at("convert")
            return super().convert(samples, rate)

    class Stream(ManualStream):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            at("open")

    before = open_stream_count()
    output = Output()
    player.voice_outputs = [output]
    monkeypatch.setattr("sounddevice.OutputStream", Stream)
    player.speak("One.", completion_callback=lambda: events.append("complete"),
                 first_audio_callback=lambda: at("first"), duration_callback=lambda _: at("duration"))
    assert stopped.wait(WAIT)
    player.open_utterance(completion_callback=done.set).finish()
    assert done.wait(WAIT)
    assert open_stream_count() == before
    assert output.sinks[0].aborted and not output.sinks[0].received
    assert not any(stream.active or len(stream.played) for stream in streams)
    assert events[-1] == point and player.get_last_spoken_text() == ""


def test_shutdown_inside_first_audio_callback_does_not_join_itself(player, streams):
    returned = threading.Event()

    def shut_down():
        player.stop()
        returned.set()

    player.speak("One.", first_audio_callback=shut_down)
    assert returned.wait(WAIT)
    assert streams[0].aborted


@pytest.mark.parametrize("available", [False, True])
def test_echo_follows_the_only_audible_sink(player, streams, available):
    player.pc_speakers_enabled = False
    player.voice_outputs = [FakeOutput(reachable=available)]
    ready, done = threading.Event(), threading.Event()
    reply = player.open_utterance(completion_callback=done.set, duration_callback=lambda _: ready.set())
    reply.append("One.")
    reply.finish()
    assert ready.wait(WAIT)
    streams[0].play_all()
    assert done.wait(WAIT)
    assert not streams[0].played.any()
    assert reply.spoken_text == player.get_last_spoken_text() == ("One." if available else "")


def test_parallel_render_falling_back_cannot_change_the_rate_of_a_speaking_voice(monkeypatch, streams):
    started, release = threading.Event(), threading.Event()

    class Kokoro:
        def synthesize(self, text, config):
            if text == "Phone.":
                raise RuntimeError("synthesis failed")
            started.set()
            assert release.wait(WAIT)
            yield SimpleNamespace(audio_int16_array=np.full(1024, 123, dtype=np.int16))

    def load_piper(engine):
        engine._voice = Voice()
        engine._sample_rate = RATE

    monkeypatch.setattr(kokoro, "load_kokoro_voice", lambda *args: Kokoro())
    monkeypatch.setattr(PiperTTS, "_load_voice", load_piper)
    engine = KokoroTTS()
    ready, done = threading.Event(), threading.Event()
    try:
        engine.speak("PC.", completion_callback=done.set, duration_callback=lambda _: ready.set())
        assert started.wait(WAIT)
        rendered, rate = engine.render("Phone.")
        assert rate == RATE and np.all(rendered == ord("P") * 100)
        release.set()
        assert ready.wait(WAIT)
        streams[0].play_all()
        assert done.wait(WAIT)
        assert np.all(streams[0].played == 123)
        assert streams[0].samplerate == kokoro.SAMPLE_RATE
    finally:
        release.set()
        engine.stop()


def test_kokoro_splits_only_the_first_sentence_and_uses_its_own_pauses(monkeypatch, streams):
    from tests.test_kokoro_tts import _fake_voice

    voice, _ = _fake_voice()
    monkeypatch.setattr(kokoro, "load_kokoro_voice", lambda *args: voice)
    monkeypatch.setattr(kokoro, "_espeak_phonemes", lambda text, _: [["a, ", "b. "]] * text.count("."))
    player = KokoroTTS(sentence_silence=1)
    ready, done = threading.Event(), threading.Event()
    try:
        expected, rate = player.render("One. Two.")
        reply = player.open_utterance(completion_callback=done.set, duration_callback=lambda _: ready.set())
        reply.append("One.")
        reply.append("Two.")
        reply.finish()
        assert ready.wait(WAIT)
        stream, = streams
        stream.play_all()
        assert done.wait(WAIT)
        assert rate == stream.samplerate == kokoro.SAMPLE_RATE
        assert np.array_equal(stream.played[:len(expected)], expected)
        assert not stream.played[len(expected):].any()
        assert reply.spoken_text == "One. Two."
    finally:
        player.stop()


@pytest.mark.parametrize("after_audio", [True, False])
def test_kokoro_failure_never_mixes_voices_in_an_utterance(monkeypatch, streams, after_audio):
    class Kokoro:
        def synthesize(self, text, config):
            if text == "Fail.":
                raise RuntimeError("out of memory")
            yield SimpleNamespace(audio_int16_array=np.full(1024, 123, dtype=np.int16))

    def load_piper(engine):
        engine._voice = Voice()
        engine._sample_rate = RATE

    monkeypatch.setattr(kokoro, "load_kokoro_voice", lambda *args: Kokoro())
    monkeypatch.setattr(PiperTTS, "_load_voice", load_piper)
    engine = KokoroTTS(sentence_silence=0)
    started, ready, done = threading.Event(), threading.Event(), threading.Event()
    try:
        reply = engine.open_utterance(completion_callback=done.set, duration_callback=lambda _: ready.set(),
                                      first_audio_callback=started.set)
        if after_audio:
            reply.append("One.")
            assert started.wait(WAIT)
            assert streams[0].play_block()
            assert np.all(streams[0].played == 123)
        reply.append("Fail.")
        reply.append("Two.")
        reply.finish()
        if not after_audio:
            assert ready.wait(WAIT)
            assert streams[0].samplerate == RATE
            streams[0].play_all()
            assert streams[0].played.tolist() == [ord("F") * 100] * 1024 + [ord("T") * 100] * 1024
        assert done.wait(WAIT)
        assert engine.engine_in_use == "piper" and len(streams) == 1
        assert reply.spoken_text == ("One." if after_audio else "Fail. Two.")
        ready.clear()
        done.clear()
        engine.speak("Next.", completion_callback=done.set, duration_callback=lambda _: ready.set())
        assert ready.wait(WAIT)
        streams[1].play_all()
        assert done.wait(WAIT)
        assert np.all(streams[1].played == ord("N") * 100)
    finally:
        engine.stop()


def test_a_speaker_lost_halfway_is_a_failure_and_never_a_completion(player, streams):
    ended, outcome = threading.Event(), []
    synthesised = threading.Event()
    player.speak("One. Two. Three.", completion_callback=lambda: outcome.append("completed"),
                 duration_callback=lambda _: synthesised.set(),
                 failure_callback=lambda begun: (outcome.append(("failed", begun)), ended.set()))
    assert synthesised.wait(WAIT)
    assert streams[0].play_block()
    streams[0].active = False  # the device has gone
    assert ended.wait(WAIT)
    assert outcome == [("failed", True)]


def test_a_reply_played_to_its_last_sample_is_a_completion(player, streams):
    ended, outcome = threading.Event(), []
    synthesised = threading.Event()
    player.speak("One. Two.", completion_callback=lambda: (outcome.append("completed"), ended.set()),
                 duration_callback=lambda _: synthesised.set(),
                 failure_callback=lambda begun: (outcome.append("failed"), ended.set()))
    assert synthesised.wait(WAIT)
    streams[0].play_all()
    assert ended.wait(WAIT)
    assert outcome == ["completed"]
