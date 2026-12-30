"""Check the ready cue in memory. No sound reaches a device."""
import io
import sys
import threading
from types import SimpleNamespace
import wave

import numpy as np
import pytest

from jarvis.config import get_default_config


def test_two_quiet_rising_notes_below_the_default_speech_energy():
    from desktop_app.ready_sound import ready_wav

    with wave.open(io.BytesIO(ready_wav())) as wav:
        assert wav.getnchannels() == 1 and wav.getsampwidth() == 2
        rate = wav.getframerate()
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    assert 0 < len(pcm) / rate < .7
    assert pcm[0] == pcm[-1] == 0
    assert 0 < np.abs(pcm).max() / 32768 < get_default_config()["voice_min_energy"]
    frequencies = [np.abs(np.fft.rfft(part)).argmax() * rate / len(part) for part in np.split(pcm, 2)]
    assert 0 < frequencies[0] < frequencies[1]


def test_web_rtc_ignores_the_cue_even_between_microphone_frame_boundaries():
    from desktop_app.ready_sound import ready_wav

    webrtcvad = pytest.importorskip("webrtcvad")
    defaults = get_default_config()
    with wave.open(io.BytesIO(ready_wav())) as wav:
        rate = wav.getframerate()
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    frame = rate * defaults["vad_frame_ms"] // 1000
    for gain in (1, .5, .1):
        for offset in range(frame):
            vad = webrtcvad.Vad(defaults["vad_aggressiveness"])
            echo = np.pad((samples * gain).astype("<i2"), (offset, frame))
            for i in range(0, len(echo) - frame + 1, frame):
                assert not vad.is_speech(echo[i:i + frame].tobytes(), rate)


def test_missing_audio_device_is_handled_off_the_gui_thread(monkeypatch):
    from desktop_app import ready_sound

    caller = threading.get_ident()
    failures = []
    done = threading.Event()

    def unavailable(data, flags):
        failures.append((threading.get_ident(), data[:4]))
        raise RuntimeError("No device")

    monkeypatch.setitem(sys.modules, "winsound", SimpleNamespace(PlaySound=unavailable, SND_MEMORY=4,
                                                               SND_NODEFAULT=2))
    monkeypatch.setattr(ready_sound, "debug_log", lambda *args: done.set())
    ready_sound.play_ready_sound()
    assert done.wait(2)
    assert failures[0][0] != caller and failures[0][1] == b"RIFF"
