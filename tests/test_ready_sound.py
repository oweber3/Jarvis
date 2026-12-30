"""Check the ready cue in memory. No sound reaches a device."""
import io
import sys
import threading
from types import SimpleNamespace
import wave

import numpy as np


def test_two_rising_notes_are_audible_without_being_loud():
    from desktop_app.ready_sound import ready_wav

    with wave.open(io.BytesIO(ready_wav())) as wav:
        assert wav.getnchannels() == 1 and wav.getsampwidth() == 2
        rate = wav.getframerate()
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
    assert 0 < len(pcm) / rate < .7
    assert pcm[0] == pcm[-1] == 0
    assert .08 < np.abs(pcm).max() / 32768 < .25  # heard on laptop speakers, well below full scale
    frequencies = [np.abs(np.fft.rfft(part)).argmax() * rate / len(part) for part in np.split(pcm, 2)]
    assert 0 < frequencies[0] < frequencies[1]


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
