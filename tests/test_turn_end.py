import hashlib
import threading
import time

import numpy as np
import pytest

from jarvis.listening.speech_detector import Model, Silero, WebRTC, load_silero
from jarvis.listening.turn_end import SmartTurn, load_smart_turn
from scripts.measure_turn_end import paused_prefix


@pytest.mark.parametrize("size", [160, 320, 480])
def test_webrtc_matches_listener(size):
    import webrtcvad
    reference = webrtcvad.Vad(2)
    detector = WebRTC(2)
    for frame in [np.zeros(size), np.ones(size) * 1.2, np.zeros(size)]:
        pcm = np.clip(frame * 32768, -32768, 32767).astype(np.int16)
        assert detector.feed(pcm) == reference.is_speech(pcm.tobytes(), 16000)


@pytest.mark.parametrize("size", [160, 320, 480])
def test_window_remainder_and_reset(size):
    class Voice:
        def run(self, _, inputs):
            return [np.array([float(inputs["input"][0, 64] > 0)]), inputs["state"]]

    detector = Silero(Voice())
    audio = np.zeros(16 * size, np.int16)
    audio[:512] = 1
    for end in range(size, len(audio) + 1, size):
        assert detector.feed(audio[end - size:end]) is (512 <= end < 1024)
    detector.reset()
    assert detector.feed(np.ones(size, np.int16)) is False


@pytest.mark.parametrize("load", [load_silero, load_smart_turn])
def test_offline_missing_or_damaged(tmp_path, load):
    assert load(tmp_path) is None
    for name in ("silero_vad.onnx", "smart-turn-v3.2-cpu.onnx"):
        (tmp_path / name).write_bytes(b"broken")
    assert load(tmp_path) is None


class Blocked:
    def __init__(self):
        self.release = threading.Event()

    def run(self, *_):
        self.release.wait(2)
        return [np.array([[0.99]]), np.zeros((2, 1, 128))]


def test_slow_vad_becomes_unavailable():
    model = Blocked()
    vad = Silero(model)
    try:
        start = time.monotonic()
        assert vad.feed(np.zeros(320, np.int16)) is False
        assert vad.feed(np.zeros(320, np.int16)) is None
        assert time.monotonic() - start < 0.5
        assert vad.feed(np.zeros(320, np.int16)) is None
    finally:
        model.release.set()


def test_turn_busy_and_late_results_are_unavailable():
    model = Blocked()
    detector = SmartTurn(model, timeout=0.15)
    audio = np.ones(16000, np.float32)
    try:
        start = time.monotonic()
        decision = detector.submit(audio)
        assert detector.submit(audio) is None
        assert not decision.done()
        assert decision.result() is None
        assert decision.done()
        assert time.monotonic() - start < 0.6
    finally:
        model.release.set()
    assert decision.result() is None


@pytest.mark.parametrize("score,expected", [(0.6, True), (0.5, False), (np.nan, None)])
def test_turn_uses_latest_eight_seconds(score, expected):
    class Endpoint:
        def run(self, _, inputs):
            features = inputs["input_features"]
            if features.shape == (1, 80, 800) and np.allclose(features, -1.5):
                return [np.array([[score]])]
            return [np.array([[1 - score]])]

    detector = SmartTurn(Endpoint(), timeout=1)
    audio = np.r_[np.ones(16000), np.zeros(8 * 16000)].astype(np.float32)
    assert detector.submit(audio).result() is expected


def test_pause_at_quiet_gap_keeps_continuation_out():
    audio = np.ones(16000, np.float32)
    audio[7200:7520] = 0
    prefix = paused_prefix(audio)
    assert 7200 <= len(prefix) - 3200 <= 7520
    assert not prefix[-3200:].any()


def test_same_size_corruption_rejected_before_loading(tmp_path):
    (tmp_path / "small.onnx").write_bytes(b"bad")
    model = Model("small.onnx", "", 3, hashlib.sha256(b"abc").hexdigest())
    with pytest.raises(ValueError, match="digest"):
        model.session(tmp_path, False)


def test_failed_download_does_not_save_unverified_bytes(tmp_path, monkeypatch):
    from jarvis.utils import model_files
    monkeypatch.setattr(model_files, "_download", lambda url: b"bad")
    assert load_silero(tmp_path, download=True) is None
    assert not list(tmp_path.iterdir())


