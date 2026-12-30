"""A quiet, locally generated Windows cue for listener readiness."""
from __future__ import annotations

import io
import threading
import wave

import numpy as np

from jarvis.debug import debug_log


def ready_wav() -> bytes:
    """Two rising notes with soft attacks and tapered tails, in mono PCM."""
    rate = 16000
    time = np.arange(round(rate * .56)) / rate
    samples = np.zeros_like(time)
    for frequency, start, duration in ((320, 0, .30), (400, .18, .38)):
        age = time - start
        progress = np.clip(age / duration, 0, 1)
        envelope = (np.sin(np.pi * progress) * (1 - progress)) ** 2
        # Keep the low tone faint. A short, bell-like harmonic above the
        # WebRTC speech bands gives each note a distinct attack.
        phase = 2 * np.pi * frequency * age
        samples += envelope * (.006 * np.sin(phase) + .044 * (1 - progress) ** 2 * np.sin(16 * phase))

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
