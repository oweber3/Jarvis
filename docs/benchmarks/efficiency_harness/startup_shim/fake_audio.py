"""Stand-ins for the sounddevice streams of a timed start: nothing recorded is used and nothing is played.

Inputs open the real microphone, so opening costs what it really costs, but every block of sound is thrown
away and replaced: faint noise, or the phrase in JARVIS_STARTUP_SPEECH (raw 16 kHz mono float32), spoken at
the time JARVIS_STARTUP_SPEECH_AT whether or not anything listens yet. numpy is left alone here, so the shim adds nothing to the time it measures.
"""
import os
import random
import time
from array import array


def _phrase(rate):
    path = os.environ.get("JARVIS_STARTUP_SPEECH")
    if not path or rate != 16000:
        return array("f")
    with open(path, "rb") as recording:
        return array("f", recording.read())


def _input(real_class, raw):
    class Input(real_class):
        def __init__(self, *args, callback=None, **kwargs):
            rate = int(kwargs.get("samplerate") or 16000)
            channels = int(kwargs.get("channels") or 1)
            noise = array("f", (random.uniform(-0.002, 0.002) for _ in range(4096)))
            state = {"phrase": _phrase(rate), "at": None}
            spoken_at = float(os.environ.get("JARVIS_STARTUP_SPEECH_AT") or 0)

            def replaced(indata, frames, when, status):
                if state["at"] is None:
                    state["at"] = int((time.time() - spoken_at) * rate)
                at, state["at"] = state["at"], state["at"] + frames
                start = at % (len(noise) - frames) if frames < len(noise) else 0
                mono = noise[start:start + frames]
                for i, sample in enumerate(state["phrase"][at:at + frames] if at >= 0 else ()):
                    mono[i] += sample
                block = array("f", (sample for sample in mono for _ in range(channels)))
                if not raw:
                    import numpy as np
                    block = np.frombuffer(block.tobytes(), dtype=np.float32).reshape(-1, channels)
                callback(block.tobytes() if raw else block, frames, when, status)

            super().__init__(*args, callback=replaced if callback else None, **kwargs)

    return Input


class SilentOutput:
    def __init__(self, samplerate=16000, callback=None, **_):
        self.samplerate = samplerate or 16000
        self.active = False
        self.closed = False
        self.latency = 0.0

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    abort = stop

    def close(self):
        self.stop()
        self.closed = True

    def write(self, data):
        time.sleep(len(data) / float(self.samplerate))

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.close()


def install(module):
    module.InputStream = _input(module.InputStream, raw=False)
    module.RawInputStream = _input(module.RawInputStream, raw=True)
    module.OutputStream = module.RawOutputStream = SilentOutput
    module.play = lambda *a, **k: None
    module.wait = lambda *a, **k: None