def test_recurrent_history_is_forgotten_at_reset():
    class History:
        def run(self, _, inputs):
            voiced = inputs["state"].any() and inputs["input"][0, :64].any()
            return [np.array([float(voiced)]), np.ones_like(inputs["state"])]

    vad = Silero(History())
    frame = np.ones(320, np.int16)
    assert [vad.feed(frame) for _ in range(4)] == [False, False, False, True]
    vad.reset()
    assert [vad.feed(frame) for _ in range(2)] == [False, False]


def test_invalid_timeout_cannot_remove_bound():
    with pytest.raises(ValueError):
        SmartTurn(None, timeout=float("inf"))


def test_runtime_failure_is_unavailable():
    class Broken:
        def run(self, *_):
            raise RuntimeError()

    frame = np.zeros(320, np.int16)
    vad = Silero(Broken())
    vad.feed(frame)
    assert vad.feed(frame) is None
    assert SmartTurn(Broken()).submit(frame.astype(np.float32)).result() is None


def test_benchmark_separates_unavailable_from_misses(capsys):
    from scripts.measure_turn_end import measure_vad

    class Example:
        def reset(self):
            pass

        def feed(self, frame):
            return None if frame[0] < 0 else bool(frame[0])

    one = np.ones(320, np.float32)
    measure_vad("Example", Example(), [one, one * 0, -one], {"recorded": [one]})
    output = capsys.readouterr().out
    assert "missed speech 1/2, unavailable 1" in output
    assert "false speech 1/1, unavailable 0" in output


def test_invalid_audio_is_never_a_finished_turn():
    class Always:
        def run(self, *_):
            return [np.array([[1.0]])]

    detector = SmartTurn(Always())
    decision = detector.submit(np.full(16000, np.nan, np.float32))
    assert decision is None or decision.result() is None


def test_isolated_late_windows_cannot_contaminate_recovery():
    class Delayed:
        def run(self, _, inputs):
            if inputs["input"][0, -1] > 0:
                time.sleep(0.014)
                return [np.array([1.0]), np.ones_like(inputs["state"])]
            return [np.array([float(inputs["state"].any())]), inputs["state"]]

    vad = Silero(Delayed())
    for _ in range(4):
        vad.reset()
        frame = np.ones(320, np.int16)
        assert vad.feed(frame) is False
        assert vad.feed(frame) is None
        time.sleep(0.02)
        assert vad.feed(-frame) is None
        assert vad.feed(-frame) is False


def test_repeated_misses_disable_until_reloaded():
    model = Blocked()
    vad = Silero(model)
    frame = np.zeros(480, np.int16)
    try:
        start = time.monotonic()
        assert [vad.feed(frame) for _ in range(4)] == [False, None, None, None]
        assert time.monotonic() - start < 0.3
    finally:
        model.release.set()
    vad.reset()
    assert vad.feed(frame) is None


def test_probability_allows_multiple_thresholds():
    model = Blocked()
    model.release.set()
    decision = SmartTurn(model, timeout=1).submit(np.ones(16000, np.float32))
    assert decision.probability() == pytest.approx(0.99)
    assert decision.result() is True


@pytest.mark.parametrize("worktree", [True, False])
def test_refuse_checkout_recordings(tmp_path, worktree):
    from scripts.measure_turn_end import recordings
    marker = tmp_path / ".git"
    if worktree:
        marker.touch()
    else:
        marker.mkdir()
    folder = tmp_path / "clips"
    folder.mkdir()
    with pytest.raises(ValueError, match="Git"):
        list(recordings(folder))


def test_real_pause_probes_preserve_recorded_silence(tmp_path):
    import wave
    from scripts.measure_turn_end import load_speech
    with wave.open(str(tmp_path / "speech.wav"), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(np.arange(16000, dtype="<i2").tobytes())
    labels = tmp_path / "labels.json"
    labels.write_text('{"speech.wav": [0.25, 0.55]}')
    speech, probes = load_speech(tmp_path, labels)
    assert len(speech) == 1
    assert [len(x) for x in probes] == [7200, 12000]
    np.testing.assert_allclose(probes[0], np.arange(7200) / 32768)
    for invalid in ('{"missing.wav":[0.1]}', '{"speech.wav":[0.9]}', '{"speech.wav":[-1]}'):
        labels.write_text(invalid)
        with pytest.raises(ValueError):
            load_speech(tmp_path, labels)


def test_harder_negatives_are_repeatable_finite_audio():
    from scripts.measure_turn_end import synthetic_negatives
    groups = synthetic_negatives()
    for name in ("hum", "typing", "tones"):
        clips = np.asarray(groups[name])
        assert clips.shape == (10, 16000)
        assert 0 < np.max(np.abs(clips)) <= 1
        np.testing.assert_array_equal(clips, synthetic_negatives()[name])
