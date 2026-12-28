import importlib.util
from pathlib import Path

import numpy as np
import pytest

spec = importlib.util.spec_from_file_location(
    "measure_echo", Path(__file__).resolve().parents[1] / "scripts" / "measure_echo.py"
)
echo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(echo)


@pytest.mark.parametrize("delay", [-211, 937])
def test_alignment_retains_microphone_timeline(delay):
    reference = np.random.default_rng(8).normal(0, 0.1, 16000).astype(np.float32)
    microphone = np.zeros_like(reference)
    if delay > 0:
        microphone[delay:] = reference[:-delay]
    else:
        microphone[:delay] = reference[-delay:]
    aligned, offset = echo.align_reference(reference, microphone)
    assert offset == delay
    np.testing.assert_array_equal(aligned, microphone)


def test_frame_processing_preserves_tail():
    class Subtract:
        def process(self, near, far):
            assert len(near) == len(far) == 160
            return near - far

    reference = np.full(321, 0.1, dtype=np.float32)
    microphone = reference * 2
    result, timings = echo.cancel(reference, microphone, Subtract())
    np.testing.assert_array_equal(result, reference)
    assert len(timings) == 3


def test_record_rejects_repository_without_accessing_devices(tmp_path):
    with pytest.raises(ValueError, match="outside"):
        echo.record(tmp_path / "missing.wav", tmp_path / "inside", tmp_path, None)


def test_record_announces_then_saves_fake_capture(tmp_path, capsys):
    reference = tmp_path / "clip.wav"
    echo.write_wav(reference, np.full(1600, 0.1, dtype=np.float32))

    class Devices:
        @staticmethod
        def wait():
            return False

        @staticmethod
        def playrec(samples, **kwargs):
            assert "microphone" in capsys.readouterr().out
            assert not kwargs["blocking"]
            return samples * 0.5

    output = tmp_path / "capture"
    cues = []
    pauses = []

    def fake_sleep(seconds):
        cues.append(capsys.readouterr().out)
        pauses.append(seconds)

    echo.record(reference, output, tmp_path / "repo", Devices(), pause=fake_sleep)
    assert "stay quiet" in cues[0].lower()
    assert "speak now" in cues[1].lower()
    result = capsys.readouterr().out.lower()
    assert "stop speaking" in result
    assert pauses == pytest.approx([0.55, 0.04])
    assert "--echo-only 0.5 0.55 --overlap 0.55 0.59" in result
    played = echo.read_wav(output / "reference.wav")
    heard = echo.read_wav(output / "microphone.wav")
    np.testing.assert_allclose(heard, played * 0.5, atol=1 / 32768)
    assert len(played) > 1600


def test_overlap_reports_speech_gain_and_error():
    clean = np.random.default_rng(9).normal(0, 0.1, 1600)
    gain, quality = echo.voice_metrics(clean * 0.5, clean)
    assert gain == pytest.approx(-6.0206)
    assert quality == pytest.approx(6.0206)


def test_speech_metrics_compensate_output_delay():
    clean = np.zeros(3200, dtype=np.float32)
    clean[500:2200] = np.random.default_rng(10).normal(0, 0.1, 1700)
    delayed = np.zeros_like(clean)
    delayed[128:] = clean[:-128] * 0.5
    lag, gain, quality = echo.aligned_voice_metrics(delayed, clean, slice(500, 2200))
    assert lag == 128
    assert gain == pytest.approx(-6.0206)
    assert quality == pytest.approx(6.0206)
