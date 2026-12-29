"""Synthetic capture through the listener, including the real Silero window worker."""
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis.listening import listener, speech_detector


class Session:
    """The synthetic voice is positive, the background negative."""

    def run(self, _, inputs):
        samples = inputs["input"][0, 64:]
        voice = samples.size == 512 and inputs["sr"].item() == 16000 and samples.max() == 0.25
        return np.array([float(voice)]), inputs["state"]


class NoisyWebRTC:
    def is_speech(self, pcm, rate):
        return any(pcm)


@pytest.fixture
def make_listener(monkeypatch):
    monkeypatch.setattr(listener, "create_intent_judge", lambda cfg: None)
    monkeypatch.setattr(speech_detector.Model, "session", lambda *args: Session())
    listeners = []

    def make(*, rate=16000, frame_ms=20, **options):
        cfg = SimpleNamespace(voice_debug=False, whisper_min_audio_duration=0,
                              endpoint_silence_ms=120, **options)
        obj = listener.VoiceListener(None, cfg, None, None)
        listeners.append(obj)
        if getattr(cfg, "vad_enabled", True):
            obj._vad = NoisyWebRTC()
        obj._stream_samplerate = rate
        obj._configure_audio(frame_ms)
        return obj

    yield make
    for obj in listeners:
        obj.state_manager.stop()


def feed(obj, levels, start=100.0):
    for index, level in enumerate(levels, 1):
        frame = np.full(obj._frame_samples, level, np.float32)
        obj._process_audio_block(frame, captured_at=start + index * obj._frame_ms / 1000)


def ready(obj):
    worker = obj._start_speech_detector()
    worker.join(timeout=2)
    assert not worker.is_alive()


def test_default_and_disabled_detection_never_load_a_model(make_listener):
    obj = make_listener()
    assert obj._start_speech_detector() is None
    feed(obj, [.25] * 8 + [-.01] * 12)
    assert obj.is_speech_active
    feed(obj, [0] * 6, start=100.4)
    assert obj._transcription_jobs_q.get_nowait().speech_end_time == pytest.approx(100.4)

    off = make_listener(speech_detector="silero", vad_enabled=False, voice_min_energy=.1)
    assert off._start_speech_detector() is None
    feed(off, [.25] * 8 + [-.01] * 6)
    assert off._transcription_jobs_q.get_nowait().speech_end_time == pytest.approx(100.16)


