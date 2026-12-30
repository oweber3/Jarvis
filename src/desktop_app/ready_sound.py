"""A quiet, locally generated Windows cue for listener readiness."""
from __future__ import annotations

import io
import threading
import wave

import numpy as np

from jarvis.debug import debug_log


def ready_wav() -> bytes:
    """Two rising bell notes, clear on laptop speakers without being loud, in mono PCM."""
    rate = 16000
    time = np.arange(round(rate * .56)) / rate
    samples = np.zeros_like(time)
    for frequency, start, duration in ((880, 0, .30), (1320, .18, .38)):
        age = time - start
        progress = np.clip(age / duration, 0, 1)
        # A quick, click-free attack and a bell-like fall, with a faint octave above.
        envelope = np.minimum(progress / .06, 1) * (1 - progress) ** 2
        phase = 2 * np.pi * frequency * age
        samples += envelope * (.12 * np.sin(phase) + .03 * np.sin(2 * phase))

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((samples * 32767).astype("<i2").tobytes())
    return buffer.getvalue()


def _play() -> None:
    try:
        import winsound

        # Windows requires synchronous playback for a WAV held in memory.
        winsound.PlaySound(ready_wav(), winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except Exception as exc:
        debug_log(f"ready sound unavailable ({type(exc).__name__})", "desktop")


def play_ready_sound() -> None:
    try:
        threading.Thread(target=_play, name="ready-sound", daemon=True).start()
    except RuntimeError:
        debug_log("ready sound worker unavailable", "desktop")