@pytest.mark.parametrize("rate, frame_ms", [(44100, 10), (48000, 20), (16000, 30)])
def test_noise_ends_phrase_without_losing_onset_or_changing_pause(make_listener, rate, frame_ms):
    obj = make_listener(speech_detector="silero", rate=rate, frame_ms=frame_ms, vad_pre_roll_ms=0)
    ready(obj)
    # 480 ms finishes exactly on a window. The last True holds until the
    # first full 32 ms noise window, including any intervening capture frames.
    feed(obj, [.25] * (480 // frame_ms) + [-.01] * (300 // frame_ms))
    job = obj._transcription_jobs_q.get_nowait()
    np.testing.assert_array_equal(job.audio[:16 * 480], .25)
    assert job.start_time == pytest.approx(100 + frame_ms / 1000)
    assert job.voice_onset_time == pytest.approx(100 + (32 // frame_ms + 1) * frame_ms / 1000)
    assert job.speech_end_time == pytest.approx(100.48 + (32 // frame_ms) * frame_ms / 1000)
    assert job.end_time - job.speech_end_time == pytest.approx(obj.cfg.endpoint_silence_ms / 1000)


def test_voice_resuming_inside_a_phrase_keeps_the_start_of_the_next_word(make_listener):
    obj = make_listener(speech_detector="silero")
    ready(obj)
    feed(obj, [.25] * 8 + [0] * 4 + [.25] * 8 + [0] * 10)
    job = obj._transcription_jobs_q.get_nowait()
    assert np.count_nonzero(job.audio == .25) == 16 * 320


def test_late_setup_keeps_listening_and_switches_without_losing_audio(make_listener, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def load(model, folder, download):
        if download and model is speech_detector.SILERO:
            started.set()
        if release.wait(2):
            return Session()
        raise TimeoutError

    monkeypatch.setattr(speech_detector.Model, "session", load)
    obj = make_listener(speech_detector="silero")
    worker = obj._start_speech_detector()
    try:
        assert started.wait(1)
        feed(obj, [.25] * 8)
        assert obj.is_speech_active
    finally:
        release.set()
        worker.join(timeout=2)
    feed(obj, [-.01] * 10, start=100.16)
    job = obj._transcription_jobs_q.get_nowait()
    np.testing.assert_array_equal(job.audio[:8 * 320], .25)


def test_deadline_uses_webrtc_then_silero_recovers(make_listener, monkeypatch):
    release = threading.Event()

    class Delayed(Session):
        def run(self, _, inputs):
            release.wait(2)
            return super().run(_, inputs)

    monkeypatch.setattr(speech_detector.Model, "session", lambda *args: Delayed())
    obj = make_listener(speech_detector="silero")
    ready(obj)
    try:
        feed(obj, [-.01] * 2)
        assert obj.is_speech_active
    finally:
        release.set()
    feed(obj, [-.01] * 12, start=100.04)
    assert obj._transcription_jobs_q.get_nowait().speech_end_time == pytest.approx(100.06)


@pytest.mark.parametrize("failure", ["start", "feed"])
def test_worker_or_frame_error_cannot_interrupt_capture(make_listener, monkeypatch, failure):
    def fail(*args):
        raise RuntimeError

    obj = make_listener(speech_detector="silero")
    if failure == "start":
        monkeypatch.setattr(threading.Thread, "start", fail)
        obj._start_speech_detector()
    else:
        ready(obj)
        monkeypatch.setattr(speech_detector.Silero, "feed", fail)
    feed(obj, [-.01] * 8 + [0] * 6)
    assert obj._transcription_jobs_q.get_nowait().speech_end_time == pytest.approx(100.16)


def test_fallback_uses_webrtc_history_from_before_a_model_failure(make_listener, monkeypatch):
    class History:
        previous = False

        def is_speech(self, pcm, rate):
            result, self.previous = self.previous, any(pcm)
            return result

    class Broken:
        def run(self, *_):
            raise RuntimeError

    monkeypatch.setattr(speech_detector.Model, "session", lambda *args: Broken())
    obj = make_listener(speech_detector="silero")
    obj._vad = History()
    ready(obj)
    feed(obj, [.25] + [0] * 7)
    assert obj._transcription_jobs_q.get_nowait().voice_onset_time == pytest.approx(100.04)


def test_fallback_does_not_attach_stale_noise_to_a_later_word(make_listener, monkeypatch):
    class FailOnSilence(Session):
        def run(self, outputs, inputs):
            if inputs["input"][0, -1] == 0:
                raise RuntimeError
            return super().run(outputs, inputs)

    monkeypatch.setattr(speech_detector.Model, "session", lambda *args: FailOnSilence())
    obj = make_listener(speech_detector="silero")
    ready(obj)
    feed(obj, [.25] * 8 + [-.01] * 2 + [0] * 3 + [.25] * 4 + [0] * 6)
    job = obj._transcription_jobs_q.get_nowait()
    # Only the first noise frame has a held voice verdict. Once WebRTC
    # takes over, the rest of that pause is outside the resumed word.
    assert np.count_nonzero(job.audio < 0) == 320


@pytest.mark.parametrize("missing", [False, True])
def test_unavailable_or_disabled_model_stays_on_webrtc(make_listener, monkeypatch, missing):
    class Broken:
        def run(self, *_):
            raise RuntimeError

    def load(*args):
        if missing:
            raise OSError
        return Broken()

    monkeypatch.setattr(speech_detector.Model, "session", load)
    obj = make_listener(speech_detector="silero")
    ready(obj)
    for _ in range(2):
        feed(obj, [-.01] * 8 + [0] * 6)
        assert obj._transcription_jobs_q.get_nowait().speech_end_time == pytest.approx(100.16)


def test_clear_and_endpoint_forget_partial_windows_and_history(make_listener, monkeypatch):
    class FreshVoice:
        def run(self, _, inputs):
            fresh = not inputs["state"].any() and not inputs["input"][0, :64].any()
            voice = fresh and np.all(inputs["input"][0, 64:] == .25)
            return np.array([float(voice)]), np.ones_like(inputs["state"])

    monkeypatch.setattr(speech_detector.Model, "session", lambda *args: FreshVoice())
    obj = make_listener(speech_detector="silero")
    ready(obj)
    feed(obj, [-.01] * 3)
    obj._clear_audio_buffers()
    for _ in range(2):
        feed(obj, [.25] * 2 + [-.01] * 7)
        assert obj._transcription_jobs_q.get_nowait().voice_onset_time == pytest.approx(100.04)
